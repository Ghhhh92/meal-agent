"""约束栈：建初始栈、从用户的话里抽约束、合并进栈、检测冲突。

语义见 contracts/constraint_stack.md §3、§4、§5、§6.1，字段以 solver/schema.py 为准。
本模块产出 dialog/patch.reflow(before, after, sources) 里的 after。

    initial_stack  按 profile_id 读档案：过敏、忌口、临床条件写进 hard，口味、健康需求写进 soft
    extract        从一句话里抽条件，得到 ConstraintPatch；不碰约束栈
    merge          把 ConstraintPatch 合并进栈，同时检测冲突
    update         extract + merge，会话层每轮调它

外部只从 dialog.constraint 取上面四个函数和 load_data / Data / GroupRule，不直接引子模块。

    __init__   入口：建初始栈、合并的总调度、硬约束和其余字段的分派
    slots      槽位：从一句话里抽条件
    groups     人群：clinical_map 套用、成员、按成员数估人数
    conflicts  冲突：契约 §3.10 判定表的全部实现
    context    合并工作区和三处共用的写栈操作
    lexicon    档案与词表；过敏原归一的临时实现也在这里，E 交付 verify/allergen_match.py 后只改这一处

合并规则：

    硬约束    只增不减（R2）。过敏原先归一、再上位展开、最后去重排序（契约 §4.2）；
              临床条件同一维度只接受同方向加强，放宽或反向时保留原值并记冲突（§6.1）。
    软偏好    同一维度以最新一轮为准（R3）。功效、口感是一条条的诉求，只累加不覆盖。
    其余      人数、餐次、正式度、时长、共用、主菜蛋白等以最新一轮为准。
              「再加一道菜」「加个汤」这类增减在当前菜数上换算，不当成总菜数。
    来源      每个非默认字段都在 provenance 里记来源（R5）。字典字段按键记（soft.taste.spicy），
              列表字段按元素记（hard.forbidden_tags.spicy、hard.allergens.海鲜），标量按字段记。
              硬约束保留最早的来源，其余字段记最新一次。

冲突（契约 §3.10 判定表，R4 一律 must_surface）：hard_hard / hard_soft / soft_soft 见 conflicts，
resource 要看候选菜谱才知道，归 solver/compose，本包不判。

几条约定：

    1. 纯函数。merge 返回深拷贝，不改传入的栈；轮次和时间由调用方传入。
    2. 判断不出来的分句不丢弃也不报错：原话记进 provenance["unresolved.<轮次>"]，栈照常更新
       （契约 §5.1 不阻塞）。
    3. 过敏原、食材归一和临床映射读 data/lexicons/，代码里不写这些词表；功效词取档案里出现过的
       健康需求，外加对话用例里的两种说法。数据由 load_data() 读一次后缓存，测试可传入自己的 Data。
"""

from collections import Counter
from typing import Any

from dialog.constraint.conflicts import drop_unsafe_items, merge_taste, resolve_opposed_tastes
from dialog.constraint.context import (
    MAX_PEOPLE,
    Merge,
    add_allergen,
    add_forbidden,
    add_tag,
    append_soft,
    set_taste,
)
from dialog.constraint.groups import add_group, estimate_people, merge_members
from dialog.constraint.lexicon import (
    DATA_ROOT,
    Data,
    GroupRule,
    expand_allergens,
    load_data,
    profile_values,
)
from dialog.constraint.slots import ConstraintPatch, Found, extract, taste_hits
from dialog.dishes import target_count
from solver.schema import ConstraintStack, ProfileRef, RatioTarget, SessionMeta, SourceMode

__all__ = [
    "DATA_ROOT",
    "ConstraintPatch",
    "Data",
    "Found",
    "GroupRule",
    "expand_allergens",
    "extract",
    "initial_stack",
    "load_data",
    "merge",
    "update",
]


def initial_stack(
    profile_id: Any,
    *,
    session_id: str,
    trace_id: str,
    now: str,
    source_mode: SourceMode = "explicit",
    data: Data | None = None,
) -> ConstraintStack:
    """第 1 轮的栈，只含档案里的条件。编号无效或档案不存在时按无档案处理（契约 §3.2、§7.2）。"""
    data = data or load_data()
    meta = SessionMeta(
        session_id=session_id,
        turn=1,
        trace_id=trace_id,
        source_mode=source_mode,
        created_at=now,
        updated_at=now,
    )
    stack = ConstraintStack(meta=meta)
    # 编号只认 JSON 整数，布尔值、字符串、小数都不认（契约 §3.2）。
    valid = isinstance(profile_id, int) and not isinstance(profile_id, bool)
    profile = data.profiles.get(profile_id) if valid and 1 <= profile_id <= 50 else None
    if profile is None:
        return stack

    stack.profile_ref = ProfileRef(
        profile_id=profile_id,
        bound=True,
        fallback_used=False,
        raw_fields_seen=[k for k in profile if k != "id"],
    )
    ctx = Merge(stack, 1, data)
    name, values = profile_values(profile, "allergens")
    for raw in values:
        add_allergen(ctx, raw, None, f"profile.{name}")
    name, values = profile_values(profile, "forbidden")
    for raw in values:
        add_forbidden(ctx, raw, None, f"profile.{name}")
    name, values = profile_values(profile, "groups")
    for group in values:
        add_group(ctx, group, None, f"{name}:{group}")
    name, values = profile_values(profile, "taste")
    for raw in values:
        for hit in taste_hits(raw, data):
            if hit.path == "hard.forbidden_tags":
                add_tag(ctx, hit.value, None, f"profile.{name}")
            else:
                set_taste(
                    ctx, hit.path.removeprefix("soft.taste."), hit.value, f"profile.{name}:{raw}"
                )
                ctx.note(hit.path, None, f"profile.{name}")
    name, values = profile_values(profile, "efficacy")
    for raw in values:
        append_soft(ctx, "efficacy", data.efficacy.get(raw, raw), None, f"profile.{name}")
    stack.conflicts = ctx.conflicts
    return stack


