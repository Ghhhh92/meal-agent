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
    不是 —— 真实推荐结果。返回内容明确标注来源为 mock，禁止当成真实输出。

零依赖
    只用 Python 标准库（3.11+），不需要 pip install。

用法
    python api/mock_server.py                     # 监听 0.0.0.0:8000（服务器用）
    python api/mock_server.py --host 127.0.0.1    # 本机自测（不触发防火墙弹窗）
    python api/mock_server.py --port 9000

    # 环境变量方式（云服务器上更省事）
    HOST=0.0.0.0 PORT=8000 python api/mock_server.py

可调参数（环境变量，都是毫秒）
    MOCK_FIRST_TOKEN_MS   首 token 前的等待时长，默认 80。
                          A 用它验证 TTFT 埋点是否真的在计时。
    MOCK_CHUNK_MS         每个流式分块之间的间隔，默认 25。
    MOCK_CHARS_PER_CHUNK  每个分块包含几个字符，默认 4。
"""

import argparse
import csv
import hashlib
import io
import json
import os
import random
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

if __package__:
    from .session_header import decode_session_header, encode_session_header
else:
    # 保留 python api/mock_server.py 的零依赖直接启动方式。
    from session_header import decode_session_header, encode_session_header

MODEL_NAME = "meal-agent"
DEFAULT_HOST = os.environ.get("HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("PORT", "8000"))

FIRST_TOKEN_MS = int(os.environ.get("MOCK_FIRST_TOKEN_MS", "80"))
CHUNK_MS = int(os.environ.get("MOCK_CHUNK_MS", "25"))
CHARS_PER_CHUNK = max(1, int(os.environ.get("MOCK_CHARS_PER_CHUNK", "4")))

RISKY_WORDS = ("过敏", "忌口", "不吃", "不能吃", "禁忌")
PERSON_WORDS = ("一个人", "两个人", "三个人", "四个人", "五人", "六人")
LIGHT_WORDS = ("清淡", "减脂", "低脂", "少油", "减肥", "清蒸")

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "recipes_sample_2000.csv"

# CSV 读不到时的兜底菜名。列表里的名字都是实测从官方 CSV 里抄出来的，
# 不是编造的 —— 否则 E 的存在性校验会直接判成幻觉。
FALLBACK_DISHES: tuple[str, ...] = (
    "蚝油生菜",
    "蒸菜卷",
    "咸肉蒸蛋",
    "清蒸海蛎子",
    "家常鲈鱼",
    "蔬菜焗蝴蝶面",
    "红糖姜枣茶",
    "脆香猪排",
)


def load_dish_pool() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """读官方菜谱 CSV（GBK），返回 (全部菜名, 清淡类菜名)。

    为什么启动时就加载：Mock 的返回文本里出现的菜名必须真的在官方库里，
    否则"菜谱真实性"这一项会被判成幻觉。宁可读不到就退回顾兜底清单。
    """
    try:
        raw = CSV_PATH.read_bytes().decode("gbk")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"[warn] 读不到菜谱库（{exc}），改用兜底菜名清单", file=sys.stderr)
        return FALLBACK_DISHES, FALLBACK_DISHES

    all_names: list[str] = []
    light_names: list[str] = []
    for row in csv.reader(io.StringIO(raw)):
        if len(row) < 4 or row[0] == "名称":
            continue
        name = row[0].strip()
        if not name:
            continue
        all_names.append(name)
        if any(word in row[3] for word in LIGHT_WORDS):
            light_names.append(name)

    if not all_names:
        print("[warn] 菜谱库里没解析出菜名，改用兜底清单", file=sys.stderr)
        return FALLBACK_DISHES, FALLBACK_DISHES

    print(f"[info] 已加载菜名池：全部 {len(all_names)} 道 / 清淡 {len(light_names)} 道")
    return tuple(all_names), tuple(light_names or all_names)


ALL_DISHES, LIGHT_DISHES = load_dish_pool()


def resolve_session(body: dict[str, Any], headers: Any) -> tuple[str, str]:
    """解析会话 ID，返回 (session_id, 来源)。

    优先级严格按 contracts/api.md §3：body.session_id > X-Session-Id
    > body.user > 从 messages 无状态重建。

    第 4 条是兜底，不是"以后再说"：评测脚本可能完全不传任何会话标识，
    缺了它多轮用例会直接全挂。这里用 messages 内容的哈希做稳定的伪 ID，
    保证"同样的一段对话 → 同样的 ID"。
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

    messages = body.get("messages")
    fingerprint = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16]
    return f"rebuilt-{digest}", "messages 无状态重建"


def detect_persons(text: str) -> str:
    """从用户话里粗略判断人数。多人场景按官方口径只看对话提到的内容。"""
    for word in PERSON_WORDS:
        if word in text:
            return {"一个人": "1 人", "两个人": "2 人", "三个人": "3 人"}.get(word, word)
    for digit in "123456":
        if f"{digit}人" in text or f"{digit} 人" in text:
            return f"{digit} 人"
    return ""


