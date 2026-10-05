"""通过真实 HTTP 连接覆盖 Mock 的两条响应头写入路径。"""

import json
from http.client import HTTPConnection
from threading import Thread

import pytest

from api import mock_server, pipeline
from dialog.session import SessionStore
from dialog.test_turn import FakeBackend


@pytest.fixture
def mock_address(monkeypatch):
    monkeypatch.setattr(mock_server, "FIRST_TOKEN_MS", 0)
    monkeypatch.setattr(mock_server, "CHUNK_MS", 0)
    monkeypatch.setattr(mock_server.pipeline, "answer_text", lambda messages, sid, trace: (sid, False))
    yield from _serve()


def _serve():
    server = mock_server.MockServer(("127.0.0.1", 0), mock_server.MockHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def live_mock(monkeypatch, tmp_path):
    """不替换回答：Mock 真走 pipeline，后端用 dialog/test_turn 的假检索 + 假过滤。"""
    monkeypatch.setattr(mock_server, "FIRST_TOKEN_MS", 0)
    monkeypatch.setattr(mock_server, "CHUNK_MS", 0)
    monkeypatch.setattr(pipeline, "BACKEND", FakeBackend().backend())
    store = SessionStore(db_path=tmp_path / "s.db")
    monkeypatch.setattr(pipeline, "_store", store)
    yield from _serve()
    store.close()


@pytest.mark.parametrize("field", ["user", "session_id"])
@pytest.mark.parametrize("stream", [False, True])
def test_mock_non_ascii_session_round_trip(mock_address, field, stream):
    def post(body, extra_headers=None):
        connection = HTTPConnection(*mock_address, timeout=5)
        try:
            connection.request(
                "POST",
                "/v1/chat/completions",
                body=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", **(extra_headers or {})},
            )
            response = connection.getresponse()
            return response.status, response.getheader("X-Session-Id"), response.read().decode("utf-8")
        finally:
            connection.close()

    messages = [{"role": "user", "content": "hi"}]
    status, header, text = post({field: "会话一", "stream": stream, "messages": messages})
    assert status == 200
    assert header.isascii()
    if stream:
        chunks = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: {")]
        assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == "会话一"
        assert text.rstrip().endswith("data: [DONE]")
    else:
        assert json.loads(text)["choices"][0]["message"]["content"] == "会话一"
    status, repeated_header, text = post({"messages": messages}, {"X-Session-Id": header})
    assert status == 200
    assert repeated_header == header
    assert json.loads(text)["choices"][0]["message"]["content"] == "会话一"


@pytest.mark.parametrize("field", ["user", "session_id", "messages"])
@pytest.mark.parametrize("stream", [False, True])
def test_mock_invalid_unicode_returns_400(mock_address, field, stream):
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": stream}
    body[field] = [{"role": "user", "content": "\ud800"}] if field == "messages" else "\ud800"
    connection = HTTPConnection(*mock_address, timeout=5)
    try:
        connection.request(
            "POST", "/v1/chat/completions", body=json.dumps(body).encode("ascii"),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        assert response.status == 400
        assert json.loads(response.read())["error"]["type"] == "invalid_request_error"
    finally:
        connection.close()


def test_mock_rebuilt_session_id_stable_across_turns(mock_address):
    def post(messages):
        connection = HTTPConnection(*mock_address, timeout=5)
        try:
            connection.request(
                "POST", "/v1/chat/completions", body=json.dumps({"messages": messages}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            response.read()
            return response.getheader("X-Session-Id")
        finally:
            connection.close()

    turn1 = [{"role": "system", "content": "s"}, {"role": "user", "content": "晚餐两个人"}]
    turn2 = turn1 + [{"role": "assistant", "content": "好的"}, {"role": "user", "content": "我海鲜过敏"}]
    other = [{"role": "system", "content": "s"}, {"role": "user", "content": "午餐一个人"}]
    first = post(turn1)
    assert first.startswith("rebuilt-")
    assert post(turn2) == first
    assert post(other) != first


def test_mock_healthz_reports_ready(mock_address):
    connection = HTTPConnection(*mock_address, timeout=5)
    try:
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["ready"] is True
    finally:
        connection.close()


def test_mock_server_disconnect_logs_one_line(capsys):
    server = mock_server.MockServer(("127.0.0.1", 0), mock_server.MockHandler)
    try:
        try:
            raise ConnectionResetError("peer reset")
        except ConnectionResetError:
            server.handle_error(None, ("203.0.113.9", 4321))
    finally:
        server.server_close()
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert err.count("\n") == 1 and "ConnectionResetError" in err


def _chat(address, messages, stream=False):
    connection = HTTPConnection(*address, timeout=5)
    try:
        body = json.dumps({"messages": messages, "stream": stream}).encode("utf-8")
        connection.request(
            "POST", "/v1/chat/completions", body=body, headers={"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        raw = response.read().decode("utf-8")
    finally:
        connection.close()
    if not stream:
        return json.loads(raw)["choices"][0]["message"]["content"]
    chunks = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
    return "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)


@pytest.mark.parametrize("stream", [False, True])
def test_mock_answers_through_pipeline_and_respects_allergy(live_mock, stream):
    """评审实测的扣分路径：说了海鲜过敏，同一段对话第二轮不能再推鱼。"""
    history = [{"role": "user", "content": "两个人吃晚饭"}]
    first = _chat(live_mock, history, stream)
    assert "清蒸鲈鱼" in first
    assert "【Mock 响应】" not in first

    history += [{"role": "assistant", "content": first}, {"role": "user", "content": "我海鲜过敏"}]
    second = _chat(live_mock, history, stream)
    assert "清蒸鲈鱼" not in second
    assert "已为您调整" in second


def test_mock_degrades_when_pipeline_raises(live_mock, monkeypatch):
    def boom(messages, session_id):
        raise RuntimeError("backend down")

    monkeypatch.setattr(pipeline, "answer", boom)
    text = _chat(live_mock, [{"role": "user", "content": "晚饭"}])
    assert text == pipeline.fallback_text()
