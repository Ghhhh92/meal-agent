"""会话识别：判断一条请求属于哪段对话。

规则见 contracts/api.md §3，四条路径按优先级依次尝试，取到第一个非空值就停：

    1. body.session_id
    2. Header X-Session-Id
    3. body.user（OpenAI 标准字段）
    4. 从 messages 无状态重建（兜底，必须实现）

只用标准库，不依赖 FastAPI，方便单测和 CI。
"""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from api.session_header import decode_session_header

SOURCE_BODY = "body.session_id"
SOURCE_HEADER = "header.X-Session-Id"
SOURCE_USER = "body.user"
SOURCE_REBUILT = "rebuilt"

REBUILT_PREFIX = "rebuilt-"


def resolve_session(body: Mapping[str, Any], headers: Mapping[str, str]) -> tuple[str, str]:
    """返回 (session_id, 来源)。来源取值见上方 SOURCE_* 常量。"""
    sid = _clean(body.get("session_id"))
    if sid:
        return sid, SOURCE_BODY

    sid = _clean(_get_header(headers, "X-Session-Id"))
    if sid:
        return decode_session_header(sid), SOURCE_HEADER

    sid = _clean(body.get("user"))
    if sid:
        return sid, SOURCE_USER

    return rebuild_session_id(body.get("messages")), SOURCE_REBUILT


def rebuild_session_id(messages: Any) -> str:
    """从对话内容算出一个稳定的会话 ID。

    只取 system 消息 + 第一条 user 消息做哈希（架构文档 §7.2）。
    这样同一段对话的第 1 轮、第 2 轮、第 3 轮算出的 ID 相同，
    后续轮次能命中前面轮次缓存的约束栈。
    如果对全部 messages 做哈希，每多一轮 ID 就变一次，缓存永远命中不了。
    """
    system_parts: list[str] = []
    first_user = ""
    for item in messages if isinstance(messages, list) else []:
        if not isinstance(item, Mapping):
            continue
        role = item.get("role")
        text = message_text(item.get("content"))
        if role == "system":
            system_parts.append(text)
        elif role == "user" and not first_user:
            first_user = text

    key = json.dumps([system_parts, first_user], ensure_ascii=False)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return REBUILT_PREFIX + digest


def message_text(content: Any) -> str:
    """取出一条消息的纯文本。

    OpenAI 格式里 content 可能是字符串，也可能是分段列表
    [{"type": "text", "text": "..."}]，两种都要能读。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, Mapping) and isinstance(part.get("text"), str)
        )
    return ""


def _clean(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _get_header(headers: Mapping[str, str], name: str) -> Any:
    """按名称取请求头，不区分大小写（HTTP 头本身不区分大小写）。"""
    value = headers.get(name)
    if value is not None:
        return value
    lowered = name.lower()
    for key, val in headers.items():
        if key.lower() == lowered:
            return val
    return None
