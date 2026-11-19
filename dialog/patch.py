"""最小修改：用户改了需求或否定了菜之后，只动受影响的槽位，其余菜逐字不变。

语义见 contracts/constraint_stack.md §3.8、§3.9、§5 和架构文档 §6：

    constraint_append  dialog/constraint 合并约束之后调用 reflow：只换和本轮新要求冲突的菜，
    conflict_resolve   人数、菜数变了就改份量、增删槽位（架构文档 §6 第 1 行）
    partial_replace    定位一个槽位 → 记一条 exclusion → 只重算这一个槽位
    plan_reject        整桌每道菜记一条 exclusion（scope=whole_plan）→ 逐槽重算
    rollback           把目标版本复制成新版本 → 撤销回退点之后产生的 exclusions；
                       硬约束不跟着回退（R2），不再满足的槽位要换掉

约束怎么合并归 dialog/constraint；本模块只比较合并前后两份栈，不自己解析用户的话。

reflow 判断「受影响」的规则：

    硬约束    每道菜都过一遍 SlotCheck，不满足的必换；没得换就去掉，不能留在桌上。
    时间      超过单菜上限的换；总时长超了，从最耗时的开始换。
    软偏好    只看本轮变了的维度，只换明显反着来的菜：本轮说别太甜，标签带「甜」的才换，
              口味中性的不动。不按新打分整桌重排，那样等于推翻方案。
    正向诉求  本轮新提的功效、口感、菜系、主菜食材、必用食材、现有食材，桌上一道都不满足时，
              只换最不贴合的一道。用户没定过 role_plan 时这一道不限角色（想吃面可以换上主食）。
              第一版方案也走同一套检查（satisfy_wants）。
    结构      人数变了改份量；菜数变多补槽位，变少去掉多出来的并说明。用户没说过菜数时，
              菜数跟着人数、餐次的默认值走（dialog/dishes），2 人改 6 人会补菜。

几条约定：

    1. 纯函数。返回的栈是深拷贝，和传入的栈不共享任何对象；meta.turn 由调用方加好。
    2. 没被改到的槽位原样复制（slot_id、content_hash 都不变），保证输出里这些菜名逐字不变。
       被替换的槽位保留原 slot_id 和 role，只换菜。
    3. 外部依赖都从参数传入（Sources）。候选必须已过硬约束过滤并打好分，和 solver/scoring 的
       约定一样；本模块只再剔掉被否定过的菜和桌上已有的菜，并按上面的规则挑。
    4. 找不到能换的菜不报错：保留原菜，并在 notes 里说明（架构文档 §3.2 dialog/patch 行）。
       唯一例外是硬约束：不满足的菜不能留，没得换就去掉。
    5. 版本只追加不截断，回溯也是追加一个新版本，满足契约 §6 第 6 条；只保留最近 5 版。
       换过菜的版本 global_metrics 置为默认值：整桌指标要等 compose 能算时再补，不沿用旧值。
"""

import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache

from dialog import dishes
from dialog.constraint.lexicon import load_data
from dialog.router import ANY_ONE, Intent, Route, ordinal
from solver.compose import compose_plan
from solver.schema import (
    ConstraintStack,
    Exclusion,
    ExclusionScope,
    GlobalMetrics,
    PlanSlot,
    PlanVersion,
    RecipeCard,
    ScoredRecipe,
    SoftPreferences,
    StructureConstraints,
    TimeBudget,
)
from verify.requirements import has_ingredient

MAX_PLAN_VERSIONS = 5
# 软偏好权重到这个强度才算「明确不要 / 明确要」；「稍微清淡点」这类弱偏好不触发换菜。
STRONG_PREFERENCE = 0.5
# 营养倾向分（-2..+2）到这个值才算偏高。
HIGH_TENDENCY = 1

# 给定槽位和当前约束栈，返回这个槽位可用的候选：已过硬约束过滤、已打分、按分数从高到低。
CandidateSource = Callable[[PlanSlot, ConstraintStack], Sequence[ScoredRecipe]]
# 这个槽位的菜在当前约束栈下是否仍满足硬约束。verify/ 就绪后由它提供。
SlotCheck = Callable[[PlanSlot, ConstraintStack], bool]
# 按 recipe_id 查菜谱卡片。查不到返回 None，这道菜的口味、时长当作未知，不据此换菜。
RecipeLookup = Callable[[str], RecipeCard | None]


@dataclass(frozen=True)
class Sources:
    candidates: CandidateSource
    slot_check: SlotCheck
    recipes: RecipeLookup


@dataclass(frozen=True)
class PatchResult:
    stack: ConstraintStack
    # 当前生效的方案，恒等于 stack.plan_versions[-1]。
    plan: PlanVersion
    # 和修改前的方案相比，换了菜、新增或被去掉的槽位。为空表示没换菜（份量可能变了）。
    changed_slots: tuple[str, ...] = ()
    # 生成层必须说给用户听的话：没换成、没定位到、被去掉的菜、没满足的诉求。
    notes: tuple[str, ...] = ()


