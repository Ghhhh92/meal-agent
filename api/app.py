"""OpenAI 兼容的 HTTP 服务（真实服务，替换 api/mock_server.py）。

对外形状严格按 contracts/api.md。业务逻辑一律不写在这里，只调 api/pipeline.answer()。

启动：
    python -m api.app                        # 监听 0.0.0.0:8000
    python -m api.app --host 127.0.0.1 --port 18000
    uvicorn api.app:app --host 0.0.0.0 --port 8000
"""

import argparse
import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from api import backend, pipeline
from api.session import resolve_session
from api.session_header import encode_session_header
from api.streaming import (
    DONE,
    HEARTBEAT,
    MIDSTREAM_NOTE,
    SentenceBuffer,
    chunk_base,
    content_chunk,
    new_completion_id,
    role_chunk,
    sse,
    stop_chunk,
)

MODEL_NAME = "meal-agent"

# 等后端出第一句话超过这个秒数，就发一次心跳，防止网关断连（契约 §5.1）
HEARTBEAT_SECONDS = 1.5

MINIMAL_EXAMPLE = {
    "model": MODEL_NAME,
    "stream": True,
    "messages": [{"role": "user", "content": "晚餐想清淡一点，两个人吃"}],
}

log = logging.getLogger("meal-agent.api")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # 启动时接上真实检索和硬约束过滤，并预读菜谱卡片。测试里不进 lifespan，各自注入假后端。
    backend.install()
    pipeline.configure_model()
    yield


app = FastAPI(
    title="meal-agent", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
)


# ── 错误响应 ────────────────────────────────────────────────────────────────


def error_response(
    status: int, code: str, message: str, param: str | None = None, example: bool = False
) -> JSONResponse:
    """OpenAI 结构的错误体（契约 §6.1）。"""
    payload: dict[str, Any] = {
        "error": {
            "message": message,
            "type": "invalid_request_error" if status < 500 else "server_error",
            "code": code,
            "param": param,
        }
    }
    if example:
        payload["minimal_example"] = MINIMAL_EXAMPLE
    return JSONResponse(payload, status_code=status)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # FastAPI 默认返回 {"detail": ...}，这里统一改成 OpenAI 结构
    if exc.status_code == 404:
        return error_response(404, "NOT_FOUND", f"未知路径 {request.url.path}")
    return error_response(exc.status_code, "INVALID_REQUEST", str(exc.detail))


