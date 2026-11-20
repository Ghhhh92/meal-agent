"""Use the model to select an explanation backed by facts from the current plan."""

import json
import logging
from collections import Counter
from typing import get_args

from gen.adapters.chat_completions import ChatCompletions
from solver.schema import PlanVersion, RecipeRole

log = logging.getLogger(__name__)
ROLES = get_args(RecipeRole)


def explain(client: ChatCompletions, plan: PlanVersion) -> str | None:
    options = {"count": f"这份方案一共安排了{len(plan.slots)}道菜。"}
    roles = Counter(slot.role for slot in plan.slots)
    coverage = "、".join(f"{roles[role]}道{role}" for role in ROLES if roles[role])
    if coverage:
        options["roles"] = f"这份方案包括{coverage}。"
    if len(plan.global_metrics.methods) > 1:
        options["methods"] = f"这份方案涵盖{len(plan.global_metrics.methods)}种烹饪方式。"

    choice = client.complete(
        [
            {
                "role": "system",
                "content": "从给定选项中选择一句最能说明这份菜单搭配的说明。"
                "优先选择具体的搭配信息。只输出对应的键，不加引号或其他文字。",
            },
            {"role": "user", "content": json.dumps(options, ensure_ascii=False)},
        ]
    )
    if choice is None:
        return None
    if choice not in options:
        log.warning("模型返回了未知的搭配说明选项，继续使用规则回复")
        return None
    return options[choice]