def apply(
    route: Route,
    before: ConstraintStack,
    after: ConstraintStack,
    utterance: str,
    sources: Sources,
) -> PatchResult:
    """按 router 给出的意图分派。

    before 是本轮合并约束之前的栈，after 是 dialog/constraint 合并之后的栈。
    只有约束追加和需求矛盾要比较两者；其余三类只用 after。
    模糊追问不会走到这里：router 只在还没有方案时给出它。
    """
    if route.intent in (Intent.CONSTRAINT_APPEND, Intent.CONFLICT_RESOLVE):
        return reflow(before, after, sources)
    if route.intent is Intent.PARTIAL_REPLACE:
        return replace_slot(
            after, route.target, utterance, sources.candidates, route.replacement,
            ingredients=route.ingredients, recipes=sources.recipes,
        )
    if route.intent is Intent.PLAN_REJECT:
        return reject_plan(after, utterance, sources.candidates)
    if route.intent is Intent.ROLLBACK:
        return rollback(after, utterance, sources.candidates, sources.slot_check)
    raise ValueError(f"dialog/patch 不处理 {route.intent}")


# ── 约束追加 ─────────────────────────────────────────────────────────────


@dataclass
class _Need:
    """一个要重新挑菜的槽位，以及挑菜时的要求。"""

    # 换上的菜必须通过的检查：time / avoid / want。不在这里的检查只用来排先后。
    must: frozenset[str] = frozenset()
    # 这个槽位要顺带满足的正向诉求，每组满足其中一个词即可。
    want: tuple[tuple[str, ...], ...] = ()
    ingredients: tuple[str, ...] = ()
    # 用户点名要换成的菜，排在最前。
    prefer: str | None = None
    # 因硬约束被换：没得换就去掉。
    hard: bool = False
    # 不限角色挑菜。只用于满足正向诉求且用户没定过 role_plan 时：「想吃面」要换上一道主食，
    # 按原槽位的热菜角色精确匹配就永远换不上。
    any_role: bool = False


def reflow(before: ConstraintStack, after: ConstraintStack, sources: Sources) -> PatchResult:
    new = after.model_copy(deep=True)
    current = _current(new)
    people = new.structure.people
    slots = [s.model_copy(update={"servings": people}) for s in current.slots]
    target = _resize_target(before.structure, new.structure)
    kept = _drop_extra(slots, new.structure, target)
    notes: list[str] = []
    if dropped := [s.dish_name for s in slots if s not in kept]:
        notes.append(f"按{len(kept)}道菜调整，去掉了{'、'.join(f'「{d}」' for d in dropped)}。")
    slots = kept
    cards = {s.slot_id: sources.recipes(s.recipe_id) for s in slots}
    needs: dict[str, _Need] = {}

    for s in slots:
        if not sources.slot_check(s, new):
            needs.setdefault(s.slot_id, _Need()).hard = True
    for slot_id in _over_time(slots, cards, new.time_budget):
        need = needs.setdefault(slot_id, _Need())
        need.must |= {"time"}
    rules = _avoid_rules(new.soft, _changed_dims(before.soft, new.soft))
    for s in slots:
        card = cards[s.slot_id]
        if card is not None and _clashes(card, rules):
            need = needs.setdefault(s.slot_id, _Need())
            need.must |= {"avoid"}

    added = _new_slots(slots, new.structure, target)
    needs.update({s.slot_id: _Need() for s in added})
    slots = [*slots, *added]

    new_wants = _want_groups(before, new)
    _assign_wants(new, slots, cards, needs, new_wants)

    filled = _refill(new, slots, needs, sources.candidates, sources.recipes)
    final: list[PlanSlot] = []
    slow: list[str] = []
    for old, got in zip(slots, filled, strict=True):
        need = needs.get(old.slot_id)
        if need is None:
            final.append(old)
        elif got is not None:
            final.append(got)
        elif need.hard:
            notes.append(f"「{old.dish_name}」不符合您新补充的要求，暂时没有合适的替换，先去掉了。")
        elif not old.recipe_id:
            kind = old.role if old.role != "其他" else "菜"
            notes.append(f"菜数增加了，但暂时没找到合适的{kind}补上，先按现有菜品安排。")
        else:
            final.append(old)
            if need.must - {"want", "time", "ingredients"}:
                notes.append(f"暂时没有更合适的菜替换「{old.dish_name}」，先保留原菜。")
            elif "time" in need.must:
                slow.append(old.dish_name)

    final_cards = [sources.recipes(s.recipe_id) for s in final]
    notes += _want_notes(new_wants, final_cards)
    limit = new.time_budget.max_minutes
    total = sum(card.duration_min or 0 for card in final_cards if card is not None)
    if limit is not None and total > limit and all(card is not None and card.duration_min is not None for card in final_cards):
        # 总时长超了时，逐道说「没得换」是误导：缺的是一组更快的搭配，不是某一道菜的替代。
        notes.append(
            f"按现有菜谱，总时长约 {total} 分钟，可能超过 {limit} 分钟，暂时凑不出更快的搭配。"
        )
    else:
        notes += [f"暂时没有更合适的菜替换「{d}」，先保留原菜。" for d in slow]

    dishes_changed = [s.content_hash for s in final] != [s.content_hash for s in current.slots]
    metrics = GlobalMetrics() if dishes_changed else current.global_metrics
    # 补了几个空槽位都没菜时，同一句说明只说一次。
    return _commit(new, current, final, metrics, list(dict.fromkeys(notes)))


