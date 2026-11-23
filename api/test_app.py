"""HTTP 层测试。CI 显式安装 fastapi + httpx，缺依赖时必须失败。"""

import json
import time

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import pipeline
from api.pipeline import Reply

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


def test_healthz(monkeypatch):
    monkeypatch.setattr(pipeline, "BACKEND", None)
    monkeypatch.setattr(pipeline, "_model", None)
    with TestClient(app_module.app) as live_client:
        r = live_client.get("/healthz")
        assert r.status_code == 200
        assert r.json()["status"] == "ok" and r.json()["ready"] is True


def test_unavailable_backend_reports_degraded_without_dishes(monkeypatch):
    monkeypatch.setattr(pipeline, "BACKEND", None)
    health = client.get("/healthz").json()
    assert health["ready"] is False and health["source"] == "safe_fallback"

    body = {"messages": [{"role": "user", "content": "我对鸡蛋过敏"}]}
    data = client.post("/v1/chat/completions", json=body).json()
    text = data["choices"][0]["message"]["content"]
    assert data["x_agent"]["degraded"] is True and data["x_agent"]["recipe_ids"] == []
    assert "咸肉蒸蛋" not in text

    _, lines = _stream({**body, "stream": True})
    chunks = _data_chunks(lines)
    assert _content(chunks) == text
    assert chunks[-1]["x_agent"] == {"degraded": True, "recipe_ids": []}
    assert lines[-1] == "data: [DONE]"


def test_transports_return_the_actual_recipe_ids(monkeypatch, tmp_path):
    from api import backend
    from dialog.session import SessionStore
    from web.serve import recipe_index

    monkeypatch.setattr(pipeline, "BACKEND", backend.build())
    monkeypatch.setattr(pipeline, "_model", None)
    store = SessionStore(db_path=tmp_path / "ids.db")
    monkeypatch.setattr(pipeline, "_store", store)
    try:
        body = {"messages": [{"role": "user", "content": "两个人吃晚饭，必须用三花淡奶"}]}
        data = client.post("/v1/chat/completions", json=body).json()
        _, lines = _stream({**body, "stream": True})
        recipe_ids = data["x_agent"]["recipe_ids"]
        assert _data_chunks(lines)[-1]["x_agent"]["recipe_ids"] == recipe_ids
        assert "r0251" in recipe_ids and "r0076" not in recipe_ids
        cards = recipe_index()
        assert cards["r0251"]["name"] == cards["r0076"]["name"] == "马拉糕"
        assert "三花淡奶" in {item["name"] for item in cards["r0251"]["ingredients"]}
        assert "三花淡奶" not in {item["name"] for item in cards["r0076"]["ingredients"]}
    finally:
        store.close()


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


# 下面这些替身都多接一个可选参数 profile_id：pipeline.answer 自 2026-10-06 起多了这个
# 形参（P0-0 修复：健康档案编号要透传到会话层）。实参按位置传，替身自己不消费它，
# 加它只是为了让替身跟上签名，断言的意图一字未改。
def _boom(messages, session_id, profile_id=None):
    raise RuntimeError("后端炸了")


def _broken_midway(messages, session_id, profile_id=None):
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
    monkeypatch.setattr(pipeline, "answer", lambda m, s, profile_id=None: Reply(pieces=iter([])))
    _, lines = _stream({"stream": True, "messages": MSGS})
    assert _content(_data_chunks(lines)) == pipeline.fallback_text()


def test_heartbeat_when_backend_is_slow(monkeypatch):
    def slow(messages, session_id, profile_id=None):
        time.sleep(0.3)
        return Reply(pieces=iter(["好的。"]))

    monkeypatch.setattr(pipeline, "answer", slow)
    monkeypatch.setattr(app_module, "HEARTBEAT_SECONDS", 0.05)
    _, lines = _stream({"stream": True, "messages": MSGS})
    assert ": keep-alive" in lines
    assert _content(_data_chunks(lines)) == "好的。"


