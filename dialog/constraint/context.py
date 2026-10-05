"""合并工作区，以及槽位、人群、冲突三处都要用的写栈操作。

写栈的约定（契约 §4、R2、R5）：
    硬约束只增不减；每个非默认字段都在 provenance 里记来源，硬约束保留最早的来源。
"""

from dataclasses import dataclass, field

from dialog.constraint.lexicon import Data, expand_allergens, ingredient_names
from solver.schema import (
    Conflict,
    ConflictKind,
    ConflictResolution,
    ConstraintStack,
    ProvenanceEntry,
)

# 契约 §3.5：人数 1–20。
MAX_PEOPLE = 20


@dataclass
class Merge:
    """一次合并的工作区。stack 是本轮的深拷贝，原地改。"""

    stack: ConstraintStack
    turn: int
    data: Data
    conflicts: list[Conflict] = field(default_factory=list)
    # 本轮写过的口味维度、本轮新加的禁用标签：区分冲突发生在同一轮还是跨轮。
    tastes_now: set[str] = field(default_factory=set)
    tags_now: set[str] = field(default_factory=set)
    # 本轮已经记过硬软冲突的口味维度，不再重复记软软冲突。
    blocked: set[str] = field(default_factory=set)

    def note(self, path: str, utterance: str | None, via: str) -> None:
        self.stack.provenance[path] = ProvenanceEntry(turn=self.turn, utterance=utterance, via=via)

    def conflict(
        self, kind: ConflictKind, parties: list[str], resolution: ConflictResolution, note: str
    ) -> None:
        number = len(self.stack.conflicts) + len(self.conflicts) + 1
        self.conflicts.append(
            Conflict(
                conflict_id=f"c{number}",
                kind=kind,
                parties=parties,
                detected_at_turn=self.turn,
                resolution=resolution,
                resolution_note=note,
                must_surface=True,
            )
        )


def add_allergen(ctx: Merge, raw: str, utterance: str | None, via: str) -> None:
    hard = ctx.stack.hard
    atoms = expand_allergens([raw], ctx.data)
    if raw in hard.allergen_source and set(atoms) <= set(hard.allergens):
        return
    hard.allergens = sorted({*hard.allergens, *atoms})
    if raw not in hard.allergen_source:
        hard.allergen_source = [*hard.allergen_source, raw]
    ctx.note(f"hard.allergens.{raw}", utterance, via)


def add_forbidden(ctx: Merge, raw: str, utterance: str | None, via: str) -> None:
    hard = ctx.stack.hard
    for name in ingredient_names(raw, ctx.data):
        if name not in hard.forbidden_ingredients:
            hard.forbidden_ingredients = [*hard.forbidden_ingredients, name]
            ctx.note(f"hard.forbidden_ingredients.{name}", utterance, via)


def add_tag(ctx: Merge, tag: str, utterance: str | None, via: str) -> None:
    hard = ctx.stack.hard
    if tag not in hard.forbidden_tags:
        hard.forbidden_tags = [*hard.forbidden_tags, tag]
        ctx.tags_now.add(tag)
        ctx.note(f"hard.forbidden_tags.{tag}", utterance, via)


def append_soft(ctx: Merge, attr: str, value: str, utterance: str | None, via: str) -> None:
    soft = ctx.stack.soft
    items = getattr(soft, attr)
    if value not in items:
        setattr(soft, attr, [*items, value])
        ctx.note(f"soft.{attr}.{value}", utterance, via)


def set_taste(ctx: Merge, dim: str, weight: float, source: str) -> None:
    soft = ctx.stack.soft
    soft.taste = {**soft.taste, dim: weight}
    soft.taste_source = {**soft.taste_source, dim: f"{weight:.1f} ← {source}"}
    ctx.tastes_now.add(dim)