def _resize_target(before: StructureConstraints, after: StructureConstraints) -> int | None:
    """本轮要把桌上调到几道菜；None 表示菜数不动。

    用户说过菜数就按说的。没说过时菜数是默认值，人数、餐次变了默认值跟着变（2 人改 6 人要补菜）；
    默认值没变就不动，免得把之前因候选不足少出的那几道又补回来、或把用户留下的菜去掉。
    """
    explicit = dishes.explicit_count(after)
    if explicit is not None:
        return explicit
    old, new = dishes.default_count(before), dishes.default_count(after)
    return new if new != old else None


def _drop_extra(
    slots: list[PlanSlot], structure: StructureConstraints, target: int | None
) -> list[PlanSlot]:
    """菜数变少：先去掉超出 role_plan 配额的角色，再从最后一道往前去。"""
    if target is None or len(slots) <= target:
        return slots
    kept = list(slots)
    plan = structure.role_plan
    counts = Counter(s.role for s in kept)
    for s in reversed(slots):
        if len(kept) <= target:
            break
        if plan and counts[s.role] > plan.get(s.role, 0):
            kept.remove(s)
            counts[s.role] -= 1
    return kept[:target]


def _new_slots(
    slots: list[PlanSlot], structure: StructureConstraints, target: int | None
) -> list[PlanSlot]:
    """菜数变多：按 role_plan 缺的角色补空槽位，没有 role_plan 时角色记为「其他」。"""
    if target is None or len(slots) >= target:
        return []
    counts = Counter(s.role for s in slots)
    roles = [r for r, n in structure.role_plan.items() for _ in range(max(0, n - counts[r]))]
    roles = [*roles, *["其他"] * target][: target - len(slots)]
    numbers = [int(m.group(1)) for s in slots if (m := re.fullmatch(r"slot-(\d+)", s.slot_id))]
    start = max(numbers, default=len(slots)) + 1
    # 空槽位只用来向 CandidateSource 要候选，挑不到菜就不会进方案。
    return [
        PlanSlot(
            slot_id=f"slot-{start + k}",
            role=role,
            dish_name="",
            recipe_id="",
            source="library",
            content_hash="",
            servings=structure.people,
        )
        for k, role in enumerate(roles)
    ]


def _over_time(
    slots: Sequence[PlanSlot], cards: dict[str, RecipeCard | None], budget: TimeBudget
) -> list[str]:
    minutes = {
        s.slot_id: card.duration_min
        for s in slots
        if (card := cards.get(s.slot_id)) is not None and card.duration_min is not None
    }
    over = [s.slot_id for s in slots if s.slot_id not in minutes] if (
        budget.max_minutes is not None or budget.per_dish_max_minutes is not None
    ) else []
    if budget.per_dish_max_minutes is not None:
        over.extend(sid for sid, m in minutes.items() if m > budget.per_dish_max_minutes)
    if budget.max_minutes is not None:
        rest = {sid: m for sid, m in minutes.items() if sid not in over}
        for sid in sorted(rest, key=rest.__getitem__, reverse=True):
            if sum(rest.values()) <= budget.max_minutes:
                break
            over.append(sid)
            del rest[sid]
    return over


def _least_fitting(
    slots: Sequence[PlanSlot],
    cards: dict[str, RecipeCard | None],
    needs: dict[str, _Need],
    groups: Sequence[tuple[str, ...]],
) -> str:
    """挑一个槽位去满足新诉求：优先本来就要换的（含新补的空槽位），再挑满足诉求最少的，同分取靠后的。"""

    def rank(item: tuple[int, PlanSlot]) -> tuple[bool, int, int]:
        i, s = item
        fit = sum(_satisfies(cards.get(s.slot_id), g) for g in groups)
        return (s.slot_id in needs, -fit, i)

    return max(enumerate(slots), key=rank)[1].slot_id


# ── 口味、诉求和菜谱标签的对照 ───────────────────────────────────────────

