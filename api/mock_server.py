#!/usr/bin/env python3
"""Mock API —— 证明"公网链路可通"的最小实现。

为什么需要它
    初赛评分是通过公网 HTTP API 做的。"网络不通 / 端口被封 / 安全组没开"
    这三类问题只有真跑过才知道。所以先用 Mock 把"外部能 curl 通"锁死，
    再逐步把 Mock 换成真实链路。

它是什么（以及不是什么）
    是  —— 接口形状的参考实现。SSE 分块结构、Session 四条路径、错误降级
           全部按 contracts/api.md 实现。D 接真实链路时直接照这个形状来，
           不要另发明一套。
    不是 —— 另一套出答案的逻辑。回答内容一律由 api/pipeline 给出，
           与 api/app.py 同一条后端路径。Mock 自己不编菜名：编出来的推荐不过
           过敏过滤，评测说「我海鲜过敏」照样会推海鲜。
           pipeline.BACKEND 未接上时，回答是 pipeline 的骨架响应。

依赖
    HTTP 层只用 Python 标准库（3.11+）；后端链路需要 pydantic（pip install pydantic）。

用法
    python api/mock_server.py                     # 监听 0.0.0.0:8000（服务器用）
    python api/mock_server.py --host 127.0.0.1    # 本机自测（不触发防火墙弹窗）
    python api/mock_server.py --port 9000

    # 环境变量方式（云服务器上更省事）
    HOST=0.0.0.0 PORT=8000 python api/mock_server.py

可调参数（环境变量）
    MOCK_FIRST_TOKEN_MS   首 token 前的等待时长，默认 80。
                          A 用它验证 TTFT 埋点是否真的在计时。
    MOCK_CHUNK_MS         每个流式分块之间的间隔，默认 25。
    流式内容按句切块，等待后端时每 1.5 秒发送心跳。
"""

import argparse
import json
import logging
import os
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from typing import Any

if __package__:
    from . import pipeline
    from .session import rebuild_session_id
    from .session_header import decode_session_header, encode_session_header
    from .streaming import HEARTBEAT, MIDSTREAM_NOTE, SentenceBuffer
else:
    # 保留 python api/mock_server.py 的直接启动方式：
    # 把仓库根目录放进 sys.path，复用 api/ 下的会话规则和后端链路，不另写一份。
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from api import pipeline
    from api.session import rebuild_session_id
    from api.session_header import decode_session_header, encode_session_header
    from api.streaming import HEARTBEAT, MIDSTREAM_NOTE, SentenceBuffer

