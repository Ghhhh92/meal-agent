"""流式输出：把回答按句切块，拼成 OpenAI 兼容的 SSE 分块。

规则见 contracts/api.md §5.1：
    - 首块只给 role，不带 content
    - 按句切块：遇到句末标点就发一块；一句超过 MAX_SENTENCE_CHARS 字强制切出
    - 结束块 delta 为空、finish_reason 为 stop，然后发 [DONE]

只用标准库，不依赖 FastAPI。
"""

import json
import uuid
from typing import Any

SENTENCE_ENDS = frozenset("。！？；!?;\n")
MAX_SENTENCE_CHARS = 40

DONE = "data: [DONE]\n\n"
HEARTBEAT = ": keep-alive\n\n"
MIDSTREAM_NOTE = "（后续内容生成出了点问题，以上方案可以直接参考；需要调整请再告诉我。）"


class SentenceBuffer:
    """攒字成句。

    上游（将来是大模型）一次吐几个字，这里攒到一句完整的话再交出去。
    用法：每收到一段就 feed()，拿到已经凑满的句子；全部收完后 flush() 取剩下的半句。
    """

    def __init__(self, max_chars: int = MAX_SENTENCE_CHARS) -> None:
        self._max = max_chars
        self._buf: list[str] = []
        # 已遇到句末符号，但先不交出去：连着的句末符号（如「。\n」「！？」）要归到同一句，
        # 否则换行会被单独切成一块空内容。等下一个普通字符来了再交。
        self._closed = False

    def feed(self, text: str) -> list[str]:
        done: list[str] = []
        for ch in text:
            if self._closed and ch not in SENTENCE_ENDS:
                done.append(self._take())
            self._buf.append(ch)
            if ch in SENTENCE_ENDS:
                self._closed = True
            elif len(self._buf) >= self._max:
                done.append(self._take())
        return done

    def flush(self) -> str:
        return self._take()

    def flush_complete(self) -> str:
        """片段已以句末标点结束时立即取出，不等下一个片段才发出完整句子。"""
        return self._take() if self._closed else ""

    def _take(self) -> str:
        out = "".join(self._buf)
        self._buf.clear()
        self._closed = False
        return out


def split_sentences(text: str, max_chars: int = MAX_SENTENCE_CHARS) -> list[str]:
    """一次性切完整段文本。切出来的各段拼回去与原文完全一致。"""
    buf = SentenceBuffer(max_chars)
    parts = buf.feed(text)
    rest = buf.flush()
    if rest:
        parts.append(rest)
    return parts


def new_completion_id() -> str:
    return "chatcmpl-" + uuid.uuid4().hex[:24]


def chunk_base(completion_id: str, created: int, model: str) -> dict[str, Any]:
    return {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
    }


def role_chunk(base: dict[str, Any]) -> dict[str, Any]:
    return {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}


def content_chunk(base: dict[str, Any], text: str) -> dict[str, Any]:
    return {**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


def stop_chunk(base: dict[str, Any]) -> dict[str, Any]:
    return {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}


def sse(payload: dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