# 口味维度 → 明显反着来的标签字样，以及对应的营养倾向维度。标签取自菜谱 CSV 的 label 列。
_TASTE_CLASH: dict[str, tuple[tuple[str, ...], str | None]] = {
    "spicy": (("辣", "椒麻"), None),
    "sweet": (("甜", "蜜汁"), "糖"),
    "sodium": (("咸", "椒盐"), "钠"),
    "sour": (("酸",), None),
    "oil": (("油腻", "口味较重", "浓郁"), "脂"),
}
# light 是正向维度：想要清淡时，重口的菜算反着来。
_LIGHT_CLASH: tuple[tuple[str, ...], str | None] = (
    ("油腻", "口味较重", "浓郁", "麻辣", "香辣"),
    "脂",
)


def _changed_dims(before: SoftPreferences, after: SoftPreferences) -> set[str]:
    dims = {d for d, w in after.taste.items() if before.taste.get(d) != w}
    dims |= {
        f"cuisine:{c}" for c, w in after.cuisine_pref.items() if before.cuisine_pref.get(c) != w
    }
    return dims


def _avoid_rules(
    soft: SoftPreferences, dims: set[str] | None = None
) -> list[tuple[tuple[str, ...], str | None]]:
    """当前明确不要的口味；dims 不为空时只看这些维度。"""
    rules = []
    for dim, weight in soft.taste.items():
        if dims is not None and dim not in dims:
            continue
        if dim == "light" and weight >= STRONG_PREFERENCE:
            rules.append(_LIGHT_CLASH)
        elif dim in _TASTE_CLASH and weight <= -STRONG_PREFERENCE:
            rules.append(_TASTE_CLASH[dim])
    for cuisine, weight in soft.cuisine_pref.items():
        if (dims is None or f"cuisine:{cuisine}" in dims) and weight <= -STRONG_PREFERENCE:
            rules.append(((cuisine,), None))
    return rules


def _clashes(card: RecipeCard, rules: Sequence[tuple[tuple[str, ...], str | None]]) -> bool:
    for terms, tendency in rules:
        if any(t in label for t in terms for label in card.raw_label):
            return True
        if tendency is not None and (card.nutrition_tendency.get(tendency) or 0) >= HIGH_TENDENCY:
            return True
    return False


def _want_groups(before: ConstraintStack | None, after: ConstraintStack) -> list[tuple[str, ...]]:
    """正向诉求，每组满足其中一个词即可。before 为 None 时返回全部，否则只返回本轮新增的。"""

    def new(items: Sequence[str], old: Sequence[str]) -> list[str]:
        return [x for x in items if before is None or x not in old]

    soft, old_soft = after.soft, before.soft if before else None
    # 「均衡营养」说的是整桌搭配，单道菜满足不了，不按单菜检查。
    table_level = load_data().table_efficacy
    groups = [
        (t,)
        for t in new(soft.efficacy, old_soft.efficacy if old_soft else [])
        if t not in table_level
    ]
    groups += [(t,) for t in new(soft.texture, old_soft.texture if old_soft else [])]
    old_cuisine = old_soft.cuisine_pref if old_soft else {}
    groups += [
        (c,)
        for c, w in soft.cuisine_pref.items()
        if w >= STRONG_PREFERENCE and (before is None or old_cuisine.get(c) != w)
    ]
    hints = after.shared.main_protein_hint
    if new(hints, before.shared.main_protein_hint if before else []):
        groups.append(tuple(hints))
    groups += [
        (x,) for x in new(after.inventory.must_use, before.inventory.must_use if before else [])
    ]
    # 「家里就剩番茄、鸡蛋」：至少有一道菜用上现有食材。只要求用上其中一样，
    # 「只能用这些」的严格过滤属于硬约束，归 verify/。
    available = after.inventory.available
    if available and new(available, before.inventory.available if before else []):
        groups.append(tuple(available))
    return groups


def _satisfies(card: RecipeCard | None, group: Sequence[str]) -> bool:
    if card is None:
        return False
    efficacy_labels = load_data().efficacy_labels
    for term in group:
        if _mentions(card.name, term) or any(
            _mentions(i.normalized, term) or _mentions(i.name, term) for i in card.ingredients
        ):
            return True
        # 「减脂餐」也算命中「减脂」标签；单字标签太容易误中，不反向匹配。
        # 功效词在标签里另有说法（暖胃 → 养胃），这些说法命中也算。
        for word in (term, *efficacy_labels.get(term, ())):
            if any(
                word in label or (len(label) >= 2 and label in word) for label in card.raw_label
            ):
                return True
    return False


def _mentions(text: str, term: str) -> bool:
    """text 里说的确实是 term 这样食材，不是碰巧含这个字。

    先去掉不代表主料的词（蒸鱼豉油、鱼香），再去掉过敏原词典里含 term 的别的食材
    （鲍鱼、鱿鱼、墨鱼都含「鱼」字，但不是鱼）。
    """
    for word in (*load_data().seasonings, *_longer_foods(term)):
        text = text.replace(word, "")
    return term in text


