"""人群：特殊人群套用 clinical_map、按成员记 audience_members、按成员数估人数。

成员只用来记 audience_members，不改变条件本身（契约 §3.5）。
"""

from dialog.constraint.conflicts import add_clinical
from dialog.constraint.context import MAX_PEOPLE, Merge, add_forbidden, add_tag
from dialog.constraint.lexicon import GroupRule
from dialog.constraint.slots import TAG_LABEL, ConstraintPatch, Found
from solver.schema import AudienceMember


def add_group(ctx: Merge, group: str, utterance: str | None, source: str) -> None:
    rule = ctx.data.clinical_map.get(group, GroupRule())
    via = f"clinical_map:{group}"
    for dim, level in rule.clinical.items():
        add_clinical(ctx, dim, level, source, utterance, via)
    for raw in rule.forbidden_ingredients:
        add_forbidden(ctx, raw, utterance, via)
    for tag in rule.forbidden_tags:
        add_tag(ctx, tag, utterance, via)


def merge_members(ctx: Merge, found: tuple[Found, ...]) -> None:
    """成员只按对话里提到、且带条件的填（契约 §3.5）；同一成员的条件累加。"""
    roles = list(dict.fromkeys(f.role for f in found if f.role))
    for role in roles:
        mine = [(f, label) for f in found if f.role == role and (label := _member_label(f))]
        if not mine:
            continue
        labels = list(dict.fromkeys(label for _, label in mine))
        members = list(ctx.stack.structure.audience_members)
        index = next((i for i, m in enumerate(members) if m.role == role), None)
        if index is None:
            members.append(AudienceMember(role=role, constraints=labels, source_turn=ctx.turn))
        else:
            old = members[index]
            extra = [x for x in labels if x not in old.constraints]
            members[index] = old.model_copy(update={"constraints": [*old.constraints, *extra]})
        ctx.stack.structure.audience_members = members
        ctx.note(f"structure.audience_members.{role}", mine[0][0].clause, "rule:成员抽取")


def _member_label(f: Found) -> str | None:
    if f.path == "hard.forbidden_tags":
        return TAG_LABEL.get(f.value)
    if f.path == "hard.allergens":
        return f"{f.value}过敏"
    if f.path == "hard.forbidden_ingredients":
        return f"不吃{f.value}"
    if f.path in ("hard.clinical", "soft.texture"):
        return f.value
    return None


def estimate_people(ctx: Merge, patch: ConstraintPatch) -> None:
    """提到家人又没说几个人：至少按「成员数 + 我」估。用户说过具体人数就不动。"""
    structure = ctx.stack.structure
    if structure.people_source != "inferred_default":
        return
    roles = {m.role for m in structure.audience_members} | set(patch.roles)
    estimate = min(len(roles) + 1, MAX_PEOPLE)
    if roles and estimate > structure.people:
        structure.people = estimate
        ctx.note("structure.people", patch.utterance, "rule:人数估计(成员数+1)")
