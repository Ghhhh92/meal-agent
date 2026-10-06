"""dialog/router.py 单测。只用标准库 + pytest，CI 能直接跑。"""

import json
from pathlib import Path

import pytest

from dialog.router import Intent, ordinal, route

A = Intent.CONSTRAINT_APPEND
R = Intent.PARTIAL_REPLACE
N = Intent.PLAN_REJECT
Q = Intent.CLARIFY
C = Intent.CONFLICT_RESOLVE
B = Intent.ROLLBACK

# 第 2 轮起视为已有方案。菜名取自 api/pipeline.py 的占位方案，均存在于菜谱 CSV。
PLAN = ("咸肉蒸蛋", "蒸菜卷", "红糖姜枣茶")

CASES_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "dialogue_cases_20.json"

# 官方 20 组用例逐轮的期望意图。
# 这是 D 按 contracts/constraint_stack.md §5 标注的，官方数据本身不带意图标签。
# 其中 id1 = 模糊追问、id15 第 2 轮 = 约束追加、id20 第 2 轮 = 需求矛盾，是架构文档 §6 点名的例子。
EXPECTED = {
    1: [Q],
    2: [A],
    3: [A],
    4: [A],
    5: [A],
    6: [A],
    7: [A],
    8: [A],
    9: [A],
    10: [A],
    11: [A],
    12: [A],
    13: [A],
    14: [A],
    15: [Q, A],
    16: [Q, A],
    17: [Q, A],
    18: [A, A],
    19: [Q, A, A],
    20: [A, C, A, A],
}


def _official_turns():
    # parametrize 只接受序列，传 generator 在新版 pytest 里会直接报错。
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    return [
        pytest.param(message, i > 0, EXPECTED[case["id"]][i], id=f"id{case['id']}-turn{i + 1}")
        for case in cases
        for i, message in enumerate(case["user_messages"])
    ]


@pytest.mark.parametrize(("message", "has_plan", "expected"), _official_turns())
def test_official_cases(message, has_plan, expected):
    assert route(message, PLAN if has_plan else ()).intent == expected


def test_expected_covers_all_official_turns():
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    assert {c["id"]: len(c["user_messages"]) for c in cases} == {
        k: len(v) for k, v in EXPECTED.items()
    }


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # 回溯
        ("还是按之前那个来吧", B),
        ("我还是想要原来的", B),
        ("换回去吧", B),
        ("刚才那个方案挺好的", B),
        ("算了按刚才那样", B),
        ("照原来的来", B),
        # 整桌否定
        ("这桌不行", N),
        ("这些都不喜欢", N),
        ("换一桌", N),
        ("重新推荐一下", N),
        # 看起来像否定，其实是加条件
        ("辣的都不要", A),
        ("这顿不要太油", A),
        ("这些不要太辣", A),
        ("换个清淡的", A),
        ("我这个人不喜欢辣", A),
        ("咸肉蒸蛋特别好吃，再加个汤", A),
        ("按刚才说的，不要辣", A),
        ("换一道清淡的", A),
    ],
)
def test_with_plan(message, expected):
    assert route(message, PLAN).intent == expected


@pytest.mark.parametrize(
    ("message", "target"),
    [
        ("把那个汤换掉", "那个汤"),
        ("咸肉蒸蛋不要了", "咸肉蒸蛋"),
        ("那道菜不想吃", "那道菜"),
        ("这个汤换一个", "这个汤"),
        ("换个汤", "汤"),
        ("不要这道", "这道"),
        ("不想吃那盘菜", "那盘菜"),
        # 只要求换、没说哪道，由 dialog/patch 决定换哪道。
        ("换一道", "一道"),
        ("再换一个吧", "一道"),
        # 序数要先于「换一个」认出来，否则会被当成随便换一道。
        ("第二道不想吃，换一个", "第二道"),
        ("第3个菜换掉", "第3个菜"),
        ("把第一道换掉", "第一道"),
        # 指代后面的副词不算进目标。
        ("那道菜也不要", "那道菜"),
    ],
)
def test_partial_replace_target(message, target):
    result = route(message, PLAN)
    assert result.intent == R
    assert result.target == target


@pytest.mark.parametrize(
    ("target", "n"),
    [("第二道", 2), ("第3个菜", 3), ("第十道", 10), ("一道", None), ("那道菜", None), (None, None)],
)
def test_ordinal(target, n):
    assert ordinal(target) == n


@pytest.mark.parametrize(
    ("message", "target", "replacement"),
    [
        ("把蒸菜卷换成冬瓜汤", "蒸菜卷", "冬瓜汤"),
        ("把汤换成冬瓜排骨汤吧", "汤", "冬瓜排骨汤"),
        ("红糖姜枣茶换成个绿豆汤。", "红糖姜枣茶", "绿豆汤"),
        ("把蒸菜卷换成清淡点的", "蒸菜卷", None),
        ("把蒸菜卷换成不辣的", "蒸菜卷", None),
        ("把蒸菜卷换掉", "蒸菜卷", None),
    ],
)
def test_partial_replace_replacement(message, target, replacement):
    result = route(message, PLAN)
    assert (result.intent, result.target, result.replacement) == (R, target, replacement)


@pytest.mark.parametrize(
    "message",
    ["还是按之前那个来吧", "这桌不行", "把那个汤换掉", "咸肉蒸蛋不要了", "换一道", "算了按刚才那样"],
)
def test_no_plan_means_no_rollback_reject_replace(message):
    """还没出过方案时，无从回溯、否定或替换。"""
    assert route(message).intent in (A, Q)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("我老公爱吃辣，我一点辣都不能吃", C),
        ("有人想吃鱼，有人不吃鱼", C),
        # 一个人自己的犹豫，不是两个人的矛盾
        ("我想吃辣，我不想吃太辣", A),
        # 两个人各有要求，但不针对同一样东西，能同时满足
        ("小孩不吃辣，老人牙口不好", A),
        ("老公爱吃肉，孩子不吃葱", A),
    ],
)
def test_conflict(message, expected):
    assert route(message).intent == expected
    assert route(message, PLAN).intent == expected


@pytest.mark.parametrize("message", ["", "   ", None])
def test_empty_input_does_not_crash(message):
    assert route(message).intent == Q
    assert route(message, PLAN).intent == A


def test_clarify_only_before_plan():
    """已有方案后，一句没信息量的话按约束追加处理（沿用现有约束），不再算模糊追问。"""
    assert route("帮我想顿晚饭").intent == Q
    assert route("帮我想顿晚饭", PLAN).intent == A


def test_default_rule_name():
    assert route("最近在减脂").rule == "default"