@cache
def _longer_foods(term: str) -> tuple[str, ...]:
    data = load_data()
    foods = {
        *data.allergen_alias.values(),
        *(x for v in data.allergen_expansion.values() for x in v),
    }
    return tuple(sorted((f for f in foods if term in f and f != term), key=len, reverse=True))


def _assign_wants(
    stack: ConstraintStack,
    slots: Sequence[PlanSlot],
    cards: dict[str, RecipeCard | None],
    needs: dict[str, _Need],
    wants: Sequence[tuple[str, ...]],
) -> None:
    """桌上没有一道菜满足的诉求，挑最不贴合的一道去满足。原地写 needs。"""
    all_wants = _want_groups(None, stack)
    for group in wants:
        ingredient = group[0] if len(group) == 1 and group[0] in stack.inventory.must_use else None
        present = (cards.get(s.slot_id) for s in slots if s.slot_id not in needs)
        if any(has_ingredient(card, ingredient) if ingredient else _satisfies(card, group) for card in present):
            continue
        choices = slots
        if ingredient:
            choices = [slot for slot in slots if slot.slot_id not in needs
                       or not needs[slot.slot_id].ingredients] or slots
        slot_id = _least_fitting(choices, cards, needs, all_wants)
        need = needs.setdefault(slot_id, _Need(must=frozenset({"want"})))
        if ingredient:
            need.ingredients = (*need.ingredients, ingredient)
            need.must |= {"ingredients"}
        else:
            need.want = (*need.want, group)
        if stack.time_budget.max_minutes is not None or stack.time_budget.per_dish_max_minutes is not None:
            need.must |= {"time"}
        need.any_role = need.any_role or not stack.structure.role_plan


def _want_notes(wants: Sequence[tuple[str, ...]], cards: Sequence[RecipeCard | None]) -> list[str]:
    return [
        f"菜谱库里暂时没找到符合「{'/'.join(group)}」的菜，先按现有方案安排。"
        for group in wants
        if not any(_satisfies(card, group) for card in cards)
    ]


def satisfy_wants(
    stack: ConstraintStack, slots: list[PlanSlot], sources: Sources
) -> tuple[list[PlanSlot], list[str]]:
    """第一版方案的正向诉求检查（功效、口感、菜系、主菜食材、必用食材、现有食材）。

    solver/scoring 不给这些诉求打分，第一版方案能不能照顾到全看检索顺序；
    第二轮起 reflow 会检查。两边不一致时，同一句话一次说完和分两次说，结果就不一样。
    这里按 reflow 的同一套规则补上：桌上一道都不满足的诉求，换掉最不贴合的一道。
    """
    cards = {s.slot_id: sources.recipes(s.recipe_id) for s in slots}
    needs: dict[str, _Need] = {}
    wants = _want_groups(None, stack)
    _assign_wants(stack, slots, cards, needs, wants)
    if not needs:
        return slots, []
    filled = _refill(stack, slots, needs, sources.candidates, sources.recipes)
    final = [got if got is not None else old for old, got in zip(slots, filled, strict=True)]
    return final, _want_notes(wants, [sources.recipes(s.recipe_id) for s in final])


# ── 局部替换 / 整桌否定 / 回溯 ───────────────────────────────────────────


def replace_slot(
    stack: ConstraintStack,
    target: str | None,
    utterance: str,
    candidates: CandidateSource,
    replacement: str | None = None,
    *,
    ingredients: tuple[str, ...] = (),
    recipes: RecipeLookup | None = None,
) -> PatchResult:
    """局部替换。target 是要换掉的对象（菜名或「那个汤」），replacement 是用户点名要换成的菜。"""
    new = stack.model_copy(deep=True)
    current = _current(new)
    recent = _recent(new)
    slot = _locate(current.slots, target, recent)
    guessed = False
    if slot is None and target == ANY_ONE and current.slots:
        # 「换一道」只要求换、不指哪道，换最后一道并说明，比原样不动更接近用户要的。
        # 「这道」是指代，指不到就不猜：猜错会把用户没否定的菜拉黑。
        slot, guessed = current.slots[-1], True
    if slot is None:
        # 不反问、不阻塞（契约 §5.1）：方案照旧给出，留一句修正入口。
        return _unchanged(new, "没确定要换哪一道，方案先不动；说一下菜名就能换。")

    new.exclusions = [
        *new.exclusions,
        _exclusion(slot.dish_name, "dish", slot.slot_id, utterance, new.meta.turn),
    ]
    required = list(ingredients)
    if recipes is not None:
        others = [recipes(s.recipe_id) for s in current.slots if s.slot_id != slot.slot_id]
        required.extend(
            term for term in new.inventory.must_use
            if not any(has_ingredient(card, term) for card in others)
            and has_ingredient(recipes(slot.recipe_id), term)
        )
    required_checks = {"ingredients"} if required else set()
    if new.time_budget.max_minutes is not None or new.time_budget.per_dish_max_minutes is not None:
        required_checks.add("time")
    needs = {slot.slot_id: _Need(
        prefer=replacement,
        ingredients=tuple(dict.fromkeys(required)),
        must=frozenset(required_checks),
    )}
    filled = _refill(new, current.slots, needs, candidates, recipes)
    slots, notes = _keep_unfilled(current.slots, filled)
    picked = next(s for s in slots if s.slot_id == slot.slot_id)
    if required and picked is slot:
        return _unchanged(stack, f"暂时找不到能用上「{'、'.join(dict.fromkeys(required))}」的替换菜，先保留原方案。")
    if replacement and picked is not slot and not _same_dish(replacement, picked.dish_name):
        notes.append(f"菜谱库里没找到「{replacement}」，先换成了「{picked.dish_name}」。")
    if guessed and picked is not slot:
        notes.append(f"换掉的是「{slot.dish_name}」；想换别的，说一下菜名就行。")
    return _commit(new, current, slots, GlobalMetrics(), notes)


