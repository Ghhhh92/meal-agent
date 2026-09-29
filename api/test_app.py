"""HTTP 层测试。需要 fastapi + httpx；CI 没装时自动跳过，不会让 CI 变红。"""

import json
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from api import app as app_module  # noqa: E402
from api import pipeline  # noqa: E402
from api.pipeline import Reply  # noqa: E402

client = TestClient(app_module.app)

MSGS = [{"role": "user", "content": "我海鲜过敏，两个人吃，想清淡点"}]


def _stream(body, headers=None):
    """发流式请求，返回 (响应头, 所有非空行)。"""
    with client.stream("POST", "/v1/chat/completions", json=body, headers=headers or {}) as r:
        assert r.status_code == 200
        lines = [line for line in r.iter_lines() if line]
        return r.headers, lines


def _data_chunks(lines):
    return [json.loads(line[6:]) for line in lines if line.startswith("data: {")]


def _content(chunks):
    return "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)


# ── 基础端点 ────────────────────────────────────────────────────────────────


def test_healthz():
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok" and r.json()["ready"] is True


def test_models():
    assert client.get("/v1/models").json()["data"][0]["id"] == "meal-agent"


def test_unknown_path_uses_openai_error_shape():
    r = client.get("/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "NOT_FOUND"


# ── 非流式 ──────────────────────────────────────────────────────────────────


def test_non_stream_shape():
    r = client.post("/v1/chat/completions", json={"session_id": "s-A", "messages": MSGS})
    assert r.status_code == 200
    data = r.json()
    assert data["object"] == "chat.completion"
    assert data["choices"][0]["message"]["role"] == "assistant"
    assert data["choices"][0]["message"]["content"]
    assert data["choices"][0]["finish_reason"] == "stop"
    assert data["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    assert data["x_agent"]["session_id"] == "s-A"
    assert data["x_agent"]["session_source"] == "body.session_id"
    assert r.headers["X-Session-Id"] == "s-A"


def test_session_from_header_and_rebuilt():
    r = client.post("/v1/chat/completions", json={"messages": MSGS}, headers={"X-Session-Id": "s-B"})
    assert r.headers["X-Session-Id"] == "s-B"
    r = client.post("/v1/chat/completions", json={"messages": MSGS})
    assert r.headers["X-Session-Id"].startswith("rebuilt-")
    assert r.json()["x_agent"]["session_source"] == "rebuilt"


# ── 流式 ────────────────────────────────────────────────────────────────────


def test_stream_shape_and_same_text_as_non_stream():
    headers, lines = _stream({"stream": True, "session_id": "s-A", "messages": MSGS})
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["X-Session-Id"] == "s-A"
    assert lines[-1] == "data: [DONE]"

    chunks = _data_chunks(lines)
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert len({c["id"] for c in chunks}) == 1  # 同一次回答的所有块 id 相同

    non_stream = client.post("/v1/chat/completions", json={"session_id": "s-A", "messages": MSGS})
    assert _content(chunks) == non_stream.json()["choices"][0]["message"]["content"]


def test_stream_is_sentence_chunked():
    _, lines = _stream({"stream": True, "messages": MSGS})
    pieces = [c["choices"][0]["delta"]["content"] for c in _data_chunks(lines)[1:-1]]
    # 除最后一块外，每块都应以句末标点结尾或达到长度上限
    for p in pieces[:-1]:
        assert p[-1] in "。！？；!?;\n" or len(p) >= 40


# ── 请求不合法：只有这类返回非 200 ─────────────────────────────────────────


def test_invalid_json_400():
    r = client.post(
        "/v1/chat/completions", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_JSON"
    assert "minimal_example" in r.json()


@pytest.mark.parametrize("messages", [None, [], "hi", [{"content": "no role"}]])
def test_invalid_messages_400(messages):
    body = {} if messages is None else {"messages": messages}
    r = client.post("/v1/chat/completions", json=body)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_MESSAGES"


# ── 降级：后端出错也必须 200 + 可用内容 ──────────────────────────────────────


def _boom(messages, session_id):
    raise RuntimeError("后端炸了")


def _broken_midway(messages, session_id):
    def gen():
        yield "为您推荐咸肉蒸蛋。"
        yield "另外"
        raise RuntimeError("大模型断了")

    return Reply(pieces=gen())


def test_non_stream_degrades_on_error(monkeypatch):
    monkeypatch.setattr(pipeline, "answer", _boom)
    r = client.post("/v1/chat/completions", json={"messages": MSGS})
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == pipeline.fallback_text()
    assert r.json()["x_agent"]["degraded"] is True


def test_stream_degrades_on_error(monkeypatch):
    monkeypatch.setattr(pipeline, "answer", _boom)
    _, lines = _stream({"stream": True, "messages": MSGS})
    assert pipeline.fallback_text() in _content(_data_chunks(lines))
    assert lines[-1] == "data: [DONE]"


def test_stream_midway_error_still_finishes(monkeypatch):
    monkeypatch.setattr(pipeline, "answer", _broken_midway)
    _, lines = _stream({"stream": True, "messages": MSGS})
    chunks = _data_chunks(lines)
    text = _content(chunks)
    assert text.startswith("为您推荐咸肉蒸蛋。另外")  # 已生成的内容不丢
    assert app_module.MIDSTREAM_NOTE in text
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"  # 正常结束，不发 error 块
    assert lines[-1] == "data: [DONE]"


def test_empty_reply_is_never_blank(monkeypatch):
    monkeypatch.setattr(pipeline, "answer", lambda m, s: Reply(pieces=iter([])))
    _, lines = _stream({"stream": True, "messages": MSGS})
    assert _content(_data_chunks(lines)) == pipeline.fallback_text()


def test_heartbeat_when_backend_is_slow(monkeypatch):
    def slow(messages, session_id):
        time.sleep(0.3)
        return Reply(pieces=iter(["好的。"]))

    monkeypatch.setattr(pipeline, "answer", slow)
    monkeypatch.setattr(app_module, "HEARTBEAT_SECONDS", 0.05)
    _, lines = _stream({"stream": True, "messages": MSGS})
    assert ": keep-alive" in lines
    assert _content(_data_chunks(lines)) == "好的。"
