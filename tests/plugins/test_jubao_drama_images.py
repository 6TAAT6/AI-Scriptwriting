"""巨豹智能体生图适配器（StudioImageProvider）协议转换、内容风控、总截止取消与公网 OSS 传输测试。"""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import socket
import ssl
import subprocess
import threading
import time
import httpcore
import httpx
import pytest


VALID_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
VALID_PNG_BYTES = base64.b64decode(VALID_PNG_B64)


def _load_images_module():
    path = Path(__file__).resolve().parents[2] / "extensions/jubao-drama/images.py"
    spec = importlib.util.spec_from_file_location("jubao_drama_images_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dashscope_oss_allowlist_and_public_ip_pinning():
    mod = _load_images_module()
    assert (
        mod._bailian_target_url("https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")
        == "https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
    )
    assert mod._is_allowed_bailian_asset_url("https://dashscope-f4de.oss-accelerate.aliyuncs.com/a/b.png?Expires=1") is True
    assert mod._is_allowed_bailian_asset_url("https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/a/b.png") is True
    # 严禁同源 API 域名、非 dashscope 桶、HTTP、非 443 端口、内网与 userinfo
    assert mod._is_allowed_bailian_asset_url("https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/a/b.png") is False
    assert mod._is_allowed_bailian_asset_url("https://attacker.oss-cn-beijing.aliyuncs.com/a/b.png") is False
    assert mod._is_allowed_bailian_asset_url("http://dashscope-f4de.oss-accelerate.aliyuncs.com/a/b.png") is False
    assert mod._is_allowed_bailian_asset_url("https://dashscope-f4de.oss-accelerate.aliyuncs.com:8443/a/b.png") is False
    assert mod._is_allowed_bailian_asset_url("http://127.0.0.1:10660/secret") is False
    assert mod._is_allowed_bailian_asset_url("https://user:pass@dashscope-f4de.oss-accelerate.aliyuncs.com/a.png") is False

    for bad_ip in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.10.36", "100.64.0.1", "169.254.169.254", "::1", "::", "fe80::1", "fc00::1", "::ffff:127.0.0.1"):
        assert mod._is_public_ip(bad_ip) is False
    for good_ip in ("47.95.10.20", "8.8.8.8", "2408:4005:100::1"):
        assert mod._is_public_ip(good_ip) is True

    # 连接期 DNS 重绑定拦截：只要解析结果中混入任一非公网 IP，立即拒绝连接
    def fake_rebind_addrinfo(host, port, type=0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("47.95.10.20", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    with pytest.raises(ValueError, match="非公网地址"):
        mod._resolve_verified_public_oss_ip("dashscope-f4de.oss-accelerate.aliyuncs.com", 443, addrinfo_fn=fake_rebind_addrinfo)

    def fake_ok_addrinfo(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("47.95.10.20", port))]

    assert mod._resolve_verified_public_oss_ip("dashscope-f4de.oss-accelerate.aliyuncs.com", 443, addrinfo_fn=fake_ok_addrinfo) == "47.95.10.20"


def test_protocols_content_filters_redirects_and_limits(monkeypatch, tmp_path):
    mod = _load_images_module()
    from hermes_constants import set_hermes_home_override

    set_hermes_home_override(tmp_path)
    recorded_requests: list[tuple[str, str, dict | None, dict]] = []
    mode = "ok"

    def fake_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded_requests.append((request.method, str(request.url), body, dict(request.headers)))

        if request.url.host == "ark.cn-beijing.volces.com" and request.url.path == "/api/v3/images/generations":
            if mode == "ark_filter":
                return httpx.Response(
                    400,
                    json={"error": {"code": "OutputImageSensitiveContentDetected.PolicyViolation", "message": "Policy violation"}},
                )
            return httpx.Response(200, json={"data": [{"b64_json": VALID_PNG_B64}]})

        if request.url.host == "api.openai.com" and request.url.path == "/v1/images/generations":
            return httpx.Response(200, json={"data": [{"b64_json": VALID_PNG_B64}]})

        if request.url.path == "/api/v1/services/aigc/multimodal-generation/generation":
            if mode == "bailian_filter_400":
                return httpx.Response(400, json={"code": "DataInspectionFailed", "message": "Blocked"})
            if mode == "bailian_filter_200":
                return httpx.Response(200, json={"code": "DataInspectionFailed", "message": "Blocked"})
            if mode == "bailian_inline_rejected":
                return httpx.Response(
                    200,
                    json={"output": {"choices": [{"message": {"content": [{"type": "image", "image": f"data:image/png;base64,{VALID_PNG_B64}"}]}}]}},
                )
            if mode == "bailian_redirect":
                url = "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/redir.png"
            elif mode == "bailian_oversize":
                url = "https://dashscope-f4de.oss-accelerate.aliyuncs.com/oversize.png"
            else:
                url = "https://dashscope-f4de.oss-accelerate.aliyuncs.com/ok.png?Expires=999"
            return httpx.Response(
                200,
                json={"output": {"choices": [{"message": {"content": [{"type": "image", "image": url}]}}]}},
            )

        if request.url.host == "dashscope-result-bj.oss-cn-beijing.aliyuncs.com" and request.url.path == "/redir.png":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:10660/secret.png"})

        if request.url.host == "dashscope-f4de.oss-accelerate.aliyuncs.com" and request.url.path == "/oversize.png":
            return httpx.Response(200, headers={"content-type": "image/png", "content-length": str(25 * 1024 * 1024)}, content=b"too-big")

        if request.url.host == "dashscope-f4de.oss-accelerate.aliyuncs.com":
            return httpx.Response(200, content=VALID_PNG_BYTES, headers={"content-type": "image/png"})

        if request.url.path == "/scope/tok/v1/images/generations":
            if mode == "broker_filter":
                return httpx.Response(
                    400,
                    json={"error": {"type": "studio_inference_error", "code": "provider_content_filtered", "message": "模型服务对本次内容触发了安全限制。"}},
                )
            return httpx.Response(200, json={"data": [{"b64_json": VALID_PNG_B64}]})

        return httpx.Response(404, json={"error": "not found"})

    real_client = httpx.Client
    mock_transport = httpx.MockTransport(fake_handler)
    monkeypatch.setattr(
        mod,
        "_make_api_http_client",
        lambda deadline, **kw: real_client(transport=mock_transport, timeout=mod._remaining_timeout(deadline), follow_redirects=False),
    )
    monkeypatch.setattr(
        mod,
        "_make_oss_http_client",
        lambda deadline, **kw: real_client(transport=mock_transport, timeout=mod._remaining_timeout(deadline), follow_redirects=False),
    )
    monkeypatch.setenv("ARK_TEST_KEY", "sk-ark")
    monkeypatch.setenv("BL_TEST_KEY", "sk-bailian")
    monkeypatch.setenv("GPT_TEST_KEY", "sk-gpt")
    monkeypatch.setenv("BROKER_TEST_KEY", "sk-broker")

    active_cfg: dict = {}
    import hermes_cli.config as cfg_mod
    monkeypatch.setattr(cfg_mod, "load_config_readonly", lambda: active_cfg)

    provider = mod.StudioImageProvider()

    # 1. 普通 OpenAI GPT 请求体纯净（不带 response_format / watermark）
    active_cfg = {
        "providers": {"openai-direct": {"base_url": "https://api.openai.com/v1", "key_env": "GPT_TEST_KEY"}},
        "image_gen": {
            "openai": {"provider": "openai-direct", "model": "gpt-image-2"},
            "studio_endpoints": {"openai-direct": {"model": "gpt-image-2", "models": ["gpt-image-2"]}},
        },
    }
    res_gpt = provider.generate("茶山海报", aspect_ratio="square")
    assert res_gpt["success"] is True
    assert recorded_requests[-1][2] == {"model": "gpt-image-2", "prompt": "茶山海报", "size": "1024x1024", "n": 1}

    # 2. 运营直连火山 Seedream 5.5：不带 n 字段，包含 response_format=b64_json 与 watermark=False
    active_cfg = {
        "providers": {"doubao-ark": {"base_url": "https://ark.cn-beijing.volces.com/api/v3", "key_env": "ARK_TEST_KEY"}},
        "image_gen": {
            "openai": {"provider": "doubao-ark", "model": "doubao-seedream-5-5-261028"},
            "studio_endpoints": {"doubao-ark": {"model": "doubao-seedream-5-5-261028", "models": ["doubao-seedream-5-5-261028"]}},
        },
    }
    res_ark = provider.generate("古风茶馆海报", aspect_ratio="portrait")
    assert res_ark["success"] is True and Path(res_ark["image"]).is_file()
    assert recorded_requests[-1][2] == {
        "model": "doubao-seedream-5-5-261028",
        "prompt": "古风茶馆海报",
        "size": "1024x1536",
        "response_format": "b64_json",
        "watermark": False,
    }

    # 3. 火山直连内容风控（含子后缀）返回固定 provider_content_filtered
    mode = "ark_filter"
    res_ark_f = provider.generate("测试风控", aspect_ratio="square")
    assert res_ark_f["success"] is False and res_ark_f["blocked_reason"] == "provider_content_filtered" and res_ark_f["retryable"] is False

    # 4. 运营直连百炼：官方 OSS GET 无 Authorization、拒绝内联 data URI、拒绝 302 重定向零跟随、拒绝 >24MiB、风控统一分类
    active_cfg = {
        "providers": {
            "studio-bl": {
                "base_url": "https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
                "key_env": "BL_TEST_KEY",
            }
        },
        "image_gen": {
            "openai": {"provider": "studio-bl", "model": "wan2.7-image"},
            "studio_endpoints": {"studio-bl": {"model": "wan2.7-image", "models": ["wan2.7-image"]}},
        },
    }
    mode = "ok"
    res_bl = provider.generate("江南烟雨茶山", aspect_ratio="landscape")
    assert res_bl["success"] is True and Path(res_bl["image"]).is_file()
    post_call, get_call = recorded_requests[-2], recorded_requests[-1]
    assert post_call[2]["parameters"]["size"] == "1536*1024"
    assert get_call[0] == "GET" and "authorization" not in {k.lower() for k in get_call[3]}

    for bl_f in ("bailian_filter_400", "bailian_filter_200"):
        mode = bl_f
        r_f = provider.generate("测试百炼风控", aspect_ratio="square")
        assert r_f["success"] is False and r_f["blocked_reason"] == "provider_content_filtered" and r_f["retryable"] is False

    mode = "bailian_inline_rejected"
    r_inline = provider.generate("内联绕过测试", aspect_ratio="square")
    assert r_inline["success"] is False and r_inline["blocked_reason"] == "image_generation_precondition"

    mode = "bailian_redirect"
    before_count = len(recorded_requests)
    r_redir = provider.generate("重定向测试", aspect_ratio="square")
    assert r_redir["success"] is False
    assert len(recorded_requests) - before_count == 2  # 仅 POST + 首次 GET，绝不跟随 Location 发起第 3 次请求

    mode = "bailian_oversize"
    r_over = provider.generate("超限测试", aspect_ratio="square")
    assert r_over["success"] is False and r_over["blocked_reason"] == "image_generation_precondition"

    # 5. 员工受限容器模式（restricted=True）：代理返回的 400 provider_content_filtered 同样映射为固定 provider_content_filtered
    active_cfg = {
        "studio_security": {"restricted": True},
        "providers": {"studio-inference": {"base_url": "http://127.0.0.1:19999/scope/tok/v1", "key_env": "BROKER_TEST_KEY"}},
        "image_gen": {
            "openai": {"provider": "studio-inference", "model": "wan2.7-image"},
            "studio_endpoints": {"studio-inference": {"model": "wan2.7-image", "models": ["wan2.7-image"]}},
        },
    }
    mode = "broker_filter"
    r_bf = provider.generate("员工风控测试", aspect_ratio="square")
    assert r_bf["success"] is False and r_bf["blocked_reason"] == "provider_content_filtered" and r_bf["retryable"] is False


def test_real_httpx_oss_tls_transport_and_absolute_deadline_cancellation(monkeypatch, tmp_path):
    """不使用 MockTransport，直接驱动真实 httpx 0.28.1 + httpcore 1.0.9 传输层验证：
    1. _make_oss_http_client 真实构造并执行 TLS SNI 握手、公网 IP 校验及连接期私网 DNS 重绑定阻断；
    2. 绝对单调截止（deadline）直接中断阻塞中的慢速分段流读取，在 0.300s 预算附近立即超时返回 retryable=True；
    3. 400 错误响应流超时不会被 _read_bounded_error_json 吞掉，稳定传播为可重试超时。
    """
    mod = _load_images_module()
    from hermes_constants import set_hermes_home_override

    set_hermes_home_override(tmp_path)

    # --- A. 真实 _make_oss_http_client 连接期拦截 DNS 重绑定 + 真实 TLS SNI 下载 ---
    cert_file = tmp_path / "oss.crt"
    key_file = tmp_path / "oss.key"
    oss_host = "dashscope-f4de.oss-accelerate.aliyuncs.com"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_file), "-out", str(cert_file), "-days", "1",
            "-subj", f"/CN={oss_host}",
            "-addext", f"subjectAltName=DNS:{oss_host}",
        ],
        check=True,
        capture_output=True,
    )

    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    observed_sni: list[str | None] = []
    server_ssl.sni_callback = lambda sock, server_name, ctx: observed_sni.append(server_name)

    class _OssTlsHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(VALID_PNG_BYTES)))
            self.end_headers()
            self.wfile.write(VALID_PNG_BYTES)

    tls_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _OssTlsHandler)
    tls_httpd.socket = server_ssl.wrap_socket(tls_httpd.socket, server_side=True)
    tls_port = tls_httpd.server_address[1]
    tls_thread = threading.Thread(target=tls_httpd.serve_forever, daemon=True)
    tls_thread.start()

    try:
        # 1) 连接期 DNS 重绑定到 127.0.0.1：真实 httpx 传输层直接抛 ValueError，绝不建连
        def rebind_to_loopback(host, port, type=0):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        with mod._make_oss_http_client(time.monotonic() + 5.0, addrinfo_fn=rebind_to_loopback) as oss_bad:
            with pytest.raises(ValueError, match="非公网地址"):
                oss_bad.get(f"https://{oss_host}/rebind.png")

        # 2) 公网 IP 校验通过后直连目标 IP，同时保留原始 OSS 域名进行真实 TLS SNI 与证书 SAN 校验
        pinned_connect_targets: list[tuple[str, int]] = []
        real_backend = httpcore.SyncBackend()

        def verify_public_then_loopback_tls(target_host, port, timeout=None, local_address=None, socket_options=None):
            pinned_connect_targets.append((target_host, port))
            return real_backend.connect_tcp(
                "127.0.0.1",
                tls_port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        def public_oss_addrinfo(host, port, type=0):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("47.95.10.20", port))]

        client_ssl = ssl.create_default_context(cafile=str(cert_file))
        with mod._make_oss_http_client(
            time.monotonic() + 5.0,
            verify=client_ssl,
            addrinfo_fn=public_oss_addrinfo,
            tcp_connect_fn=verify_public_then_loopback_tls,
        ) as oss_ok:
            resp = oss_ok.get(f"https://{oss_host}/valid.png")
            assert resp.status_code == 200
            assert resp.content == VALID_PNG_BYTES
        assert pinned_connect_targets == [("47.95.10.20", 443)]
        assert observed_sni == [oss_host]
    finally:
        tls_httpd.shutdown()
        tls_httpd.server_close()

    # --- B. 真实 TCP 慢速流与阻塞错误流在绝对截止时刻立即中断，不退化为 2x 预算，不吞超时 ---
    server_mode = "trickle_200"

    class _SlowApiHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                _ = self.rfile.read(length)
            if server_mode == "trickle_200":
                time.sleep(0.11)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2048")
                self.end_headers()
                self.wfile.write(b'{"data":[{"b64_json":"')
                self.wfile.flush()
                time.sleep(0.11)
                try:
                    self.wfile.write(b"AAAA")
                    self.wfile.flush()
                    # 第二段阻塞超过剩余 ~0.08s 预算：若未按绝对截止收紧每次 recv 超时，将会等到 ~0.41s–0.52s
                    time.sleep(0.35)
                except OSError:
                    return
            elif server_mode == "stalled_400_error":
                time.sleep(0.08)
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "512")
                self.end_headers()
                self.wfile.write(b'{"error":{"code":"')
                self.wfile.flush()
                try:
                    time.sleep(0.35)
                except OSError:
                    return

    slow_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SlowApiHandler)
    slow_port = slow_httpd.server_address[1]
    slow_thread = threading.Thread(target=slow_httpd.serve_forever, daemon=True)
    slow_thread.start()

    try:
        monkeypatch.setenv("SLOW_TEST_KEY", "sk-slow")
        import hermes_cli.config as cfg_mod
        monkeypatch.setattr(
            cfg_mod,
            "load_config_readonly",
            lambda: {
                "studio_security": {"restricted": True},
                "providers": {"studio-inference": {"base_url": f"http://127.0.0.1:{slow_port}/v1", "key_env": "SLOW_TEST_KEY"}},
                "image_gen": {
                    "openai": {"provider": "studio-inference", "model": "doubao-seedream-5-5-261028"},
                    "studio_endpoints": {
                        "studio-inference": {"model": "doubao-seedream-5-5-261028", "models": ["doubao-seedream-5-5-261028"]}
                    },
                },
            },
        )
        provider = mod.StudioImageProvider()

        # 1) 0.300s 总预算下分段延迟流须在 ~0.30s 立即中断（严格小于旧版 0.40s+）
        server_mode = "trickle_200"
        monkeypatch.setattr(mod, "_TOTAL_TIMEOUT_SECONDS", 0.30)
        t0 = time.monotonic()
        res_trickle = provider.generate("慢速流截止测试", aspect_ratio="square")
        elapsed_trickle = time.monotonic() - t0
        assert res_trickle["success"] is False
        assert res_trickle["blocked_reason"] == "upstream_unavailable"
        assert res_trickle["retryable"] is True
        assert elapsed_trickle < 0.37, f"绝对截止未能及时中断正在等待的网络读: elapsed={elapsed_trickle:.3f}s"

        # 2) 400 错误响应正文超时绝不能被 _read_bounded_error_json 吞掉误判为前置条件错误
        server_mode = "stalled_400_error"
        monkeypatch.setattr(mod, "_TOTAL_TIMEOUT_SECONDS", 0.25)
        t1 = time.monotonic()
        res_err_timeout = provider.generate("错误流超时传播测试", aspect_ratio="square")
        elapsed_err = time.monotonic() - t1
        assert res_err_timeout["success"] is False
        assert res_err_timeout["blocked_reason"] == "upstream_unavailable"
        assert res_err_timeout["retryable"] is True
        assert elapsed_err < 0.34, f"400 错误流未按绝对截止及时中断: elapsed={elapsed_err:.3f}s"
    finally:
        slow_httpd.shutdown()
        slow_httpd.server_close()