def reject_plan(
    stack: ConstraintStack,
    utterance: str,
    candidates: CandidateSource,
) -> PatchResult:
    """整桌否定：每道菜进黑名单，所有槽位重算；槽位数和 slot_id 不变。"""
    new = stack.model_copy(deep=True)
    current = _current(new)
    new.exclusions = [
        *new.exclusions,
        *(
            _exclusion(s.dish_name, "whole_plan", None, utterance, new.meta.turn)
            for s in current.slots
        ),
    ]
    filled = _refill(new, current.slots, {s.slot_id: _Need() for s in current.slots}, candidates)
    slots, notes = _keep_unfilled(current.slots, filled)
    return _commit(new, current, slots, GlobalMetrics(), notes)


# 「第一个」「最开始」回到最早保留的版本；其余说法（之前 / 刚才 / 上一版 / 换回去）回到上一版。
_TO_FIRST = re.compile(r"第一个|第一版|最开始|一开始|最早|最初")


def rollback(
    stack: ConstraintStack,
    utterance: str,
    candidates: CandidateSource,
    slot_check: SlotCheck,
) -> PatchResult:
    new = stack.model_copy(deep=True)
    current = _current(new)
    if len(new.plan_versions) < 2:
        return _unchanged(new, "目前只有这一版方案，先保持不变。")
    versions = new.plan_versions
    target = versions[0] if _TO_FIRST.search(utterance or "") else versions[-2]

    # 契约 §3.8：回到上一版时，那之后才拉黑的菜必须放出来。
    new.exclusions = [e for e in new.exclusions if e.turn <= target.turn]

    # 硬约束不回退（R2）：回退期间新加的过敏、忌口仍然有效，旧方案里不满足的菜要换掉。
    needs = {s.slot_id: _Need(hard=True) for s in target.slots if not slot_check(s, new)}
    filled = _refill(new, target.slots, needs, candidates)
    slots: list[PlanSlot] = []
    notes: list[str] = []
    for old, got in zip(target.slots, filled, strict=True):
        if old.slot_id not in needs:
            slots.append(old)
        elif got is not None:
            slots.append(got)
            notes.append(f"「{old.dish_name}」不符合您后来补充的要求，已换成「{got.dish_name}」。")
        else:
            notes.append(
                f"「{old.dish_name}」不符合您后来补充的要求，暂时没有合适的替换，先去掉了。"
            )
    metrics = GlobalMetrics() if needs else target.global_metrics
    return _commit(new, current, slots, metrics, notes)


# ── 定位槽位 ─────────────────────────────────────────────────────────────

_PRONOUN = re.compile(r"^(这|那)一?(道|份|盘|碗|个)?")
# 类别词 → 槽位 role。role 取值见 solver/schema.py 的 RecipeRole；方案里也可能出现「热菜」等。
_KIND_ROLE = {
    "汤": "汤羹",
    "羹": "汤羹",
    "凉菜": "凉菜",
    "冷菜": "凉菜",
    "主食": "主食",
    "米饭": "主食",
    "饭": "主食",
    "粥": "主食",
    "面": "主食",
    "甜品": "甜点",
    "甜点": "甜点",
}
# role 没标对时按菜名兜底：架构文档 §4.2 的菜品角色本来就是从名称里推的。
_ROLE_NAME_SUFFIX = {"汤羹": ("汤", "羹"), "主食": ("饭", "粥", "面")}
# 这些词说不出是哪一类菜，方案只有一道菜时才能定位。
_GENERIC = {"", "菜", "主菜", "素菜", "荤菜", "小菜", "饮品", "饮料"}