def merge(
    stack: ConstraintStack,
    patch: ConstraintPatch,
    *,
    turn: int,
    now: str,
    data: Data | None = None,
    routed: bool = False,
) -> ConstraintStack:
    """把本轮抽到的条件合并进栈。返回新栈，不改传入的栈。

    turn 是本轮轮次。第 1 轮的话和档案一起算第 1 轮（契约 §7.1），所以允许等于 stack.meta.turn。
    routed 为真表示这句话已由 router 认成换菜、否定或回溯，抽不到条件是正常的，不记未解析。
    """
    if turn < stack.meta.turn:
        raise ValueError(f"轮次不能倒退：栈在第 {stack.meta.turn} 轮，传入第 {turn} 轮")
    data = data or load_data()
    new = stack.model_copy(deep=True)
    new.meta.turn = turn
    new.meta.updated_at = now
    ctx = Merge(new, turn, data)

    # 先合并硬约束，后面的软诉求才能和本轮新加的硬约束比较。
    for f in patch.found:
        if f.path.startswith("hard."):
            _merge_hard(ctx, f)
    for f in patch.found:
        if not f.path.startswith("hard."):
            _merge_other(ctx, f)
    merge_members(ctx, patch.found)
    estimate_people(ctx, patch)
    drop_unsafe_items(ctx)
    resolve_opposed_tastes(ctx)
    if patch.unresolved and not routed:
        ctx.note(f"unresolved.{turn}", "；".join(patch.unresolved), "unresolved")
    new.conflicts = [*new.conflicts, *ctx.conflicts]
    return new


def update(
    stack: ConstraintStack,
    utterance: str,
    *,
    turn: int,
    now: str,
    data: Data | None = None,
    routed: bool = False,
) -> ConstraintStack:
    """会话层每轮调用：抽取本句条件并合并，得到交给 dialog/patch 的 after。"""
    data = data or load_data()
    return merge(stack, extract(utterance, data), turn=turn, now=now, data=data, routed=routed)


# ── 硬约束 ──


def _merge_hard(ctx: Merge, f: Found) -> None:
    if f.path == "hard.allergens":
        add_allergen(ctx, f.value, f.clause, f.via)
    elif f.path == "hard.forbidden_ingredients":
        add_forbidden(ctx, f.value, f.clause, f.via)
    elif f.path == "hard.forbidden_tags":
        add_tag(ctx, f.value, f.clause, f.via)
    elif f.path == "hard.clinical":
        add_group(ctx, f.value, f.clause, f"第{ctx.turn}轮:{f.clause}")


# ── 软偏好与其余字段 ──


def _merge_other(ctx: Merge, f: Found) -> None:
    if f.path.startswith("soft.taste."):
        merge_taste(ctx, f, f.path.removeprefix("soft.taste."))
        return
    if f.path in ("soft.efficacy", "soft.texture"):
        append_soft(ctx, f.path.removeprefix("soft."), f.value, f.clause, f.via)
        return
    if f.path == "structure.dish_delta":
        _resize(ctx, f)
        return
    section_name, attr = f.path.split(".", 1)
    section = getattr(ctx.stack, section_name)
    value = f.value
    if f.path == "structure.people":
        value, source = value
        value = min(max(value, 1), MAX_PEOPLE)
        section.people_source = source
    elif f.path == "structure.role_plan":
        value = dict(value)
        # 契约 §6 第 4 条：dish_count 以 role_plan 为准。
        section.dish_count = sum(value.values())
        ctx.note("structure.dish_count", f.clause, f.via)
    elif f.path in ("structure.meat_veg_ratio", "structure.cold_hot_ratio"):
        # 用户点名的比例要照做，不留容差。
        value = RatioTarget(target=value, tolerance=0)
    elif f.path == "inventory.must_use":
        value = list(dict.fromkeys([*section.must_use, *value]))
    elif isinstance(value, tuple):
        value = list(value)
    setattr(section, attr, value)
    ctx.note(f.path, f.clause, f.via)


def _resize(ctx: Merge, f: Found) -> None:
    """「再加一道菜」「加个汤」「少一个菜」：在当前菜数上增减，换算成 dish_count / role_plan。

    当前菜数取桌上实际的菜（可能因候选不足比目标少），还没出方案时取目标菜数。
    点了类别（汤、主食……）就要落到 role_plan 上，patch 才知道新槽位要什么角色：
    没有 role_plan 时按桌上现有菜的角色补一份。没点类别时只改总数；已有 role_plan 则加减在热菜上。
    """
    role, delta = f.value
    structure = ctx.stack.structure
    slots = ctx.stack.plan_versions[-1].slots if ctx.stack.plan_versions else []
    plan = dict(structure.role_plan)
    if not plan and role is not None and slots:
        plan = dict(Counter(s.role for s in slots))
    if plan:
        key = role or "热菜"
        plan[key] = max(0, plan.get(key, 0) + delta)
        plan = {k: v for k, v in plan.items() if v > 0}
        if plan:
            structure.role_plan = plan
            structure.dish_count = sum(plan.values())
            ctx.note("structure.role_plan", f.clause, f.via)
            ctx.note("structure.dish_count", f.clause, f.via)
            return
    current = len(slots) if slots else target_count(structure)
    structure.dish_count = max(1, current + delta)
    ctx.note("structure.dish_count", f.clause, f.via)
