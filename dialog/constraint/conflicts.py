"""冲突：契约 §3.10 判定表的全部实现，R4 一律 must_surface。

hard_hard  临床条件被放宽或反向：保留原约束，说明并请用户裁决
hard_soft  有人不吃辣时另一人想吃辣；主菜、现有食材里有过敏或忌口的东西：保留硬约束，去掉软诉求
soft_soft  口味前后相反：按最新一轮；同一轮里两人相反时偏向不要的一方；要辣又要清淡同理
resource   时间、人数导致做不出来，要看候选菜谱才知道，归 solver/compose，本模块不判
"""

from dialog.constraint.context import Merge, set_taste
from dialog.constraint.lexicon import expand_allergens, ingredient_names
from dialog.constraint.slots import TAG_LABEL, TASTE_NAME, TASTE_TAG, Found
from solver.schema import ClinicalLevel

# 口味权重到这个强度才算「明确要 / 明确不要」，和 dialog/patch 的口径一致。
STRONG_PREFERENCE = 0.5


# 降低方向的强度。high 是另一个方向，和它们之间不能自动互换。
_LOWER_RANK = {"normal": 0, "low": 1, "strict_low": 2}
_CLINICAL_NAME = {
    "sodium": "钠",
    "sugar": "糖",
    "purine": "嘌呤",
    "fat": "脂肪",
    "protein": "蛋白质",
    "fiber": "膳食纤维",
}
_LEVEL_NAME = {"normal": "正常", "low": "低", "strict_low": "严格低", "high": "高"}


def add_clinical(
    ctx: Merge, dim: str, level: ClinicalLevel, source: str, utterance: str | None, via: str
) -> None:
    """同方向加强才接受；放宽或反向保留原要求并记 hard_hard（契约 §6.1、§3.10）。"""
    hard = ctx.stack.hard
    old = hard.clinical.get(dim)
    if old == level:
        return
    stronger = old in _LOWER_RANK and level in _LOWER_RANK and _LOWER_RANK[level] > _LOWER_RANK[old]
    if old is None or stronger:
        hard.clinical = {**hard.clinical, dim: level}
        hard.clinical_source = {**hard.clinical_source, dim: source}
        ctx.note(f"hard.clinical.{dim}", utterance, via)
        return
    name = _CLINICAL_NAME.get(dim, dim)
    ctx.conflict(
        "hard_hard",
        [f"hard.clinical.{dim}:{old}", f"{source}:{level}"],
        "explained",
        f"{name}已按「{_LEVEL_NAME[old]}{name}」控制（{hard.clinical_source.get(dim, '已有要求')}），"
        f"「{source}」要求「{_LEVEL_NAME[level]}{name}」，两者不一致；先保留原要求，需要调整请明确告诉我。",
    )


def merge_taste(ctx: Merge, f: Found, dim: str) -> None:
    soft, turn = ctx.stack.soft, ctx.turn
    weight = f.value
    name = TASTE_NAME.get(dim, dim)
    wish = f"第{turn}轮诉求:{f.clause}"

    tag = TASTE_TAG.get(dim)
    if weight > 0 and tag in ctx.stack.hard.forbidden_tags:
        # 硬约束压制软偏好：保留 hard，这条诉求不写进 soft（§3.10 hard_soft）。
        if tag in ctx.tags_now and (f.role or f.someone):
            note = f"为兼顾不吃{name}的一方，整桌不做{name}味菜，另附辣椒蘸碟供喜{name}者添加"
        else:
            note = f"已记下「{TAG_LABEL[tag]}」的要求，这次仍按{TAG_LABEL[tag]}安排，没有采用「{f.clause}」。"
        ctx.conflict("hard_soft", [f"hard.forbidden_tags:{tag}", wish], "explained", note)
        ctx.blocked.add(dim)
        return

    old = soft.taste.get(dim)
    opposite = old is not None and old * weight < 0
    if opposite and min(abs(old), abs(weight)) >= STRONG_PREFERENCE and dim not in ctx.blocked:
        parties = [f"soft.taste.{dim}:{old:.1f}", wish]
        if dim in ctx.tastes_now:
            # 同一轮里两人一个要一个不要：没有「最新」可言，照顾不要的一方。
            note = f"同桌对{name}的要求相反，先按少{name}安排。"
            ctx.conflict("soft_soft", parties, "explained", note)
            if weight > old:
                return
        else:
            note = f"「{f.clause}」和之前的{name}口味偏好相反，已按最新要求调整。"
            ctx.conflict("soft_soft", parties, "auto_resolved_latest_wins", note)
    set_taste(ctx, dim, weight, f"第{turn}轮'{f.clause}'")
    ctx.note(f.path, f.clause, f.via)