def _locate(
    slots: Sequence[PlanSlot], target: str | None, recent: PlanSlot | None = None
) -> PlanSlot | None:
    """定位不到唯一槽位时返回 None，不猜。

    recent 是上一次唯一被换上的菜。「这道」「换一道」没点名时指它：
    刚换上一道菜，用户接着说「不要这道」，说的就是这道。
    """
    raw = (target or "").strip()
    if (n := ordinal(raw)) is not None:
        return slots[n - 1] if 1 <= n <= len(slots) else None
    core = _PRONOUN.sub("", raw)
    pointing = raw == ANY_ONE or (_PRONOUN.match(raw) is not None and core in _GENERIC)
    if recent is not None and pointing and any(s.slot_id == recent.slot_id for s in slots):
        return recent
    if core in _KIND_ROLE:
        role = _KIND_ROLE[core]
        suffixes = _ROLE_NAME_SUFFIX.get(role, ())
        hits = [s for s in slots if s.role == role or s.dish_name.endswith(suffixes)]
    elif core in _GENERIC:
        hits = list(slots)
    else:
        hits = [s for s in slots if core in s.dish_name or s.dish_name in core]
    return hits[0] if len(hits) == 1 else None


# ── 重新挑菜 ─────────────────────────────────────────────────────────────


def _refill(
    stack: ConstraintStack,
    slots: Sequence[PlanSlot],
    needs: dict[str, _Need],
    candidates: CandidateSource,
    recipes: RecipeLookup | None = None,
) -> list[PlanSlot | None]:
    """needs 里的槽位逐个重新挑菜，与 slots 一一对应；挑不到的位置为 None，其余槽位原样。

    recipes 为 None 时不知道其他菜的时长，只检查单菜上限，不检查总时长。
    """
    banned = _banned(stack)
    avoid = _avoid_rules(stack.soft)
    result: list[PlanSlot | None] = list(slots)
    for i, slot in enumerate(slots):
        need = needs.get(slot.slot_id)
        if need is None:
            continue
        # 桌上其他槽位的菜（含本轮刚换上的）不能重复出现。
        taken = {s.recipe_id for j, s in enumerate(result) if s is not None and j != i}
        budget = _time_left(stack, slots, result, needs, i, recipes)
        # 先按原角色挑；允许不限角色时，同角色挑不到再按「其他」空槽位去要候选
        # （见 dialog/turn.sources），填上后记菜自己的角色。汤能换成汤就不换成热菜。
        views = [slot]
        if need.any_role:
            views.append(slot.model_copy(update={"role": "其他", "recipe_id": ""}))
        result[i] = None
        for view in views:
            pool = [
                c
                for c in candidates(view, stack)
                if c.recipe.name not in banned
                and c.recipe.dish_id not in taken
                and c.recipe.dish_id != slot.recipe_id
            ]
            chosen = _pick(pool, need, stack.time_budget, budget, avoid)
            if chosen is not None:
                result[i] = _fill(view, chosen, stack)
                break
    return result


def _time_left(
    stack: ConstraintStack,
    slots: Sequence[PlanSlot],
    result: Sequence[PlanSlot | None],
    needs: dict[str, _Need],
    i: int,
    recipes: RecipeLookup | None,
) -> int | None:
    """第 i 个槽位还能用多少分钟。还没轮到重挑的槽位不算进去，免得旧菜占着预算。"""
    limit = stack.time_budget.max_minutes
    if limit is None or recipes is None:
        return None
    used = 0
    for j, s in enumerate(result):
        if j == i or s is None or (slots[j].slot_id in needs and j > i):
            continue
        card = recipes(s.recipe_id)
        if card is not None and card.duration_min is not None:
            used += card.duration_min
    return limit - used


def _pick(
    pool: Sequence[ScoredRecipe],
    need: _Need,
    budget: TimeBudget,
    minutes_left: int | None,
    avoid: Sequence[tuple[tuple[str, ...], str | None]],
) -> ScoredRecipe | None:
    """先按 need.must 筛，再按「是不是点名的菜、满足几项检查」排，同分保持候选原顺序。"""
    limits = [x for x in (budget.per_dish_max_minutes, minutes_left) if x is not None]
    best: tuple[tuple[bool, int], ScoredRecipe] | None = None
    for c in pool:
        card = c.recipe
        checks = {
            "time": not limits
            or (card.duration_min is not None and card.duration_min <= min(limits)),
            "avoid": not _clashes(card, avoid),
            "want": all(_satisfies(card, g) for g in need.want),
            "ingredients": all(has_ingredient(card, term) for term in need.ingredients),
        }
        if not all(checks[k] for k in need.must):
            continue
        key = (_same_dish(need.prefer, card.name), sum(checks.values()))
        if best is None or key > best[0]:
            best = (key, c)
    return best[1] if best is not None else None


def _fill(slot: PlanSlot, chosen: ScoredRecipe, stack: ConstraintStack) -> PlanSlot | None:
    # 按架构文档 §3.2 的分工，落成槽位交给 solver/compose：给它一个只要 1 道菜的视图。
    one = stack.model_copy(
        update={"structure": stack.structure.model_copy(update={"dish_count": 1, "role_plan": {}})}
    )
    picked = compose_plan([chosen], one).slots
    if not picked:
        return None
    # 「其他」空槽位只表示不限角色；填上菜后记这道菜自己的角色，之后换菜才能按角色精确匹配。
    role = chosen.recipe.role if slot.role == "其他" else slot.role
    return picked[0].model_copy(update={"slot_id": slot.slot_id, "role": role})


