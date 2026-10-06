"""api/backend 的接线测试：用真实菜谱卡片和词表，只验证检索和硬约束过滤接对了。"""

from api import backend, pipeline
from retrieval import pool as retrieval
from solver.schema import ConstraintStack, PlanSlot, SessionMeta
from verify import expand_allergens, violations_for_card

NOW = "2026-10-05T12:00:00+08:00"


def _stack(allergens=()):
    return ConstraintStack(
        meta=SessionMeta(
            session_id="s-backend",
            turn=1,
            trace_id="t-backend",
            source_mode="explicit",
            created_at=NOW,
            updated_at=NOW,
        ),
        hard={"allergens": expand_allergens(allergens)},
    )


def _slot(recipe_id, name="测试菜"):
    return PlanSlot(
        slot_id="slot-1",
        role="热菜",
        dish_name=name,
        recipe_id=recipe_id,
        source="library",
        content_hash=recipe_id,
        servings=2,
        reason_codes=["测试"],
    )


def _seafood_card():
    hard = _stack(["海鲜"]).hard
    return next(c for c in retrieval._load_cards() if violations_for_card(c, hard))


def test_candidates_drop_allergen_dishes_and_keep_the_rest():
    stack = _stack(["海鲜"])
    kept = backend.candidates(stack)
    kept_ids = {c.dish_id for c in kept}

    assert kept, "海鲜过敏不该把整个菜谱库滤空"
    assert all(not violations_for_card(c, stack.hard) for c in kept)
    assert _seafood_card().dish_id not in kept_ids


def test_slot_ok_uses_the_same_verdict_as_the_pool():
    card = _seafood_card()
    slot = _slot(card.dish_id, card.name)

    assert backend.slot_ok(slot, _stack())
    assert not backend.slot_ok(slot, _stack(["海鲜"]))


def test_dish_missing_from_library_cannot_stay():
    assert backend.lookup("r9999") is None
    assert not backend.slot_ok(_slot("r9999"), _stack())


def test_install_sets_pipeline_backend(monkeypatch):
    monkeypatch.setattr(pipeline, "BACKEND", None)
    installed = backend.install()
    assert pipeline.BACKEND is installed
    assert installed.recipes("r0001") is not None
