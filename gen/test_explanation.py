"""gen/explanation：模型写的搭配说明只有在方案事实撑得住时才显示。"""

import json

import pytest

from gen import explanation
from retrieval.pool import load_cards
from solver.schema import PlanSlot, PlanVersion

DISHES = ("蚝油生菜", "清蒸海蛎子", "瓦罐牛肉汤")


@pytest.fixture(scope="module")
def cards():
    by_name = {card.name: card for card in load_cards()}
    return {name: by_name[name] for name in DISHES}


@pytest.fixture
def plan(cards):
    slots = [
        PlanSlot(slot_id=f"s{i}", role=card.role, dish_name=name, recipe_id=card.dish_id,
                 source="library", content_hash="h", servings=2)
        for i, (name, card) in enumerate(cards.items(), start=1)
    ]
    return PlanVersion(version=1, turn=1, slots=slots)


def _lookup(cards):
    by_id = {card.dish_id: card for card in cards.values()}
    return by_id.get


class Model:
    def __init__(self, reply):
        self.reply = reply
        self.messages = None

    def complete(self, messages, *, timeout=None, max_tokens=None):
        self.messages = messages
        return self.reply


def test_grounded_note_is_kept_and_prompt_carries_only_plan_facts(plan, cards):
    note = "蚝油生菜爽口，海蛎子清蒸保留鲜味，萝卜牛肉汤暖身，荤素冷热都照顾到。"
    model = Model(note)
    assert explanation.explain(model, plan, _lookup(cards), ["清淡"]) == note
    payload = json.loads(model.messages[1]["content"])
    assert [dish["菜名"] for dish in payload["菜品"]] == list(DISHES)
    assert payload["用户偏好"] == ["清淡"]
    assert "生菜" in payload["菜品"][0]["主料"] and "盐" not in payload["菜品"][0]["主料"]


@pytest.mark.parametrize(
    "note",
    [
        "清蒸海蛎子搭配红烧肉，口味丰富。",
        "清蒸海蛎子配上虾仁炒蛋，鲜上加鲜。",
        "蚝油生菜里加了鸡，更香。",
        "蚝油生菜热量低，适合减肥。",
        "这桌菜每人约500千卡，蚝油生菜清爽。",
        "整体搭配均衡，口味清淡。",
        "蚝油生菜",
        "清蒸海蛎子" + "很好吃" * 40,
    ],
)
def test_unbacked_notes_are_dropped(plan, cards, note):
    assert explanation.explain(Model(note), plan, _lookup(cards)) is None


def test_generic_words_backed_by_the_plan_pass(cards):
    note = "海鲜配青菜，清蒸海蛎子和蚝油生菜都很清淡，牛肉汤补充蛋白质。"
    assert explanation.check(note, DISHES, list(cards.values())) is None


def test_model_failure_returns_none(plan, cards):
    assert explanation.explain(Model(None), plan, _lookup(cards)) is None