# ── 端点 ────────────────────────────────────────────────────────────────────


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"status": "ok", "model": MODEL_NAME, **pipeline.runtime_status()}


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [{"id": MODEL_NAME, "object": "model", "owned_by": "meal-agent"}],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Any:
    trace_id = uuid.uuid4().hex[:12]

    # 手动解析请求体，而不是用 pydantic 自动校验：
    # 自动校验失败会返回 422 + FastAPI 自己的格式，不符合契约。
    try:
        body = json.loads(await request.body() or b"{}")
        # JSON 转义可携带孤立代理字符，必须在会话哈希和响应编码前拒绝。
        json.dumps(body, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return error_response(400, "INVALID_JSON", "请求体包含无效 Unicode 字符", example=True)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return error_response(400, "INVALID_JSON", f"请求体不是合法 JSON：{exc}", example=True)
    if not isinstance(body, dict):
        return error_response(400, "INVALID_JSON", "请求体顶层必须是 JSON 对象", example=True)

    messages = body.get("messages")
    if not _messages_ok(messages):
        return error_response(
            400,
            "INVALID_MESSAGES",
            "messages 缺失、为空或格式不对，至少需要一条 {role, content} 消息",
            param="messages",
            example=True,
        )

    session_id, source = resolve_session(body, request.headers)
    headers = {"X-Session-Id": encode_session_header(session_id)}
    # 健康档案编号（契约 §4.1）：原样透传，合法性与 1–50 范围由 dialog 层校验。
    # 不传即 None —— 只靠对话内容工作，这是官方用例走的主路径。
    profile_id = pipeline.profile_id_of(body)
    try:
        options = pipeline.nutrition_options(body)
    except ValueError as exc:
        return error_response(400, "INVALID_NUTRITION_MEMBERS", str(exc), param="nutrition_members")

    if body.get("stream") is True:
        headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return StreamingResponse(
            _event_stream(messages, session_id, trace_id, profile_id, **options),
            media_type="text/event-stream; charset=utf-8",
            headers=headers,
        )

    text, degraded, recipe_ids = await asyncio.to_thread(
        pipeline.answer_text, messages, session_id, trace_id, profile_id, **options
    )
    return JSONResponse(
        {
            "id": new_completion_id(),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": MODEL_NAME,
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "x_agent": {
                "session_id": session_id,
                "session_source": source,
                "degraded": degraded,
                "recipe_ids": recipe_ids,
                "trace_id": trace_id,
            },
        },
        headers=headers,
    )


# ── 内部实现 ────────────────────────────────────────────────────────────────


def _messages_ok(messages: Any) -> bool:
    return (
        isinstance(messages, list)
        and len(messages) > 0
        and all(isinstance(m, dict) and isinstance(m.get("role"), str) for m in messages)
    )


_END = object()


async def _wait_with_heartbeat(fn: Callable[..., Any], *args: Any, out: list[Any]) -> AsyncIterator[str]:
    """在线程里跑阻塞调用 fn；等太久就吐心跳。结果（future）放进 out[0]。"""
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    while True:
        done, _ = await asyncio.wait({fut}, timeout=HEARTBEAT_SECONDS)
        if done:
            break
        yield HEARTBEAT
    out.append(fut)


async def _event_stream(
    messages: list[Any], session_id: str, trace_id: str, profile_id: Any = None, **options
) -> AsyncIterator[str]:
    base = chunk_base(new_completion_id(), int(time.time()), MODEL_NAME)
    yield sse(role_chunk(base))

    # 1. 启动后端，保留回复元数据
    box: list[Any] = []

    def open_reply() -> pipeline.Reply:
        return pipeline.answer(messages, session_id, profile_id, **options)

    async for beat in _wait_with_heartbeat(
        open_reply, out=box
    ):
        yield beat
    try:
        reply = box[0].result()
    except Exception:
        log.exception("后端启动失败，已降级 trace_id=%s", trace_id)
        reply = pipeline.Reply(pieces=iter((pipeline.fallback_text(),)), degraded=True)
    pieces = iter(reply.pieces)

    # 2. 一段段取，攒成句子发出去
    buf = SentenceBuffer()
    sent_nonblank = False
    while True:
        box.clear()
        async for beat in _wait_with_heartbeat(next, pieces, _END, out=box):
            yield beat
        try:
            piece = box[0].result()
        except Exception:
            log.exception("流式输出中途失败 trace_id=%s", trace_id)
            reply.degraded = True
            rest = buf.flush()
            if rest:
                yield sse(content_chunk(base, rest))
            note = MIDSTREAM_NOTE if sent_nonblank or rest.strip() else pipeline.fallback_text()
            if not sent_nonblank and not rest.strip():
                reply.recipe_ids = ()
            yield sse(content_chunk(base, note))
            break
        if piece is _END:
            rest = buf.flush()
            if rest:
                yield sse(content_chunk(base, rest))
            if not sent_nonblank and not rest.strip():
                # 空串和纯空白都需要兜底；已发送的空白不算有效回答。
                reply.degraded = True
                reply.recipe_ids = ()
                yield sse(content_chunk(base, pipeline.fallback_text()))
            break
        for sentence in buf.feed(str(piece)):
            sent_nonblank = sent_nonblank or bool(sentence.strip())
            yield sse(content_chunk(base, sentence))

    yield sse({**stop_chunk(base), "x_agent": {"degraded": reply.degraded, "recipe_ids": reply.recipe_ids}})
    yield DONE


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description="meal-agent API")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