def build_reply(body: dict[str, Any], session_id: str, source: str) -> str:
    """拼一段结构完整的假推荐文案。

    确定性：同一条请求永远得到同一份回答（用 session_id + 用户原话做种子），
    否则 D 联调和 E 做回归时会一直遇到"上次还好好的"。
    """
    messages = body.get("messages") or []
    last_user = ""
    for item in reversed(messages):
        if isinstance(item, dict) and item.get("role") == "user":
            content = item.get("content")
            if isinstance(content, str) and content:
                last_user = content
                break

    persons = detect_persons(last_user)
    risky = [word for word in RISKY_WORDS if word in last_user]
    light = any(word in last_user for word in LIGHT_WORDS)
    pool = LIGHT_DISHES if light else ALL_DISHES

    rng = random.Random(f"{session_id}|{last_user}")
    picked = rng.sample(pool, k=min(3, len(pool)))

    notes: list[str] = []
    if risky:
        notes.append(f"已按「{'、'.join(risky)}」在检索前剔除违规菜谱（硬约束前置过滤）")
    if persons:
        notes.append(f"按 {persons} 份量配菜")
    if light:
        notes.append("偏向清淡做法，蒸煮为主")
    if len(messages) > 1:
        notes.append(f"这是本会话第 {len(messages)} 条消息，已带上文")

    lines = [
        "【Mock 响应】系统尚未接入真实检索与模型，以下内容仅用于验证接口连通与流式格式。",
        "",
        f"收到您的需求：「{last_user.strip()[:40]}」",
    ]
    if notes:
        lines.append("处理说明：" + "；".join(notes) + "。")
    lines.append("")
    lines.append("为您推荐：" + "、".join(picked) + "。")
    lines.append("")
    lines.append(f"（会话 {session_id} ｜ 解析来源：{source} ｜ 数据来源：mock ｜ 菜名取自官方菜谱库）")
    return "\n".join(lines)


def chunk_text(text: str, size: int) -> list[str]:
    """按固定字符数切分，模拟逐字往外蹦的效果。"""
    return [text[i : i + size] for i in range(0, len(text), size)]


def sse_event(payload: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"


class MockHandler(BaseHTTPRequestHandler):
    """只用标准库实现的 OpenAI 兼容 Mock 端点。"""

    protocol_version = "HTTP/1.1"
    server_version = "meal-agent-mock/0.1"

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0]
        if route == "/healthz":
            self._send_json(200, {"status": "ok", "source": "mock", "model": MODEL_NAME})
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

        # 契约红线：内部异常也不许返回裸 5xx，必须给降级输出。
        try:
            reply = build_reply(body, session_id, source)
        except Exception as exc:  # 兜底降级：任何异常都不能让它冒到 HTTP 层
            reply = (
                "【降级响应】Mock 内部异常，已返回最小可用回复。"
                f"（trace_id={trace_id}，原因：{type(exc).__name__}）"
            )

        if bool(body.get("stream")):
            self._send_stream(reply, session_id, trace_id)
        else:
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
            "POST /v1/chat/completions stream=%s session=%s trace=%s %.0fms",
            bool(body.get("stream")),
            session_id,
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

    def _send_stream(self, reply: str, session_id: str, trace_id: str) -> None:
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

        try:
            # 首块只给 role，与契约示例一致
            first = {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}}]}
            self._write_chunk(sse_event(first))
            time.sleep(FIRST_TOKEN_MS / 1000)

            for piece in chunk_text(reply, CHARS_PER_CHUNK):
                payload = {**base, "choices": [{"index": 0, "delta": {"content": piece}}]}
                self._write_chunk(sse_event(payload))
                time.sleep(CHUNK_MS / 1000)

            tail = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            self._write_chunk(sse_event(tail))
            self._write_chunk(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # 客户端提前断开是常态（评测脚本可能只读前几个 token），不算错误
            self.log_message("客户端中途断开，已停止推送 session=%s", session_id)

    def log_message(self, fmt: str, *args: Any) -> None:
        # fmt 来自标准库内部，参数个数由调用方保证，这里只做转发
        stamp = self.log_date_time_string()
        sys.stderr.write(f"[mock] {stamp} {fmt % args}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="meal-agent Mock API（零依赖）")
    parser.add_argument("--host", default=DEFAULT_HOST, help="监听地址，默认 0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口，默认 8000")
    args = parser.parse_args(argv)

    server = ThreadingHTTPServer((args.host, args.port), MockHandler)
    server.daemon_threads = True
    host, port = server.server_address[0], server.server_address[1]
    print(f"[mock] 已启动 http://{host}:{port}")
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
