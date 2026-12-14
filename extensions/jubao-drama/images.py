"""沿用原生生图工具，使用当前账号和会话选择的图片服务。"""
import hashlib
import ipaddress
import json
import os
import re
import socket
import time
from urllib.parse import urlsplit, urlunsplit

from agent.image_gen_provider import save_b64_image, success_response
from hermes_constants import get_hermes_home
from plugins.image_gen.openai import OpenAIImageGenProvider

_SEEDREAM_MODEL_RE = re.compile(r'^(?:doubao-)?seedream-[A-Za-z0-9._-]+$', re.IGNORECASE)
_BAILIAN_IMAGE_MODEL_RE = re.compile(r'^(?:wan\d*(?:\.\d+)?-image|qwen-image|z-image)(?:[-._][A-Za-z0-9._-]+)?$', re.IGNORECASE)
_VOLCENGINE_ARK_HOST_RE = re.compile(r'^ark\.[a-z0-9-]+\.volces\.com$', re.IGNORECASE)
_BAILIAN_ENDPOINT_HOST_RE = re.compile(r'^(?:dashscope(?:-[a-z0-9]+)*|[a-z0-9-]+\.[a-z0-9-]+\.maas)\.aliyuncs\.com$', re.IGNORECASE)
_DASHSCOPE_OSS_HOST_RE = re.compile(r'^dashscope(?:-[a-z0-9]+)*\.oss(?:-[a-z0-9]+)+\.aliyuncs\.com$', re.IGNORECASE)
_BAILIAN_SUFFIX_RE = re.compile(r'/(?:compatible-mode/v1|api/v1|v1)$')
_CONTENT_FILTER_CODE_RE = re.compile(
    r'^(?:provider_content_filtered|content_filter|content_policy_violation|responsibleaipolicyviolation|new_sensitive'
    r'|data_?inspection_?failed(?:\.[a-z0-9_.-]+)?'
    r'|(?:input|output)(?:text|image|audio|video)?sensitivecontentdetected(?:\.[a-z0-9_.-]+)?)$',
    re.IGNORECASE,
)

_MAX_RAW_IMAGE_BYTES = 24 * 1024 * 1024
_MAX_BASE64_CHARS = 34 * 1024 * 1024
_MAX_API_JSON_BYTES = 36 * 1024 * 1024
_MAX_ERROR_JSON_BYTES = 16 * 1024
_TOTAL_TIMEOUT_SECONDS = 300.0


class _ContentFilteredError(Exception):
    """上游或推理代理明确返回内容安全限制。"""


def read_selection(session_id):
    if not session_id:
        return None
    directory = get_hermes_home() / '.studio-image-selections'
    try:
        root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        filename = hashlib.sha256(session_id.encode()).hexdigest() + '.json'
        try:
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root)
        except FileNotFoundError:
            return None
        with os.fdopen(fd) as handle:
            return json.loads(handle.read(4096))
    finally:
        os.close(root)


def _is_volcengine_ark_url(base_url: str) -> bool:
    parsed = urlsplit(base_url)
    return parsed.scheme in {'https', 'http'} and bool(_VOLCENGINE_ARK_HOST_RE.fullmatch(parsed.hostname or ''))


def _is_bailian_endpoint_url(base_url: str) -> bool:
    parsed = urlsplit(base_url)
    return parsed.scheme in {'https', 'http'} and bool(_BAILIAN_ENDPOINT_HOST_RE.fullmatch(parsed.hostname or ''))


def _bailian_target_url(base_url: str) -> str:
    parts = urlsplit(base_url)
    clean_path = _BAILIAN_SUFFIX_RE.sub('', parts.path.rstrip('/'))
    return urlunsplit((parts.scheme, parts.netloc, clean_path + '/api/v1/services/aigc/multimodal-generation/generation', '', ''))


