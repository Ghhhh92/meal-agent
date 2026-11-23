"""gen/understanding：模型兜底只能追加限制，不能删除，也不能凭空造出句子里没有的食材。"""

import json

import pytest

from dialog.constraint.slots import extract
from gen import understanding


class Model:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def complete(self, messages, *, timeout=None, max_tokens=None):
        self.calls.append(json.loads(messages[1]["content"]))
        return self.reply(self.calls[-1]) if callable(self.reply) else self.reply


@pytest.fixture(autouse=True)
def _fresh_cache():
    understanding._classify.cache_clear()
    yield
    understanding._classify.cache_clear()


def _found(model, utterance, dishes=()):
    return [(f.path, f.value) for f in understanding.infer_constraints(model, extract(utterance), dishes)]


@pytest.mark.parametrize(
    ("utterance", "label", "expected"),
    [
        ("我家孩子碰不得花生", "allergy", ("hard.allergens", "花生")),
        ("海鲜我一吃就起疹子", "allergy", ("hard.allergens", "海鲜")),
        ("老婆最近在戒牛肉", "avoid", ("hard.forbidden_ingredients", "牛肉")),
        ("家里剩了点豆腐得消耗掉", "must_use", ("inventory.must_use", ("豆腐",))),
    ],
)
def test_rule_misses_are_recovered(utterance, label, expected):
    assert not extract(utterance).found
    model = Model(lambda call: json.dumps({term: label for term in call["食材"]}, ensure_ascii=False))
    assert _found(model, utterance) == [expected]
    assert model.calls == [{"句子": utterance, "食材": [expected[1] if isinstance(expected[1], str) else expected[1][0]]}]


def test_model_cannot_add_food_the_user_did_not_mention():
    model = Model('{"花生": "allergy", "虾": "allergy"}')
    assert _found(model, "我家孩子碰不得花生") == [("hard.allergens", "花生")]


def test_must_use_is_ignored_next_to_negation_or_avoidance():
    assert _found(Model('{"牛肉": "must_use"}'), "老婆最近在戒牛肉") == []
    assert _found(Model('{"花生": "must_use"}'), "花生我吃了会痒") == []


def test_clauses_without_ingredients_or_with_private_details_stay_local():
    model = Model('{"花生": "allergy"}')
    assert _found(model, "口味想要温和一点") == []
    assert _found(model, "医生说孩子碰不得花生") == []
    assert model.calls == []


def test_clause_about_a_dish_on_the_table_is_left_to_the_router():
    model = Model('{"鸡蛋": "avoid"}')
    assert _found(model, "番茄炒蛋里的鸡蛋太老了", dishes=("番茄炒蛋",)) == []
    assert model.calls == []


@pytest.mark.parametrize("reply", [None, "allergy", "[]", '{"花生": "maybe"}'])
def test_invalid_replies_add_nothing(reply):
    assert _found(Model(reply), "我家孩子碰不得花生") == []


def test_failures_are_retried_and_successes_are_cached():
    replies = iter([None, '{"花生": "allergy"}'])
    model = Model(lambda call: next(replies))
    assert _found(model, "我家孩子碰不得花生") == []
    assert _found(model, "我家孩子碰不得花生") == [("hard.allergens", "花生")]
    assert _found(model, "我家孩子碰不得花生") == [("hard.allergens", "花生")]
    assert len(model.calls) == 2


def test_ingredient_terms_skip_ambiguous_single_characters():
    assert understanding.ingredient_terms("吃米饭喝水") == ("米饭",)
    assert understanding.ingredient_terms("不吃虾") == ("虾",)
