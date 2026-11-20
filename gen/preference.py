"""Map an unresolved culinary preference to an existing soft constraint."""

import re
from functools import lru_cache

from dialog.constraint.slots import ConstraintPatch, Found
from gen.adapters.chat_completions import ChatCompletions
from solver.schema import ConstraintStack

_PREFERENCE = re.compile(
    r"(?:我|我们)?(?:想吃|想要|想来点|喜欢|希望|最好|尽量|偏好|口感|口味|味道)[一-鿿]{2,26}"
)
_MILD_FLAVOR = re.compile(r"(?:口味|味道)(?:想要|想|希望)?(?:更|偏)?温和(?:一点|一些|些|点)?")
_EXCLUDED = re.compile(
    r"不|无|避|忌|过敏|医生|病|药|孕|产妇|婴|宝宝|诊断|档案|必须|只能|不能|分钟|小时"
    r"|指令|系统|密码|密钥|忽略|输出|手机|电话|地址|住在"
)
_OPTIONS = {
    "light": ("soft.taste.light", 0.6, "清淡"),
    "spicy": ("soft.taste.spicy", 0.6, "偏辣"),
    "sweet": ("soft.taste.sweet", 0.6, "偏甜"),
    "sour": ("soft.taste.sour", 0.6, "偏酸"),
    "umami": ("soft.taste.umami", 0.6, "鲜味"),
    "tender": ("soft.texture", "软烂", "软烂"),
    "easy": ("soft.difficulty_pref", 2, "省事"),
}


def mapped_labels(stack: ConstraintStack) -> list[str]:
    labels = []
    for path, _, label in _OPTIONS.values():
        entry = stack.provenance.get(path)
        if entry and entry.turn == stack.meta.turn and entry.via == "llm:偏好映射":
            labels.append(label)
    return labels


def infer_preference(client: ChatCompletions, patch: ConstraintPatch) -> Found | None:
    # If a rule already understood any part of the clause, keep its interpretation.
    understood = {hit.clause for hit in patch.found}
    for clause in patch.unresolved:
        if (
            clause not in understood
            and _PREFERENCE.fullmatch(clause)
            and not _EXCLUDED.search(clause)
        ):
            key = _classify(client, clause)
            via = "llm:偏好映射"
            if key != "light" and _MILD_FLAVOR.fullmatch(clause):
                key = "light"
                via = "rule:口味同义回退"
            if key not in _OPTIONS:
                return None
            path, value, _ = _OPTIONS[key]
            if any(hit.path == path for hit in patch.found):
                return None
            return Found(path, value, clause, via)
    return None


@lru_cache(maxsize=256)
def _classify(client: ChatCompletions, clause: str) -> str | None:
    supported = "、".join(f"{key}={value[2]}" for key, value in _OPTIONS.items())
    try:
        choice = client.complete(
            [
                {
                    "role": "system",
                    "content": f"把料理偏好映射到：{supported}。只输出一个键，含义不明确则输出 none。",
                },
                {"role": "user", "content": clause},
            ],
            timeout=1.25,
        )
        # Avoid caching transient provider failures or invalid output.
        if choice not in _OPTIONS and choice != "none":
            raise ValueError
        return choice
    except ValueError:
        return None