MODEL_NAME = "meal-agent"
DEFAULT_HOST = os.environ.get("HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("PORT", "8000"))

FIRST_TOKEN_MS = int(os.environ.get("MOCK_FIRST_TOKEN_MS", "80"))
CHUNK_MS = int(os.environ.get("MOCK_CHUNK_MS", "25"))
HEARTBEAT_SECONDS = 1.5

log = logging.getLogger(__name__)


def resolve_session(body: dict[str, Any], headers: Any) -> tuple[str, str]:
    """解析会话 ID，返回 (session_id, 来源)。

    优先级严格按 contracts/api.md §3：body.session_id > X-Session-Id
    > body.user > 从 messages 无状态重建。

    第 4 条是兜底，不是"以后再说"：评测脚本可能完全不传任何会话标识，
    缺了它多轮用例会直接全挂。伪 ID 只哈希 system + 首条非空 user 消息
    （与 api/session.py 同一实现），同一段对话追加轮次时 ID 保持不变。
    """
    sid = body.get("session_id")
    if isinstance(sid, str) and sid.strip():
        return sid.strip(), "body.session_id"

    sid = headers.get("X-Session-Id")
    if isinstance(sid, str) and sid.strip():
        return decode_session_header(sid.strip()), "header.X-Session-Id"

    sid = body.get("user")
    if isinstance(sid, str) and sid.strip():
        return sid.strip(), "body.user"

    return rebuild_session_id(body.get("messages")), "messages 无状态重建"


def _produce_stream(
    messages: list[Any], session_id: str, trace_id: str,
    events: Queue[tuple[str, Any]], stopped: Event,
) -> None:
    """阻塞后端在工作线程里运行；有界队列限制预取，对端断开后停止取片段。"""
    def send(kind: str, value: Any) -> bool:
        while not stopped.is_set():
            try:
                events.put((kind, value), timeout=0.1)
                return True
            except Full:
                continue
        return False

    pieces = None
    try:
        if stopped.is_set():
            return
        reply = pipeline.answer(messages, session_id)
        pieces = iter(reply.pieces)
        while not stopped.is_set():
            try:
                piece = next(pieces)
            except StopIteration:
                send("done", reply.degraded)
                return
            if not send("piece", str(piece)):
                return
    except Exception:
        log.exception("流式后端处理失败 trace_id=%s", trace_id)
        send("error", None)
    finally:
        close = getattr(pieces, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                log.exception("流式后端关闭失败 trace_id=%s", trace_id)


def sse_event(payload: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"


class MockHandler(BaseHTTPRequestHandler):
    """只用标准库实现的 OpenAI 兼容 Mock 端点。"""

    protocol_version = "HTTP/1.1"
    server_version = "meal-agent-mock/0.1"

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0]
        if route == "/healthz":
            # ready 按契约 §2.1：未就绪也返回 200，用字段表达。Mock 启动即可服务。
            self._send_json(
                200, {"status": "ok", "model": MODEL_NAME, "ready": True, "source": "mock"}
            )
        elif route == "/v1/models":
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [{"id": MODEL_NAME, "object": "model", "owned_by": "meal-agent"}],
                },
            )
        elif route == "/":
            self._send_json(
                200,
                {
                    "service": "meal-agent mock",
                    "endpoints": ["/healthz", "/v1/models", "/v1/chat/completions"],
                },
            )
        else:
            self._send_json(404, {"error": {"message": f"未知路径 {route}", "type": "not_found"}})

    def do_POST(self) -> None:
        trace_id = uuid.uuid4().hex[:12]
        started = time.perf_counter()
        route = self.path.split("?", 1)[0]

        if route != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": f"未知路径 {route}", "type": "not_found"}})
            return

        try:
            body = self._read_json_body()
        except ValueError as exc:
            # 请求体不合法 → 400 + 可读信息 + 最小可用示例（契约 §5）
            self._send_json(
                400,
                {
                    "error": {
                        "message": f"请求体不是合法 JSON：{exc}",
                        "type": "invalid_request_error",
                    },
                    "minimal_example": {
                        "model": MODEL_NAME,
                        "stream": True,
                        "session_id": "case-01",
                        "messages": [{"role": "user", "content": "晚餐想清淡一点，两个人吃"}],
                    },
                },
            )
            return

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            self._send_json(
                400,
                {
                    "error": {
                        "message": "messages 缺失或为空，至少需要一条消息",
                        "type": "invalid_request_error",
                    },
                    "minimal_example": {
                        "model": MODEL_NAME,
                        "stream": True,
                        "session_id": "case-01",
                        "messages": [{"role": "user", "content": "晚餐想清淡一点，两个人吃"}],
                    },
                },
            )
            return

        session_id, source = resolve_session(body, self.headers)

        if bool(body.get("stream")):
            degraded = self._send_stream(messages, session_id, trace_id)
        else:
            # 非流式收集整段；流式直接消费片段，不能在发送 SSE 前等完整回答。
            reply, degraded = pipeline.answer_text(messages, session_id, trace_id)
            self._send_json(
                200,
                {
                    "id": f"chatcmpl-mock-{trace_id}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": MODEL_NAME,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": reply},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                },
                extra_headers={"X-Session-Id": encode_session_header(session_id)},
            )

        elapsed_ms = (time.perf_counter() - started) * 1000
        self.log_message(
            "POST /v1/chat/completions stream=%s session=%s(%s) degraded=%s trace=%s %.0fms",
            bool(body.get("stream")),
            session_id,
            source,
            degraded,
            trace_id,
            elapsed_ms,
        )

    # ── 内部工具 ────────────────────────────────────────────────────────────

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ValueError("Content-Length 不是数字") from exc
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
            json.dumps(body, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("请求体包含无效 Unicode 字符") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(str(exc)) from exc
        if not isinstance(body, dict):
            raise ValueError("顶层必须是 JSON 对象")
        return body

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _write_chunk(self, payload: bytes) -> None:
        """手写 HTTP chunked 帧：<十六进制长度>\\r\\n<数据>\\r\\n"""
        self.wfile.write(b"%x\r\n" % len(payload) + payload + b"\r\n")
        self.wfile.flush()

    def _send_stream(self, messages: list[Any], session_id: str, trace_id: str) -> bool:
        """SSE 流式响应。分块结构与 contracts/api.md §4.2 完全一致。"""
        completion_id = f"chatcmpl-mock-{trace_id}"
        base = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": MODEL_NAME,
        }

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        # 反代（nginx / 云厂商网关）默认会缓冲，会把"逐字输出"变成"一次性吐出"
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Session-Id", encode_session_header(session_id))
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        events: Queue[tuple[str, Any]] = Queue(maxsize=1)
        stopped = Event()
        worker = Thread(
            target=_produce_stream,
            args=(messages, session_id, trace_id, events, stopped),
            daemon=True,
        )
        buf = SentenceBuffer()
        sent_nonblank = False
        degraded = False

        def content(text: str) -> None:
            nonlocal sent_nonblank
            sent_nonblank = sent_nonblank or bool(text.strip())
            payload = {**base, "choices": [{"index": 0, "delta": {"content": text}}]}
            self._write_chunk(sse_event(payload))
            time.sleep(CHUNK_MS / 1000)

        try:
            # 首块只给 role，与契约示例一致
            first = {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}}]}
            self._write_chunk(sse_event(first))
            worker.start()
            time.sleep(FIRST_TOKEN_MS / 1000)

            while True:
                try:
                    kind, value = events.get(timeout=HEARTBEAT_SECONDS)
                except Empty:
                    self._write_chunk(HEARTBEAT.encode("utf-8"))
                    continue
                if kind == "piece":
                    for sentence in buf.feed(value):
                        content(sentence)
                    complete = buf.flush_complete()
                    if complete:
                        content(complete)
                    continue
                rest = buf.flush()
                if rest:
                    content(rest)
                if kind == "error":
                    degraded = True
                    content(MIDSTREAM_NOTE if sent_nonblank else pipeline.fallback_text())
                elif not sent_nonblank:
                    degraded = True
                    content(pipeline.fallback_text())
                else:
                    degraded = bool(value)
                break

            tail = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            self._write_chunk(sse_event(tail))
            self._write_chunk(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # 客户端提前断开是常态（评测脚本可能只读前几个 token），不算错误
            self.log_message("客户端中途断开，已停止推送 session=%s", session_id)
        finally:
            stopped.set()
        return degraded

    def log_message(self, fmt: str, *args: Any) -> None:
        # fmt 来自标准库内部，参数个数由调用方保证，这里只做转发
        stamp = self.log_date_time_string()
        sys.stderr.write(f"[mock] {stamp} {fmt % args}\n")


class MockServer(ThreadingHTTPServer):
    """公网上扫描器、半截断开的连接很常见，默认 handle_error 会为每个都打整段 traceback。"""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            # 对端断开 / 超时：一行日志即可，不是服务端缺陷
            sys.stderr.write(f"[mock] 连接中断 {client_address[0]}：{type(exc).__name__}\n")
            return
        super().handle_error(request, client_address)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="meal-agent Mock API")
    parser.add_argument("--host", default=DEFAULT_HOST, help="监听地址，默认 0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口，默认 8000")
    args = parser.parse_args(argv)
    # 后端链路的降级、异常走 logging，统一打到 stderr，和请求日志一个前缀
    logging.basicConfig(level=logging.INFO, format="[mock] %(levelname)s %(name)s: %(message)s")

    server = MockServer((args.host, args.port), MockHandler)
    host, port = server.server_address[0], server.server_address[1]
    print(f"[mock] 已启动 http://{host}:{port}")
    if pipeline.BACKEND is None:
        print("[mock] 后端未接入（pipeline.BACKEND 为 None），回答为骨架响应")
    print(f"[mock] 自检：curl http://127.0.0.1:{port}/healthz")
    print(f"[mock] 从别的机器测：curl http://<公网IP>:{port}/healthz")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[mock] 收到 Ctrl+C，已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
