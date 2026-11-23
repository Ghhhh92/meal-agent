"""通过真实 HTTP 连接覆盖 Mock 的两条响应头写入路径。"""

import json
from contextlib import suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from threading import Event, Thread

import pytest

from api import mock_server, pipeline
from dialog.session import SessionStore
from dialog.test_turn import FakeBackend


@pytest.fixture
def mock_address(monkeypatch):
    # 替身多接一个可选参数 profile_id：pipeline.answer / answer_text 自 2026-10-06 起多了这个
    # 形参（P0-0 修复：健康档案编号要透传到会话层）。实参按位置传，替身自己不消费它。
    monkeypatch.setattr(mock_server, "FIRST_TOKEN_MS", 0)
    monkeypatch.setattr(mock_server, "CHUNK_MS", 0)
    monkeypatch.setattr(
        mock_server.pipeline,
        "answer_text",
        lambda messages, sid, trace, profile_id=None: (sid, False, ()),
    )
    monkeypatch.setattr(
        pipeline,
        "answer",
        lambda messages, sid, profile_id=None: pipeline.Reply(pieces=iter([sid])),
    )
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


GROUNDED_NOTE = "蒜蓉西兰花清爽，番茄蛋汤暖胃，一菜一汤很家常。"


@pytest.mark.parametrize(
    ("status", "choice", "timeout"),
    [
        (200, GROUNDED_NOTE, False),
        (429, "", False),
        (200, "1. 未验证菜品", False),
        (200, "蒜蓉西兰花配红烧肉，荤素都有。", False),
        (200, GROUNDED_NOTE, True),
    ],
)
def test_model_explanation_follows_the_rule_menu(live_mock, monkeypatch, status, choice, timeout):
    requests = Queue()
    release = Event()

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.put((self.path, self.headers.get("Authorization"), body))
            if not release.wait(timeout=5):
                return
            payload = json.dumps({"choices": [{"message": {"content": choice}}]}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(payload)

    user_text = "我对鱼过敏，晚饭想吃两道菜"
    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as upstream:
        thread = Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv("MEAL_AGENT_LLM_BASE_URL", f"http://127.0.0.1:{upstream.server_port}/v1")
        monkeypatch.setenv("MEAL_AGENT_LLM_MODEL", "test-model")
        monkeypatch.setenv("MEAL_AGENT_LLM_API_KEY", "test-key")
        monkeypatch.setenv("MEAL_AGENT_LLM_TIMEOUT_S", "0.5" if timeout else "4")
        monkeypatch.setattr(pipeline, "_model", None)
        assert pipeline.configure_model()
        connection = HTTPConnection(*live_mock, timeout=3)
        try:
            connection.request(
                "POST",
                "/v1/chat/completions",
                body=json.dumps({"stream": True, "messages": [{"role": "user", "content": user_text}]}),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            contents = []
            assert response.status == 200
            for line in response:
                if line.startswith(b"data: {"):
                    content = json.loads(line[6:])["choices"][0]["delta"].get("content")
                    if content:
                        contents.append(content)
                if contents:
                    break
            assert contents and contents[0].startswith("为您安排")
            path, auth, payload = requests.get(timeout=3)
            assert path == "/v1/chat/completions" and auth == "Bearer test-key"
            assert payload["model"] == "test-model" and payload["stream"] is False
            sent = json.dumps(payload, ensure_ascii=False)
            assert user_text not in sent and "过敏" not in sent and "会话" not in sent
            if not timeout:
                release.set()
            for line in response:
                if line.startswith(b"data: {"):
                    contents.append(json.loads(line[6:])["choices"][0]["delta"].get("content", ""))
                if line == b"data: [DONE]\n":
                    break
            else:
                pytest.fail("流式回复没有正常结束")
            text = "".join(contents)
            assert "清蒸鲈鱼" not in text and "未验证菜品" not in text and "红烧肉" not in text
            assert pipeline.CORRECTION_HINT in text
            success = status == 200 and choice == GROUNDED_NOTE and not timeout
            assert (f"搭配说明：{GROUNDED_NOTE}" in text) == success
        finally:
            release.set()
            connection.close()
            upstream.shutdown()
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


def test_mock_healthz_reports_ready(live_mock):
    connection = HTTPConnection(*live_mock, timeout=5)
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


@pytest.mark.parametrize("stream", [False, True])
def test_mock_degrades_when_pipeline_raises(live_mock, monkeypatch, stream):
    def boom(messages, session_id, profile_id=None):
        raise RuntimeError("backend down")

    monkeypatch.setattr(pipeline, "answer", boom)
    text = _chat(live_mock, [{"role": "user", "content": "晚饭"}], stream)
    assert text == pipeline.fallback_text()


@pytest.mark.parametrize("stream", [False, True])
def test_mock_interleaved_histories_keep_allergy(live_mock, stream):
    opening = {"role": "user", "content": "两个人吃晚饭"}
    a = [opening, {"role": "user", "content": "我对鱼过敏"}]
    b = [opening, {"role": "user", "content": "想吃清淡点"}]
    assert "清蒸鲈鱼" not in _chat(live_mock, a, stream)
    _chat(live_mock, b, stream)
    assert "清蒸鲈鱼" not in _chat(live_mock, [*a, {"role": "user", "content": "换一道"}], stream)


def _read_event(response):
    lines = []
    while line := response.readline().decode("utf-8"):
        lines.append(line)
        if line == "\n":
            break
    return "".join(lines)


@pytest.mark.parametrize("blocked_at", ["startup", "next_piece"])
def test_mock_stream_sends_content_and_heartbeats_before_backend_finishes(
    live_mock, monkeypatch, blocked_at
):
    release = Event()
    entered = Event()
    monkeypatch.setattr(mock_server, "HEARTBEAT_SECONDS", 0.02, raising=False)

    def wait():
        entered.set()
        assert release.wait(5), "测试后端未被释放"

    def answer(messages, sid, profile_id=None):
        if blocked_at == "startup":
            wait()

        def pieces():
            yield "第一句已生成。"
            if blocked_at == "next_piece":
                wait()
            yield "第二句。"

        return pipeline.Reply(pieces=pieces())

    monkeypatch.setattr(pipeline, "answer", answer)
    connection = HTTPConnection(*live_mock, timeout=2)
    try:
        connection.request(
            "POST", "/v1/chat/completions",
            body=json.dumps({"messages": [{"role": "user", "content": "晚饭"}], "stream": True}),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(_read_event(response)[6:])["choices"][0]["delta"] == {"role": "assistant"}
        assert entered.wait(2)
        if blocked_at == "next_piece":
            event = json.loads(_read_event(response)[6:])
            assert event["choices"][0]["delta"]["content"] == "第一句已生成。"
        assert _read_event(response) == ": keep-alive\n\n"
        assert not release.is_set()
        release.set()
        assert response.read().decode("utf-8").rstrip().endswith("data: [DONE]")
    finally:
        release.set()
        connection.close()


@pytest.mark.parametrize("text", ["", " \n\t"])
def test_mock_empty_stream_degrades(mock_address, monkeypatch, text):
    monkeypatch.setattr(
        pipeline, "answer", lambda messages, sid, profile_id=None: pipeline.Reply(pieces=iter([text]))
    )
    reply = _chat(mock_address, [{"role": "user", "content": "晚饭"}], stream=True)
    assert reply.strip() == pipeline.fallback_text()


def test_mock_stream_preserves_partial_content_on_failure(mock_address, monkeypatch):
    def pieces():
        yield "已经生成的内容"
        raise RuntimeError("generation failed")

    monkeypatch.setattr(
        pipeline, "answer", lambda messages, sid, profile_id=None: pipeline.Reply(pieces=pieces())
    )
    reply = _chat(mock_address, [{"role": "user", "content": "晚饭"}], stream=True)
    assert reply.startswith("已经生成的内容")
    assert "后续内容生成出了点问题" in reply
    assert pipeline.fallback_text() not in reply


def test_mock_stream_worker_stops_when_output_queue_is_full(monkeypatch):
    events = Queue(maxsize=1)
    stopped = Event()
    waiting = Event()
    closed = Event()

    def pieces():
        try:
            yield "第一句。"
            waiting.set()
            yield "第二句。"
            pytest.fail("输出停止后不能继续读取后端")
        finally:
            closed.set()

    monkeypatch.setattr(
        pipeline, "answer", lambda messages, sid, profile_id=None: pipeline.Reply(pieces=pieces())
    )
    worker = Thread(target=mock_server._produce_stream, args=([], "s", "trace", events, stopped))
    worker.start()
    try:
        assert waiting.wait(2)
        assert events.full()
    finally:
        stopped.set()
        worker.join(timeout=2)
    assert not worker.is_alive()
    assert closed.is_set()