@pytest.mark.parametrize("field", ["user", "session_id"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("session_id", ["小明", "会话一", "a\r\nX-Injected: yes", "utf8:literal", "\U0001f600"])
def test_session_header_safe_and_reusable(monkeypatch, field, stream, session_id):
    seen = []

    def answer(messages, sid, profile_id=None):
        seen.append(sid)
        return Reply(pieces=iter(["好的。 "]))

    monkeypatch.setattr(pipeline, "answer", answer)
    first = client.post(
        "/v1/chat/completions", json={field: session_id, "stream": stream, "messages": MSGS}
    )
    assert first.status_code == 200
    header = first.headers["X-Session-Id"]
    assert header.isascii() and "\r" not in header and "\n" not in header
    if stream:
        assert first.text.rstrip().endswith("data: [DONE]")
    else:
        assert first.json()["x_agent"]["session_id"] == session_id
    second = client.post(
        "/v1/chat/completions", json={"messages": MSGS}, headers={"X-Session-Id": header}
    )
    assert second.status_code == 200
    assert second.json()["x_agent"]["session_id"] == session_id
    assert second.headers["X-Session-Id"] == header
    assert seen == [session_id, session_id]


@pytest.mark.parametrize("pieces", [[], [""], ["", ""], [" ", "\n", "\t"], [" " * 100], ["\u3000"]])
def test_non_stream_empty_reply_is_never_blank(monkeypatch, pieces):
    monkeypatch.setattr(pipeline, "answer", lambda m, s, profile_id=None: Reply(pieces=iter(pieces)))
    response = client.post("/v1/chat/completions", json={"messages": MSGS})
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == pipeline.fallback_text()
    assert response.json()["x_agent"]["degraded"] is True


@pytest.mark.parametrize("pieces", [[" ", "\n", "\t"], [" " * 100], ["\u3000"]])
@pytest.mark.parametrize("broken", [False, True])
def test_stream_whitespace_reply_falls_back(monkeypatch, pieces, broken):
    def generate():
        yield from pieces
        if broken:
            raise RuntimeError("backend interrupted")

    monkeypatch.setattr(pipeline, "answer", lambda m, s, profile_id=None: Reply(pieces=generate()))
    _, lines = _stream({"stream": True, "messages": MSGS})
    chunks = _data_chunks(lines)
    assert _content(chunks).strip() == pipeline.fallback_text()
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert lines[-1] == "data: [DONE]"


@pytest.mark.parametrize("stream", [False, True])
def test_nonblank_reply_preserves_whitespace(monkeypatch, stream):
    pieces = [" " * 50, "好的。", "\n\t"]
    monkeypatch.setattr(pipeline, "answer", lambda m, s, profile_id=None: Reply(pieces=iter(pieces)))
    response = client.post("/v1/chat/completions", json={"stream": stream, "messages": MSGS})
    assert response.status_code == 200
    if stream:
        text = _content(_data_chunks(response.text.splitlines()))
    else:
        text = response.json()["choices"][0]["message"]["content"]
        assert response.json()["x_agent"]["degraded"] is False
    assert text == "".join(pieces)


@pytest.mark.parametrize("field", ["user", "session_id", "messages"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("invalid", ["\ud800", "\udfff"])
def test_invalid_unicode_returns_400_before_backend(monkeypatch, field, stream, invalid):
    def unexpected_answer(*args):
        pytest.fail("Invalid Unicode must be rejected before calling the backend")

    monkeypatch.setattr(pipeline, "answer", unexpected_answer)
    body = {"messages": MSGS, "stream": stream}
    body[field] = [{"role": "user", "content": invalid}] if field == "messages" else invalid
    response = client.post(
        "/v1/chat/completions",
        content=json.dumps(body).encode("ascii"),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_JSON"
    assert response.json()["error"]["type"] == "invalid_request_error"
