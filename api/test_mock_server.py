"""通过真实 HTTP 连接覆盖 Mock 的两条响应头写入路径。"""

import json
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Thread

import pytest

from api import mock_server


@pytest.fixture
def mock_address(monkeypatch):
    monkeypatch.setattr(mock_server, "FIRST_TOKEN_MS", 0)
    monkeypatch.setattr(mock_server, "CHUNK_MS", 0)
    monkeypatch.setattr(mock_server, "build_reply", lambda body, sid, source: sid)
    server = ThreadingHTTPServer(("127.0.0.1", 0), mock_server.MockHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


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
