"""守卫测试：托管推理代理 `/scope/<token>/v1` 保留本地网络端点属性（不缩水深度思考超时保护、
不写入临时 URL 磁盘缓存），但绝不被误判为本地开源推理机，触发 0 次本地探活 404；
真实本地端点（Ollama / LM Studio / vLLM / llama.cpp）探测行为保持不变。
"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

import agent.model_metadata as mm


SCOPED_PROXY_URLS = [
    "http://127.0.0.1:41234/scope/" + "a" * 32 + "/v1",
    "http://localhost:41234/scope/" + "b" * 32 + "/v1",
    "http://127.0.0.1:34373/api/studio/inference/scope/" + "c" * 32 + "/v1",
    "http://127.0.0.1:41234/scope/" + "d" * 32,
]

GENUINE_LOCAL_URLS = [
    "http://127.0.0.1:11434/v1",
    "http://localhost:11434",
    "http://127.0.0.1:1234/v1",
    "http://127.0.0.1:8000/v1",
    "http://127.0.0.1:8080/v1",
    "http://192.168.1.100:8000/v1",
    "http://127.0.0.1:11434/myscope/v1",
    "http://127.0.0.1:11434/scope/",
]

REMOTE_URLS = [
    "https://api.openai.com/v1",
    "https://relay.example.com/scope/" + "e" * 32 + "/v1",
]


@pytest.fixture(autouse=True)
def _reset_probe_caches(tmp_path, monkeypatch):
    """隔离每个用例的内存与磁盘探活缓存，避免跨用例串扰。"""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    mm._endpoint_probe_path_cache.clear()
    mm._endpoint_blackhole_cache.clear()
    mm._LOCAL_CTX_PROBE_CACHE.clear()
    mm._endpoint_model_metadata_cache.clear()
    mm._endpoint_model_metadata_cache_time.clear()
    yield
    mm._endpoint_probe_path_cache.clear()
    mm._endpoint_blackhole_cache.clear()
    mm._LOCAL_CTX_PROBE_CACHE.clear()
    mm._endpoint_model_metadata_cache.clear()
    mm._endpoint_model_metadata_cache_time.clear()


@pytest.mark.parametrize("url", SCOPED_PROXY_URLS)
def test_scoped_managed_proxy_keeps_local_locality_but_is_not_local_inference_server(url):
    """防回归守卫：本机托管代理保留 is_local_endpoint=True（保住 900s/1800s/inf 深度思考超时与免 HTTP_PROXY），
    但 is_local_inference_server=False（绝不触发本地开源推理机探活）。"""
    assert mm.is_local_endpoint(url) is True
    assert mm.is_local_inference_server(url) is False


@pytest.mark.parametrize("url", GENUINE_LOCAL_URLS)
def test_genuine_local_endpoints_remain_local_inference_servers(url):
    """真实本地 Ollama / LM Studio / vLLM / llama.cpp 等常规本机端点不受影响。"""
    assert mm.is_local_endpoint(url) is True
    assert mm.is_local_inference_server(url) is True


@pytest.mark.parametrize("url", REMOTE_URLS)
def test_remote_endpoints_are_neither_local_nor_local_inference_servers(url):
    assert mm.is_local_endpoint(url) is False
    assert mm.is_local_inference_server(url) is False


@pytest.mark.parametrize("url", SCOPED_PROXY_URLS)
def test_scoped_managed_proxy_triggers_zero_local_http_probes(url):
    """托管代理调用全部本地探测入口时均触发 0 次本地 HTTP 请求（绝不发 6 条 404）。"""
    with patch("httpx.Client", side_effect=AssertionError("托管推理代理不得发起任何本地 HTTP 探活")):
        assert mm.detect_local_server_type(url, api_key="tok") is None
        assert mm.query_ollama_num_ctx("gemini-3.8-flash", url, api_key="tok") is None
        assert mm.query_ollama_supports_vision("gemini-3.8-flash", url, api_key="tok") is None
        assert mm._query_local_context_length("gemini-3.8-flash", url, api_key="tok") is None
        assert mm._query_local_context_length_uncached("gemini-3.8-flash", url, api_key="tok") is None
        assert mm._query_ollama_api_show("gemini-3.8-flash", url, api_key="tok") is None
        assert mm._query_ollama_api_show_uncached("gemini-3.8-flash", url, api_key="tok") is None
        assert mm._probe_local_context_length("gemini-3.8-flash", url, "tok", "custom") is None
        assert mm._reconcile_local_cached_context_length("gemini-3.8-flash", url, 262_144, api_key="tok") == 262_144


def test_scoped_proxy_metadata_and_context_length_zero_local_probes_and_no_disk_cache_write():
    """端到端上下文长度与 /models 拉取：零本地 404 探活，且不向磁盘缓存持久化临时 /scope/ URL。"""
    scoped_url = "http://127.0.0.1:41234/scope/" + "f" * 32 + "/v1"
    stream_urls = []

    class _FakeStreamResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def read(self):
            return b""

        def json(self):
            return {"object": "list", "data": [{"id": "gpt-6.2-astra", "object": "model", "owned_by": "studio"}]}

    @contextmanager
    def _fake_stream(url, **_kwargs):
        stream_urls.append(url)
        yield _FakeStreamResp()

    with patch("httpx.Client", side_effect=AssertionError("不得发起本地探活（/api/v1/models, /api/tags, /v1/props, /props, /version, /api/show）")), \
         patch.object(mm.model_metadata_http, "stream", side_effect=_fake_stream):
        models = mm.fetch_endpoint_model_metadata(scoped_url, api_key="tok")
        ctx = mm.get_model_context_length("gpt-6.2-astra", base_url=scoped_url, api_key="tok")

    assert "gpt-6.2-astra" in models
    assert ctx == 1_050_000
    # 仅允许访问标准的 /scope/<token>/v1/models（且第二次调用命中进程内缓存，不重复请求）。
    assert stream_urls == [f"{scoped_url}/models"]
    # 临时 /scope/ 代理 URL 严禁持久化写入 endpoint_model_metadata.json 磁盘缓存。
    disk_cache = mm._get_endpoint_metadata_cache_path()
    assert not disk_cache.exists() or scoped_url not in disk_cache.read_text(encoding="utf-8")


def test_genuine_local_ollama_detection_still_works():
    """常规本地 Ollama 端点 `http://127.0.0.1:11434/v1` 的探活与识别行为完全保留。"""
    seen_urls = []

    def _fake_get(url):
        seen_urls.append(url)
        resp = MagicMock()
        if url.endswith("/api/tags"):
            resp.status_code = 200
            resp.json.return_value = {"models": [{"name": "qwen3:8b"}]}
        else:
            resp.status_code = 404
            resp.text = ""
            resp.json.return_value = {}
        return resp

    client_mock = MagicMock()
    client_mock.__enter__ = lambda _s: client_mock
    client_mock.__exit__ = MagicMock(return_value=False)
    client_mock.get.side_effect = _fake_get

    with patch("httpx.Client", return_value=client_mock):
        server_type = mm.detect_local_server_type("http://127.0.0.1:11434/v1")

    assert server_type == "ollama"
    assert "http://127.0.0.1:11434/api/tags" in seen_urls
