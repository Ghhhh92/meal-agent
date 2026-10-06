"""api/backend 的接线测试：用真实菜谱卡片和词表，只验证检索和硬约束过滤接对了。"""

import pytest

from api import backend, pipeline
from dialog import turn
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


def test_app_startup_installs_backend(monkeypatch):
    # 进 lifespan 才会装后端；monkeypatch 负责测完把 BACKEND 还原成 None，不影响别的测试。
    from fastapi.testclient import TestClient

    from api import app as app_module

    monkeypatch.setattr(pipeline, "BACKEND", None)
    with TestClient(app_module.app):
        assert pipeline.BACKEND is not None


# ── 忌口回归（2026-10-06 已修复，原为 xfail(strict)）────────────────────────
# 修复前：verify 判忌口拿忌口词和配料名做**完全相等**比较，而 B 的配料 normalized
# 大多是恒等映射 → 「不吃虾」滤不掉「虾仁」「小龙虾」，「不吃猪肉」滤不掉「猪肉末」；
# 「不吃辣」的证据词表只收了几种写法，「小米椒」「朝天椒」「干红辣椒段」漏过。
# 修复：forbidden 分支改走 allergen_match.allergen_hits（归一 + 上位展开 + 精确匹配），
# 并补齐 allergen_alias.json 的猪肉部位/虾制品别名与 spicy 证据词表。
# 这三条从 xfail(strict) 转为**常驻回归测试**。


def _pool_after(utterance):
    stack = turn.advance(
        None, utterance, backend.build(), session_id="s-leak", trace_id="t-leak", now=NOW
    ).stack
    return backend.candidates(stack)


def _leaked(cards, words):
    return sorted({c.name for c in cards for i in c.ingredients if any(w in i.name for w in words)})


@pytest.mark.parametrize(
    ("utterance", "words"),
    [
        ("我不吃虾，三菜一汤", ["虾"]),
        ("我不吃猪肉，两菜一汤", ["猪肉"]),
        ("帮我安排晚饭，不吃辣", ["小米椒", "朝天椒", "红辣椒", "干辣椒"]),
    ],
)
def test_forbidden_words_leave_no_matching_ingredient_in_pool(utterance, words):
    assert _leaked(_pool_after(utterance), words) == []
