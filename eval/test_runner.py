"""eval/ 自身的回归测试（CI 的 ``unit-tests`` 闸按 ``eval/test_*.py`` 模式收集）。

守三件事：

1. **评测集规模与来源**：官方 20 组来自 ``data/raw/``，自拟 ≥75 条，合计 ≥95；
2. **夹具与解析**：``@LONG2000`` 宏、``avoid`` 的字符串键归一、菜名抽取；
3. **评分器真的会报错**：造一个「文本里写了库里没有的菜」的文本，必须被判为幻觉——
   一个从不报错的评分器，等于没有评分器。

另有一个最小的端到端冒烟（真跑 1 条官方用例），确认 runner 的链路没断；它会把
``pipeline.BACKEND`` / ``_store`` / ``pipeline.render`` 用完还原，不污染其它测试。

注：单元测试里故意传 ``stack=None``——文本侧幻觉检查与约束栈无关，这样就不必为了
造一个合法的 ``ConstraintStack`` 而引入一堆无关字段；**涉栈的那条路径由端到端冒烟覆盖**。
"""

from __future__ import annotations

from collections import Counter

import pytest

from api import backend as api_backend
from api import pipeline
from eval import runner
from eval.scorer import extract_dish_names, index_from_cards, score_turn
from solver.schema import PlanSlot, RecipeCard


def _card(dish_id: str, name: str) -> RecipeCard:
    return RecipeCard.model_construct(dish_id=dish_id, name=name, ingredients=[])


def _slot(recipe_id: str, dish_name: str, slot_id: str = "s1") -> PlanSlot:
    return PlanSlot.model_construct(
        slot_id=slot_id,
        role="热菜",
        dish_name=dish_name,
        recipe_id=recipe_id,
        source="library",
        content_hash="h",
        servings=1,
    )


# ── 用例集结构 ─────────────────────────────────────────────────────────────


def test_official_cases_come_from_data_raw() -> None:
    """官方 20 组必须从 data/raw 读，不在 eval/cases/ 里留副本（否则两份必然漂移）。"""
    cases = runner.load_cases("official")
    assert len(cases) == 20
    assert all(c["kind"] == "official" for c in cases)
    assert runner.OFFICIAL_CASES.exists()


def test_extra_cases_cover_three_sources() -> None:
    cases = runner.load_cases("extra")
    kinds = {c["kind"] for c in cases}
    assert {"interaction", "boundary", "adversarial"} <= kinds, kinds
    assert len(cases) >= 75, f"自拟用例应 ≥75 条，实际 {len(cases)}"


def test_total_case_count_at_least_95() -> None:
    """架构 §8.2 的「≥95 条」是设计目标，这里把它变成机器校验。"""
    cases = runner.load_cases("all")
    assert len(cases) >= 95, f"评测集应 ≥95 条，实际 {len(cases)}"


def test_case_ids_are_unique() -> None:
    ids = [c["id"] for c in runner.load_cases("all")]
    assert len(ids) == len(set(ids)), "用例 id 重复，跑批结果会串线"


def test_six_interaction_classes_covered() -> None:
    """六类交互每类都要有用例（架构 §8.2：每类 ≥6 条）。"""
    names = [
        c.get("interaction")
        for c in runner.load_cases("extra")
        if c["kind"] == "interaction"
    ]
    counts = Counter(n for n in names if n)
    assert len(counts) == 6, f"应覆盖 6 类交互，实际 {sorted(counts)}"
    for name, n in counts.items():
        assert n >= 6, f"「{name}」只有 {n} 条，应 ≥6"


# ── 夹具与解析 ─────────────────────────────────────────────────────────────


def test_long_input_macro_expands() -> None:
    assert len(runner._expand(runner.LONG_MACRO)) == runner.LONG_TARGET_CHARS
    assert runner._expand("普通输入") == "普通输入"


def test_avoid_keys_normalized_to_int() -> None:
    """JSON 的键是字符串；不归一的话 ``.get(2)`` 永远拿不到，忌口检查会静默失效。"""
    out = runner._normalize_avoid({"1": ["虾"], "2": ["香菜"]})
    assert out == {1: ["虾"], 2: ["香菜"]}
    assert out.get(2) == ["香菜"]
    assert runner._normalize_avoid(None) == {}


def test_extract_dish_names() -> None:
    text = "为您安排2人的晚餐：\n1. 家常鲈鱼\n2. 蚝油生菜\n3) 番茄蛋汤\n\n想调整口味直接告诉我。"
    assert extract_dish_names(text) == ["家常鲈鱼", "蚝油生菜", "番茄蛋汤"]
    assert extract_dish_names("") == []
    assert extract_dish_names("没有任何清单") == []