# 不能同时成立的两种口味：要辣 vs 清淡（契约 §3.10 soft_soft 的例子）。
_OPPOSED_TASTES = (("spicy", "light"),)
_TASTE_WANT = {"spicy": "吃辣", "light": "清淡"}


def resolve_opposed_tastes(ctx: Merge) -> None:
    soft = ctx.stack.soft
    for a, b in _OPPOSED_TASTES:
        if soft.taste.get(a, 0) < STRONG_PREFERENCE or soft.taste.get(b, 0) < STRONG_PREFERENCE:
            continue
        a_now, b_now = a in ctx.tastes_now, b in ctx.tastes_now
        parties = [f"soft.taste.{a}:{soft.taste[a]:.1f}", f"soft.taste.{b}:{soft.taste[b]:.1f}"]
        if a_now and b_now:
            note = f"同时提到{_TASTE_WANT[a]}和{_TASTE_WANT[b]}，先兼顾两者，口味不合适请告诉我。"
            ctx.conflict("soft_soft", parties, "explained", note)
            continue
        if not (a_now or b_now):
            continue
        latest, older = (a, b) if a_now else (b, a)
        note = f"按最新要求{_TASTE_WANT[latest]}，不再按{_TASTE_WANT[older]}安排。"
        ctx.conflict("soft_soft", parties, "auto_resolved_latest_wins", note)
        soft.taste = {k: v for k, v in soft.taste.items() if k != older}
        soft.taste_source = {k: v for k, v in soft.taste_source.items() if k != older}
        ctx.stack.provenance.pop(f"soft.taste.{older}", None)


_CHECKED_ITEMS = (
    ("shared", "main_protein_hint", "主菜"),
    ("inventory", "must_use", "必用食材"),
    ("inventory", "available", "现有食材"),
)


def drop_unsafe_items(ctx: Merge) -> None:
    """主菜、现有食材里有过敏或忌口的东西：去掉并记 hard_soft。过敏晚于主菜提出时同样生效。"""
    for section_name, attr, label in _CHECKED_ITEMS:
        section = getattr(ctx.stack, section_name)
        items = getattr(section, attr)
        keep = []
        for item in items:
            hit = _hard_hit(ctx, item)
            if hit is None:
                keep.append(item)
                continue
            note = f"「{item}」在过敏或忌口清单里，{label}不考虑它。"
            if attr == "must_use":
                note += "可以从当前方案里选替代菜，或告诉我您还想用哪种食材。"
            ctx.conflict(
                "hard_soft",
                [hit, f"{section_name}.{attr}:{item}"],
                "explained",
                note,
            )
        if len(keep) != len(items):
            setattr(section, attr, keep)


def _hard_hit(ctx: Merge, item: str) -> str | None:
    hard = ctx.stack.hard
    for atom in expand_allergens([item], ctx.data):
        if atom in hard.allergens:
            return f"hard.allergens:{atom}"
    for name in ingredient_names(item, ctx.data):
        if name in hard.forbidden_ingredients:
            return f"hard.forbidden_ingredients:{name}"
    return None
