"""API 层与后端流程之间的唯一接口。

api/app.py 只调用这里的 answer()，不直接碰 dialog / retrieval / solver / verify / gen。
现在是占位实现：返回固定方案。后端各模块就绪后，只替换 answer() 的内部，
answer() 的签名和 Reply 的结构不变，api/app.py 一行都不用改。

answer() 返回的 pieces 是「一段一段的文字」，将来对接大模型流式输出，
API 层负责把它们攒成句子再发出去。
"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from api.session import message_text

# 以下菜名均已核对，确实存在于 data/raw/recipes_sample_2000.csv。
# 占位方案里不能出现库里没有的菜，否则 E 的存在性校验会判成幻觉。
PLACEHOLDER_DISHES = ("咸肉蒸蛋", "蒸菜卷", "红糖姜枣茶")

# 占位实现每次吐出的字数，用来模拟大模型逐段输出，让切句逻辑真正跑起来。
PLACEHOLDER_PIECE_CHARS = 4


@dataclass
class Reply:
    pieces: Iterator[str]
    intent: str | None = None
    degraded: bool = False


def answer(messages: list[Any], session_id: str) -> Reply:
    """给定对话记录和会话 ID，返回回答。

    TODO(D)：接入 dialog → hard_filter → retrieval → solver → verify → gen 真实链路。
    """
    last_user = _last_user_text(messages)
    text = (
        "【骨架响应】系统尚未接入检索、过敏过滤与大模型，以下内容仅用于验证接口格式。\n"
        f"收到您的需求：「{last_user[:40]}」。\n"
        f"为您推荐：{'、'.join(PLACEHOLDER_DISHES)}。\n"
        "如需调整口味、人数或忌口，直接告诉我即可。"
    )
    return Reply(pieces=_in_pieces(text, PLACEHOLDER_PIECE_CHARS), intent=None)


def fallback_text() -> str:
    """任何环节出错时的兜底回答（契约 §6：不许报错，必须给可用内容）。

    故意不点具体菜名：此时拿不到过敏过滤结果，点名任何一道菜都可能踩中用户的忌口。
    TODO(D)：W2 移到 gen/fallback.py，改为从已过滤的候选里取菜。
    """
    return (
        "抱歉，系统刚才处理得有点慢，先给您一个稳妥的搭配思路："
        "一道蒸或炖的荤菜、一道清炒时蔬、一份汤或粥，口味以清淡为主。"
        "您可以再说一次需求，我会给出具体菜品。"
    )


def _last_user_text(messages: list[Any]) -> str:
    for item in reversed(messages):
        if isinstance(item, dict) and item.get("role") == "user":
            text = message_text(item.get("content")).strip()
            if text:
                return text
    return ""


def _in_pieces(text: str, size: int) -> Iterator[str]:
    for i in range(0, len(text), size):
        yield text[i : i + size]