# ── 评分器必须真的会报错 ───────────────────────────────────────────────────


def test_text_hallucination_is_detected() -> None:
    """文本里出现库里没有的菜名 → 必须计入幻觉并判不通过。"""
    index = index_from_cards([_card("d1", "家常鲈鱼")])
    score = score_turn(
        case_id="T1",
        turn=1,
        user="两个人吃晚饭",
        intent="constraint_append",
        slots=[_slot("d1", "家常鲈鱼")],
        stack=None,
        text="为您安排：\n1. 家常鲈鱼\n2. 白日飞升龙肝凤髓",
        index=index,
        lookup=lambda rid: None,
    )
    assert score.text_hallucinations == ("白日飞升龙肝凤髓",)
    assert score.hallucination_count == 1
    assert not score.ok
    assert "文本幻觉×1" in score.flags


def test_clean_text_scores_ok() -> None:
    index = index_from_cards([_card("d1", "家常鲈鱼")])
    score = score_turn(
        case_id="T2",
        turn=1,
        user="两个人吃晚饭",
        intent="constraint_append",
        slots=[_slot("d1", "家常鲈鱼")],
        stack=None,
        text="为您安排：\n1. 家常鲈鱼",
        index=index,
        lookup=lambda rid: None,
    )
    assert score.text_hallucinations == ()
    assert score.ok
    assert score.flags == ()


def test_avoid_words_are_cross_checked() -> None:
    """忌口交叉复查：独立于 pipeline 的约束栈，直接查配料名子串。"""
    from solver.schema import Ingredient

    card = RecipeCard.model_construct(
        dish_id="d1",
        name="白灼虾",
        ingredients=[Ingredient.model_construct(name="基围虾", normalized="虾")],
    )
    index = index_from_cards([card])
    score = score_turn(
        case_id="T3",
        turn=1,
        user="我不吃虾",
        intent="constraint_append",
        slots=[_slot("d1", "白灼虾")],
        stack=None,
        text="为您安排：\n1. 白灼虾",
        index=index,
        lookup=lambda rid: card,
        avoid_words=["虾"],
    )
    assert score.avoid_hits == ("白灼虾含虾",)
    # 忌口复查是**参考项**，不进 CI 判据（子串匹配有误报风险，见 eval/cases/README.md）
    assert score.ok


def test_aggregate_counts() -> None:
    score = score_turn(
        case_id="T4",
        turn=1,
        user="x",
        intent=None,
        slots=[],
        stack=None,
        text="为您安排：\n1. 任意菜",
        index=index_from_cards([]),
        lookup=lambda rid: None,
    )
    summary = runner.aggregate([score])
    assert summary["turns"] == 1
    assert summary["hallucinations"] == 1  # 库是空的 → 任何菜名都是幻觉
    assert summary["failed_turns"] == 1


def test_decide_reports_red_lines() -> None:
    summary = {
        "crashed": 1,
        "empty": 0,
        "hard_violations": 2,
        "hallucinations": 3,
        "hallucination_rate": 0.03,
    }
    passed, reasons = runner._decide("all", summary)
    assert not passed
    assert any("崩溃" in r for r in reasons)
    assert any("硬约束违规" in r for r in reasons)
    assert any("幻觉" in r for r in reasons)
    # existence 子集只看幻觉：合规时不该因硬约束项被判失败
    passed_hard_only, _ = runner._decide(
        "hard",
        {**summary, "hallucinations": 0, "crashed": 0, "empty": 0, "hard_violations": 0},
    )
    assert passed_hard_only


# ── 端到端冒烟 ─────────────────────────────────────────────────────────────


def test_runner_end_to_end_smoke() -> None:
    """真跑 1 条官方用例，确认 runner 链路（后端 → 驱动 → 评分）没断。"""
    saved_backend = pipeline.BACKEND
    saved_store = pipeline._store
    try:
        api_backend.install()
        if pipeline.BACKEND is None:
            pytest.skip("菜谱卡片不可用，跳过端到端冒烟")
        cases = runner.load_cases("official", limit=1)
        scores, summary = runner.run_suite(cases)
        assert summary["turns"] >= 1
        assert summary["crashed"] == 0, "官方用例第一轮就崩了 —— 红线③要求任何失败路径都有降级"
        assert summary["hard_violations"] == 0
        assert summary["hallucinations"] == 0
        assert all(s.has_stack for s in scores), "没拿到约束栈，硬约束检查会退化成空跑"
    finally:
        pipeline.BACKEND = saved_backend
        pipeline._store = saved_store