def _keep_unfilled(
    slots: Sequence[PlanSlot], filled: Sequence[PlanSlot | None]
) -> tuple[list[PlanSlot], list[str]]:
    """换不成的槽位保留原菜并说明（架构文档 §3.2：替换无解 → 保留原槽位并说明）。"""
    kept: list[PlanSlot] = []
    notes: list[str] = []
    for old, got in zip(slots, filled, strict=True):
        if got is None:
            kept.append(old)
            notes.append(f"暂时没有合适的菜替换「{old.dish_name}」，先保留原菜。")
        else:
            kept.append(got)
    return kept, notes


def _same_dish(wanted: str | None, name: str) -> bool:
    return bool(wanted) and bool(name) and (wanted in name or name in wanted)


# ── 写回版本栈 ───────────────────────────────────────────────────────────


def _commit(
    stack: ConstraintStack,
    before: PlanVersion,
    slots: list[PlanSlot],
    metrics: GlobalMetrics,
    notes: list[str],
) -> PatchResult:
    """stack 必须是本轮的深拷贝，before 取自其中。方案没变时不新增版本，只带回 exclusions 等改动。"""
    if slots == before.slots:
        return PatchResult(stack, stack.plan_versions[-1], notes=tuple(notes))
    plan = PlanVersion(
        version=max(v.version for v in stack.plan_versions) + 1,
        turn=stack.meta.turn,
        # 复制一份：没改到的槽位也不和历史版本共用对象，改新方案不会带着旧版本一起变。
        slots=[s.model_copy(deep=True) for s in slots],
        global_metrics=metrics,
    )
    stack.plan_versions[-1].superseded_by = plan.version
    stack.plan_versions = [*stack.plan_versions, plan][-MAX_PLAN_VERSIONS:]
    return PatchResult(stack, plan, changed_slots=_diff(before.slots, slots), notes=tuple(notes))


def _recent(stack: ConstraintStack) -> PlanSlot | None:
    """最新一版相对上一版只换了一个槽位时，返回换上的那道菜。"""
    if len(stack.plan_versions) < 2:
        return None
    prev, cur = stack.plan_versions[-2], stack.plan_versions[-1]
    changed = _diff(prev.slots, cur.slots)
    if len(changed) != 1:
        return None
    return next((s for s in cur.slots if s.slot_id == changed[0]), None)


def _unchanged(stack: ConstraintStack, note: str) -> PatchResult:
    return PatchResult(stack, stack.plan_versions[-1], notes=(note,))


def _diff(before: Sequence[PlanSlot], after: Sequence[PlanSlot]) -> tuple[str, ...]:
    old = {s.slot_id: s.content_hash for s in before}
    new = {s.slot_id: s.content_hash for s in after}
    ids = [s.slot_id for s in before] + [i for i in new if i not in old]
    return tuple(i for i in ids if old.get(i) != new.get(i))


# ── 黑名单 ───────────────────────────────────────────────────────────────


def _banned(stack: ConstraintStack) -> set[str]:
    """当前仍生效的被否定菜名。expires_at_turn 为空表示一直有效，到了那一轮就失效。"""
    turn = stack.meta.turn
    return {
        e.target
        for e in stack.exclusions
        if e.target_type == "dish_name" and (e.expires_at_turn is None or turn < e.expires_at_turn)
    }


# 先认更具体的说法：「吃腻了」是重复，「太腻了」是油重。认不出来记 dislike。
_REASON_CODES = (
    (re.compile(r"吃腻|吃过|天天|老是|又是|重复"), "repetitive"),
    (re.compile(r"腻|油"), "too_heavy"),
    (re.compile(r"辣"), "too_spicy"),
    (re.compile(r"咸"), "too_salty"),
    (re.compile(r"甜"), "too_sweet"),
    (re.compile(r"麻烦|费事|复杂|太久|太慢"), "too_complex"),
)


def _exclusion(
    dish_name: str, scope: ExclusionScope, slot_id: str | None, utterance: str, turn: int
) -> Exclusion:
    reason = next((code for pattern, code in _REASON_CODES if pattern.search(utterance)), "dislike")
    return Exclusion(
        target=dish_name,
        target_type="dish_name",
        scope=scope,
        slot_id=slot_id,
        reason_raw=utterance,
        reason_code=reason,
        turn=turn,
    )


def _current(stack: ConstraintStack) -> PlanVersion:
    if not stack.plan_versions:
        raise ValueError("还没有方案，不能做局部修改；没方案时由 solver/compose 直接出方案")
    return stack.plan_versions[-1]