def _is_allowed_bailian_asset_url(raw_url: str) -> bool:
    if not isinstance(raw_url, str) or not raw_url:
        return False
    parsed = urlsplit(raw_url)
    if parsed.scheme != 'https' or not parsed.netloc or parsed.username or parsed.password or parsed.fragment:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    return bool(_DASHSCOPE_OSS_HOST_RE.fullmatch(parsed.hostname or ''))


def _is_public_ip(raw_ip: str) -> bool:
    if not isinstance(raw_ip, str) or not raw_ip or '%' in raw_ip:
        return False
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif int(addr) >> 32 == 0 and int(addr) not in (0, 1):
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        elif (int(addr) >> 96) == 0x0064FF9B:
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return (
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _resolve_verified_public_oss_ip(host: str, port: int, addrinfo_fn=socket.getaddrinfo) -> str:
    import httpcore

    if not _DASHSCOPE_OSS_HOST_RE.fullmatch(host or ''):
        raise ValueError('图片资源主机不在官方白名单内')
    try:
        infos = addrinfo_fn(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise httpcore.ConnectError('图片资源主机域名解析失败') from exc
    if not infos:
        raise ValueError('图片资源主机解析为空')
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0] if isinstance(sockaddr, tuple) and sockaddr else ''
        if not _is_public_ip(ip_str):
            raise ValueError('图片资源解析出非公网地址')
        if ip_str not in ips:
            ips.append(ip_str)
    return ips[0]


def _clamp_deadline(deadline: float, timeout: float | None, timeout_exc_cls) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise timeout_exc_cls('图片生成总耗时超过限制')
    if timeout is None:
        return remaining
    return min(float(timeout), remaining)


def _build_deadline_http_transport(
    deadline: float,
    *,
    verify_public_oss: bool = False,
    verify=True,
    addrinfo_fn=socket.getaddrinfo,
    tcp_connect_fn=None,
):
    import httpcore
    import httpx

    default_backend = httpcore.SyncBackend()

    class _DeadlineNetworkStream(httpcore.NetworkStream):
        def __init__(self, inner: httpcore.NetworkStream) -> None:
            self._inner = inner

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            eff = _clamp_deadline(deadline, timeout, httpcore.ReadTimeout)
            data = self._inner.read(max_bytes, timeout=eff)
            if time.monotonic() >= deadline:
                self._inner.close()
                raise httpcore.ReadTimeout('图片生成总耗时超过限制')
            return data

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            eff = _clamp_deadline(deadline, timeout, httpcore.WriteTimeout)
            self._inner.write(buffer, timeout=eff)
            if time.monotonic() >= deadline:
                self._inner.close()
                raise httpcore.WriteTimeout('图片生成总耗时超过限制')

        def close(self) -> None:
            self._inner.close()

        def start_tls(self, ssl_context, server_hostname=None, timeout=None) -> httpcore.NetworkStream:
            try:
                eff = _clamp_deadline(deadline, timeout, httpcore.ConnectTimeout)
            except BaseException:
                self._inner.close()
                raise
            tls_stream = self._inner.start_tls(ssl_context, server_hostname=server_hostname, timeout=eff)
            if time.monotonic() >= deadline:
                tls_stream.close()
                raise httpcore.ConnectTimeout('图片生成总耗时超过限制')
            return _DeadlineNetworkStream(tls_stream)

        def get_extra_info(self, info: str):
            return self._inner.get_extra_info(info)

    class _DeadlineNetworkBackend(httpcore.NetworkBackend):
        def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            _clamp_deadline(deadline, timeout, httpcore.ConnectTimeout)
            target_host = _resolve_verified_public_oss_ip(host, port, addrinfo_fn=addrinfo_fn) if verify_public_oss else host
            eff = _clamp_deadline(deadline, timeout, httpcore.ConnectTimeout)
            connect = tcp_connect_fn or default_backend.connect_tcp
            stream = connect(
                target_host,
                port,
                timeout=eff,
                local_address=local_address,
                socket_options=socket_options,
            )
            if time.monotonic() >= deadline:
                stream.close()
                raise httpcore.ConnectTimeout('图片生成总耗时超过限制')
            return _DeadlineNetworkStream(stream)

        def connect_unix_socket(self, path, timeout=None, socket_options=None):
            if verify_public_oss:
                raise PermissionError('OSS 下载禁止连接本地 Unix 套接字')
            eff = _clamp_deadline(deadline, timeout, httpcore.ConnectTimeout)
            stream = default_backend.connect_unix_socket(path, timeout=eff, socket_options=socket_options)
            return _DeadlineNetworkStream(stream)

        def sleep(self, seconds):
            eff = _clamp_deadline(deadline, seconds, httpcore.ReadTimeout)
            default_backend.sleep(eff)

    class _DeadlineHttpTransport(httpx.HTTPTransport):
        def __init__(self) -> None:
            super().__init__(verify=verify, trust_env=True, retries=0)
            ssl_context = httpx.create_ssl_context(verify=verify, trust_env=True)
            self._pool = httpcore.ConnectionPool(
                ssl_context=ssl_context,
                retries=0,
                network_backend=_DeadlineNetworkBackend(),
            )

    return _DeadlineHttpTransport()


def _make_api_http_client(deadline: float, *, verify=True):
    import httpx

    return httpx.Client(
        timeout=_remaining_timeout(deadline),
        follow_redirects=False,
        trust_env=False,
        transport=_build_deadline_http_transport(deadline, verify_public_oss=False, verify=verify),
    )


def _make_oss_http_client(deadline: float, *, verify=True, addrinfo_fn=socket.getaddrinfo, tcp_connect_fn=None):
    import httpx

    return httpx.Client(
        timeout=_remaining_timeout(deadline),
        follow_redirects=False,
        trust_env=False,
        transport=_build_deadline_http_transport(
            deadline,
            verify_public_oss=True,
            verify=verify,
            addrinfo_fn=addrinfo_fn,
            tcp_connect_fn=tcp_connect_fn,
        ),
    )


def _remaining_timeout(deadline: float):
    import httpx

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.ReadTimeout('图片生成总耗时超过限制')
    cap = min(30.0, remaining)
    return httpx.Timeout(remaining, connect=cap, read=remaining, write=cap, pool=min(10.0, remaining))


def _read_stream_with_deadline(response, max_bytes: int, deadline: float) -> bytes:
    import httpx

    declared = response.headers.get('content-length')
    if declared and declared.isdigit() and int(declared) > max_bytes:
        response.close()
        raise ValueError('图片结果过大')
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if time.monotonic() >= deadline:
            response.close()
            raise httpx.ReadTimeout('图片生成总耗时超过限制')
        total += len(chunk)
        if total > max_bytes:
            response.close()
            raise ValueError('图片结果过大')
        chunks.append(chunk)
    if time.monotonic() >= deadline:
        response.close()
        raise httpx.ReadTimeout('图片生成总耗时超过限制')
    return b''.join(chunks)


def _is_content_filtered_payload(status_code: int | None, payload: object) -> bool:
    if status_code not in (None, 200, 400, 422) or not isinstance(payload, dict):
        return False
    candidates: list[str] = []
    for key in ('code', 'type'):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    nested = payload.get('error')
    if isinstance(nested, dict):
        for key in ('code', 'type'):
            val = nested.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    return any(_CONTENT_FILTER_CODE_RE.fullmatch(token) for token in candidates)


def _read_bounded_error_json(response, deadline: float) -> dict | None:
    import httpx

    if time.monotonic() >= deadline:
        response.close()
        raise httpx.ReadTimeout('图片生成总耗时超过限制')
    chunks: list[bytes] = []
    total = 0
    try:
        for chunk in response.iter_bytes():
            if time.monotonic() >= deadline:
                response.close()
                raise httpx.ReadTimeout('图片生成总耗时超过限制')
            take = chunk[: max(0, _MAX_ERROR_JSON_BYTES - total)]
            if take:
                chunks.append(take)
                total += len(take)
            if total >= _MAX_ERROR_JSON_BYTES:
                break
    except httpx.TimeoutException:
        response.close()
        raise
    except Exception:
        return None
    if time.monotonic() >= deadline:
        response.close()
        raise httpx.ReadTimeout('图片生成总耗时超过限制')
    if not chunks:
        return None
    try:
        parsed = json.loads(b''.join(chunks).decode('utf-8', errors='replace'))
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


class StudioImageProvider(OpenAIImageGenProvider):
    def capabilities(self):
        return {'modalities': ['text'], 'max_reference_images': 0}

    def generate(self, prompt, aspect_ratio='landscape', **kwargs):
        import base64
        import io
        import httpx
        from PIL import Image
        from agent.secret_scope import get_secret
        from gateway.session_context import get_session_env
        from hermes_cli.config import load_config_readonly

        deadline = time.monotonic() + _TOTAL_TIMEOUT_SECONDS
        try:
            if not isinstance(prompt, str) or not 1 <= len(prompt) <= 12000 or aspect_ratio not in {'landscape', 'portrait', 'square'}:
                raise ValueError('图片描述或比例无效')
            config = load_config_readonly()
            images = config.get('image_gen') or {}
            choice = read_selection(get_session_env('HERMES_UI_SESSION_ID')) or images.get('openai') or {}
            provider, model = choice.get('provider', ''), choice.get('model', '')
            allowed = (images.get('studio_endpoints') or {}).get(provider, {}).get('models', [])
            if model not in allowed:
                raise ValueError('所选图片模型未接入')
            endpoint = (config.get('providers') or {}).get(provider, {})
            key = get_secret(endpoint.get('key_env', ''))
            base = str(endpoint.get('base_url', '')).rstrip('/')
            if not key or not base:
                raise ValueError('图片接入尚未配置完整')
            size = {'landscape': '1536x1024', 'portrait': '1024x1536', 'square': '1024x1024'}[aspect_ratio]
            restricted = bool((config.get('studio_security') or {}).get('restricted'))
            native_gemini = not restricted and model.startswith('gemini-')
            native_seedream = not restricted and not native_gemini and _is_volcengine_ark_url(base) and bool(_SEEDREAM_MODEL_RE.fullmatch(model))
            native_bailian = not restricted and not native_gemini and not native_seedream and _is_bailian_endpoint_url(base) and bool(_BAILIAN_IMAGE_MODEL_RE.fullmatch(model))
            headers = {'Authorization': 'Bearer ' + key}
            if native_gemini:
                target = base.removesuffix('/v1') + '/v1beta/models/' + model + ':generateContent'
                body = {'contents': [{'role': 'user', 'parts': [{'text': prompt}]}], 'generationConfig': {'responseModalities': ['TEXT', 'IMAGE'], 'imageConfig': {'aspectRatio': {'landscape': '3:2', 'portrait': '2:3', 'square': '1:1'}[aspect_ratio]}}}
            elif native_seedream:
                target = base + '/images/generations'
                body = {'model': model, 'prompt': prompt, 'size': size, 'response_format': 'b64_json', 'watermark': False}
            elif native_bailian:
                target = _bailian_target_url(base)
                body = {
                    'model': model,
                    'input': {'messages': [{'role': 'user', 'content': [{'text': prompt}]}]},
                    'parameters': {'size': size.replace('x', '*'), 'n': 1, 'watermark': False},
                }
            else:
                target = base + '/images/generations'
                body = {'model': model, 'prompt': prompt, 'size': size, 'n': 1}

            with _make_api_http_client(deadline) as client:
                with client.stream('POST', target, headers=headers, json=body, timeout=_remaining_timeout(deadline)) as response:
                    if not response.is_success:
                        err_payload = _read_bounded_error_json(response, deadline)
                        if _is_content_filtered_payload(response.status_code, err_payload):
                            raise _ContentFilteredError()
                        response.raise_for_status()
                    raw_body = _read_stream_with_deadline(response, _MAX_API_JSON_BYTES, deadline)

            data = json.loads(raw_body)
            if _is_content_filtered_payload(200, data):
                raise _ContentFilteredError()

            if native_gemini:
                parts = [part for candidate in data.get('candidates', []) for part in candidate.get('content', {}).get('parts', [])]
                encoded = next(part.get('inlineData', part.get('inline_data', {})).get('data') for part in parts if part.get('inlineData', part.get('inline_data', {})).get('data'))
            elif native_bailian:
                if isinstance(data.get('code'), str) and data.get('code') != '200' and not data.get('output'):
                    raise ValueError('图片生成请求未获通过')
                contents = [
                    part
                    for choice_row in (data.get('output') or {}).get('choices', [])
                    for part in (choice_row.get('message') or {}).get('content', [])
                    if isinstance(part, dict)
                ]
                raw_image = next((part.get('image') for part in contents if isinstance(part.get('image'), str) and part.get('image')), '')
                if not raw_image or not _is_allowed_bailian_asset_url(raw_image):
                    raise ValueError('图片资源地址不在官方白名单内')
                with _make_oss_http_client(deadline) as oss_client:
                    with oss_client.stream('GET', raw_image, headers={'Accept': 'image/png, image/jpeg, image/webp'}, timeout=_remaining_timeout(deadline)) as dl_res:
                        dl_res.raise_for_status()
                        img_bytes = _read_stream_with_deadline(dl_res, _MAX_RAW_IMAGE_BYTES, deadline)
                encoded = base64.b64encode(img_bytes).decode('ascii')
            else:
                encoded = data['data'][0]['b64_json']

            if not isinstance(encoded, str) or not encoded or len(encoded) > _MAX_BASE64_CHARS:
                raise ValueError('图片编码体积无效')
            raw = base64.b64decode(encoded, validate=True)
            if not raw or len(raw) > _MAX_RAW_IMAGE_BYTES:
                raise ValueError('图片二进制体积超出限制')
            with Image.open(io.BytesIO(raw)) as image:
                extension = {'PNG': 'png', 'JPEG': 'jpg', 'WEBP': 'webp'}.get(image.format)
                if not extension:
                    raise ValueError('图片格式不受支持')
                image.verify()
            target = save_b64_image(encoded, prefix='studio-image', extension=extension)
            return success_response(image=str(target), model=model, prompt=prompt, aspect_ratio=aspect_ratio, provider='openai', modality='text')
        except _ContentFilteredError:
            return {
                'success': False,
                'error': '图片描述或生成结果触发了内容安全限制，请调整描述后重试。',
                'blocked_reason': 'provider_content_filtered',
                'required_user_action': '请调整图片描述内容后再试。',
                'retryable': False,
                'tool': 'image_generate',
            }
        except Exception as exc:
            # 上游错误可能包含请求头或服务地址，业务结果不透出运营凭据。格式、配置和
            # 解码错误是确定性前置条件；只有明确的超时/连接/服务端状态才允许稍后重试。
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            message = str(exc).lower()
            retryable = (
                isinstance(exc, (TimeoutError, ConnectionError, httpx.TimeoutException, httpx.TransportError))
                or status in {408, 409, 425, 429}
                or isinstance(status, int) and status >= 500
                or any(marker in message for marker in ('timeout', 'timed out', 'connection reset', 'temporarily unavailable'))
            )
            return {
                'success': False,
                'error': '图片生成暂时不可用，请检查所选模型配置或稍后重试。' if retryable
                         else '图片生成前置条件未满足，请检查所选模型和图片参数。',
                'blocked_reason': 'upstream_unavailable' if retryable else 'image_generation_precondition',
                'required_user_action': '稍后重试同一请求。' if retryable else '修正图片模型配置或描述、比例后再试。',
                'retryable': retryable,
                'tool': 'image_generate',
            }
