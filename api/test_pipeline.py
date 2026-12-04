"""api/pipeline.py 单测：会话层接进 answer() 之后的多轮行为。不需要 fastapi。

后端用 dialog/test_turn 里的假检索 + 假过滤，真实实现由 B / E 提供。
"""

import json

import pytest

from api import backend as recipe_backend
from api import pipeline
from api.session import rebuild_session_id
from dialog.session import SessionStore
from dialog.test_turn import FakeBackend
from eval.scorer import extract_dish_names


@pytest.fixture
def live(monkeypatch, tmp_path):
    """挂上假后端和临时会话存储。返回一个函数，调用它可以模拟服务重启（清空会话）。"""
    stores = []

    def restart():
        store = SessionStore(db_path=tmp_path / f"s{len(stores)}.db")
        stores.append(store)
        monkeypatch.setattr(pipeline, "_store", store)

    monkeypatch.setattr(pipeline, "BACKEND", FakeBackend().backend())
    restart()
    yield restart
    for store in stores:
        store.close()


def _say(history, session_id="s-1"):
    """模拟客户端：每轮带上完整历史，把回答也追加进历史。"""
    reply = pipeline.answer(history, session_id)
    text = "".join(reply.pieces)
    history.append({"role": "assistant", "content": text})
    return text, reply.intent


def _user(history, text):
    history.append({"role": "user", "content": text})
    return history


def test_without_backend_does_not_suggest_dishes(monkeypatch):
    monkeypatch.setattr(pipeline, "BACKEND", None)
    messages = [{"role": "user", "content": "我对鸡蛋过敏，安排晚饭"}]
    text, degraded, recipe_ids = pipeline.answer_text(messages, "s", "trace")
    assert degraded and not recipe_ids and extract_dish_names(text) == []
    assert "暂时无法校验" in text and "咸肉蒸蛋" not in text


@pytest.mark.parametrize(
    ("declaration", "food"),
    [("过敏原是虾", "虾"), ("过敏食材：鸡蛋", "鸡蛋"), ("我对虾过敏", "虾")],
)
@pytest.mark.parametrize("stateless", [False, True])
def test_allergy_word_orders_preserve_conflict(live, declaration, food, stateless):
    history = _user([], f"两个人吃晚饭，{declaration}")
    _say(history)
    if stateless:
        live()
    text, _ = _say(_user(history, f"必须用{food}"))
    assert f"「{food}」在过敏或忌口清单里" in text
    assert "已满足：必须用" not in text


def test_unidentified_allergy_blocks_new_and_existing_menus_until_confirmed(live):
    history = _user([], "两个人吃晚饭")
    assert extract_dish_names(_say(history)[0])
    for utterance in ("我对鸡蛋和某种酱过敏", "恢复上一版", "必须用虾"):
        text, intent = _say(_user(history, utterance))
        assert intent == "clarify"
        assert "请列出所有需要避开的过敏食材" in text
        assert not extract_dish_names(text)
    live()
    text, _ = _say(_user(history, "鱼"))
    assert extract_dish_names(text)
    allergens = pipeline._store.get("s-1")["stack"]["hard"]["allergens"]
    assert {"鱼", "鸡蛋"} <= set(allergens)


@pytest.mark.parametrize(("required", "terms"), [("梅干菜", {"梅干菜"}), ("鸡精和梅干菜", {"鸡精", "梅干菜"})])
def test_catalog_ingredients_are_enforced(live, monkeypatch, required, terms):
    monkeypatch.setattr(pipeline, "BACKEND", recipe_backend.build())
    reply = pipeline.answer(_user([], f"必须用{required}"), "must")
    text = "".join(reply.pieces)
    actual = {
        item.normalized for recipe_id in reply.recipe_ids
        for item in recipe_backend.lookup(recipe_id).ingredients
    }
    assert terms <= actual
    assert all(f"必须用{term}" in text for term in terms)


def test_mixed_required_ingredients_ask_about_each_unknown(live):
    text, intent = _say(_user([], "必须用鸡精和月亮果冻以及星尘酱"))
    assert intent == "clarify" and not extract_dish_names(text)
    assert "「月亮果冻」、「星尘酱」" in text
    assert pipeline._store.get("s-1")["stack"]["inventory"]["must_use"] == ["鸡精"]


def test_redo_changes_recipe_ids_and_preserves_allergy_and_structure(live, monkeypatch):
    from collections import Counter

    from verify import violations_for_card

    monkeypatch.setattr(pipeline, "BACKEND", recipe_backend.build())
    history = _user([], "两个人吃晚饭，三菜一汤，过敏原是虾")
    first = pipeline.answer(history, "redo")
    second = pipeline.answer(_user(history, "这桌我不喜欢，整桌重做"), "redo")
    assert second.intent == "plan_reject"
    assert set(first.recipe_ids).isdisjoint(second.recipe_ids)
    cards = [recipe_backend.lookup(id_) for id_ in second.recipe_ids]
    assert Counter(card.role for card in cards) == {"热菜": 3, "汤羹": 1}
    hard = pipeline._load(pipeline._store, "redo", [message["content"] for message in history]).hard
    assert "虾" in hard.allergens and all(not violations_for_card(card, hard) for card in cards)


def test_vague_meal_asks_once_and_keeps_later_allergy(live):
    history = _user([], "今晚吃啥")
    first, _ = _say(history)
    assert first.startswith("这顿几个人吃？") and len(extract_dish_names(first)) == 3
    second, _ = _say(_user(history, "两个人，我对鱼过敏"))
    assert "2人" in second and "这顿几个人吃？" not in second
    again, _ = _say(_user(history, "继续按上面的条件"))
    assert "清蒸鲈鱼" not in again and "这顿几个人吃？" not in again


def _note(messages):
    """Fake model reply for the pairing note: a sentence about the first dish it was given."""
    dishes = json.loads(messages[1]["content"]).get("菜品") or [{}]
    return f"{dishes[0].get('菜名', '')}做法家常，适合今晚一起吃。"


@pytest.mark.parametrize(
    "utterance",
    [
        "家里现在就剩番茄、鸡蛋和土豆了，这顿饭还能怎么弄？要能当正餐。",
        "两个人晚饭，冰箱里只有番茄、鸡蛋和土豆",
    ],
)
def test_strict_pantry_produces_dinner_from_the_stock(live, monkeypatch, utterance):
    assert recipe_backend.install()
    monkeypatch.setattr(pipeline, "_model", None)
    reply = pipeline.answer(_user([], utterance), "pantry")
    text = "".join(reply.pieces)
    assert extract_dish_names(text) == ["芙蓉蒸蛋", "葱香土豆泥", "酸辣土豆丝"]
    pool = recipe_backend.candidates(
        pipeline._load(pipeline._store, "pantry", [utterance])
    )
    # 青椒番茄土豆片 requires a fresh vegetable outside the inventory.
    assert "r1459" not in {card.dish_id for card in pool}


def test_pantry_shortage_keeps_only_available_library_dishes_without_a_model(live, monkeypatch):
    assert recipe_backend.install()
    monkeypatch.setattr(pipeline, "_model", None)
    text, _ = _say(_user([], "两个人吃晚饭，一菜一汤，家里就剩南瓜、胡萝卜、白菜"))
    assert extract_dish_names(text) == ["醋溜白菜"]
    assert "未满足：2道菜（当前1道）；1道汤羹（当前0道）" in text


def test_catalog_mode_drops_supplements_even_when_restoring(live, monkeypatch):
    class Model:
        def complete(self, messages, *, timeout=None, max_tokens=None):
            return _note(messages) if "补位菜" not in messages[0]["content"] else "1"

    assert recipe_backend.install()
    monkeypatch.delenv("MEAL_AGENT_RECIPE_MODE", raising=False)
    monkeypatch.setattr(pipeline, "_model", Model())
    history = _user([], "两个人吃晚饭，一菜一汤，家里就剩南瓜、胡萝卜、白菜")
    first, _ = _say(history)
    assert "【新拟】" in first
    _say(_user(history, "我对胡萝卜过敏"))
    monkeypatch.setenv("MEAL_AGENT_RECIPE_MODE", "catalog-only")
    text, _ = _say(_user(history, "恢复上一版"))
    assert extract_dish_names(text) == ["醋溜白菜"]
    strict, _ = _say(_user([], "两个人吃晚饭，一菜一汤，家里就剩南瓜、胡萝卜、白菜"), "strict")
    assert all(not name.startswith("【新拟】") for name in extract_dish_names(strict))
    assert "未满足" in strict


def test_local_model_maps_soft_preferences_and_fills_reviewed_library_gaps(live, monkeypatch):
    observed = []

    class Model:
        def complete(self, messages, *, timeout=None, max_tokens=None):
            system = messages[0]["content"]
            observed.append((system, messages[1]["content"], timeout))
            if "映射" in system:
                return "light"
            if "补位菜" in system:
                return "2"
            return _note(messages)

    assert recipe_backend.install()
    monkeypatch.setattr(pipeline, "_model", Model())
    history = _user([], "两个人吃晚饭，口味想要温和一些")
    text, _ = _say(history)
    assert "偏好清淡" in text and "搭配说明" in text
    assert observed[0][1] == "口味想要温和一些"

    pantry = _user([], "两个人吃晚饭，一菜一汤，家里就剩南瓜、胡萝卜、白菜，不吃辣")
    text, _ = _say(pantry, "pantry")
    assert any("补位菜" in system for system, _, _ in observed)
    names = extract_dish_names(text)
    assert len(names) == 2 and all(name.startswith("【新拟】") for name in names)
    state = pipeline._store.get("pantry")["stack"]
    slot = state["plan_versions"][-1]["slots"][0]
    card = recipe_backend.lookup(slot["recipe_id"])
    assert slot["source"] == "generated" and card.steps
    assert {item.normalized for item in card.ingredients} <= {"南瓜", "胡萝卜", "白菜", "清水"}
    text, intent = _say(_user(pantry, f"我对{card.ingredients[0].name}过敏，继续只用之前那些食材"), "pantry")
    assert intent == "constraint_append"
    assert names[0] not in extract_dish_names(text)
    restored, _ = _say(_user(pantry, "恢复上一版"), "pantry")
    assert extract_dish_names(restored) and names[0] not in extract_dish_names(restored)


def test_acceptance_swap_reject_then_back(live):
    """D1 任务卡 D2 验收，走 answer() 这条真实请求路径。"""
    h = []
    text, intent = _say(_user(h, "两个人吃晚饭"))
    assert intent == "constraint_append"
    assert "为您安排2人的晚餐：\n1. 清蒸鲈鱼\n2. 蒜蓉西兰花\n3. 番茄蛋汤" in text
    assert text.endswith(pipeline.CORRECTION_HINT)

    text, intent = _say(_user(h, "换一道"))
    assert intent == "partial_replace"
    assert "3. 冬瓜排骨汤" in text and "换掉的是「番茄蛋汤」" in text

    text, intent = _say(_user(h, "不要这道"))
    assert "3. 紫菜豆腐汤" in text

    text, intent = _say(_user(h, "算了按刚才那样"))
    assert intent == "rollback"
    assert "已为您调整2人的晚餐：\n1. 清蒸鲈鱼\n2. 蒜蓉西兰花\n3. 冬瓜排骨汤" in text


def test_lost_session_is_rebuilt_from_messages(live):
    """D1 任务卡 D3②：会话丢了（重启、不传 ID）也要从历史消息恢复，过敏不能丢。"""
    h = []
    _say(_user(h, "我对鱼过敏，两个人吃晚饭"))
    online, _ = _say(_user(h, "换一道"))

    live()  # 服务重启，会话存储清空
    h.pop()  # 去掉上一轮回答，把「换一道」那轮重新发一次
    rebuilt, _ = _say(h)
    assert rebuilt == online

    text, _ = _say(_user(h, "不要这道"))
    assert "清蒸鲈鱼" not in text


def test_retry_does_not_apply_same_turn_twice(live):
    h = _user([], "两个人吃晚饭")
    _say(h)
    _user(h, "换一道")
    first = "".join(pipeline.answer(h, "s-1").pieces)
    again = "".join(pipeline.answer(h, "s-1").pieces)
    assert again == first


def test_conflict_is_said_only_in_the_turn_it_appears(live):
    note = "为兼顾不吃辣的一方，整桌不做辣味菜，另附辣椒蘸碟供喜辣者添加"
    h = []
    text, _ = _say(_user(h, "一个人想吃辣，一个人一点辣都不想碰"))
    assert note in text
    text, _ = _say(_user(h, "换一道"))
    assert note not in text


def test_no_candidates_still_answers(live, monkeypatch):
    monkeypatch.setattr(pipeline, "BACKEND", FakeBackend(cards=[]).backend())
    text, _ = _say(_user([], "两个人吃晚饭"))
    assert text.startswith("菜谱库里暂时没有")
    assert text.endswith(pipeline.CORRECTION_HINT)


def test_role_shortage_is_rendered_with_partial_plan(live, monkeypatch):
    from solver.schema import RecipeCard

    cards = [RecipeCard(dish_id="hot-only", name="清炒菜心", role="热菜")]
    monkeypatch.setattr(pipeline, "BACKEND", FakeBackend(cards=cards).backend())
    text, _ = _say(_user([], "两菜一汤"))
    assert "清炒菜心" in text
    assert "缺少热菜1道、汤羹1道" in text
    assert "先提供已满足的部分方案" in text


@pytest.mark.parametrize("rebuilt_id", [False, True])
def test_interleaved_histories_do_not_share_constraints(live, rebuilt_id):
    opening = "两个人吃晚饭"
    a = _user(_user([], opening), "我对鱼过敏")
    b = _user(_user([], opening), "想吃清淡点")
    sid = rebuild_session_id(a) if rebuilt_id else "shared-id"
    assert "清蒸鲈鱼" not in _say(a, sid)[0]
    _say(b, sid)
    assert "清蒸鲈鱼" not in _say(_user(a, "换一道"), sid)[0]
    assert "鱼" in pipeline._store.get(sid)["stack"]["hard"]["allergens"]


def test_matching_history_still_uses_cached_stack(live, monkeypatch):
    h = _user([], "我对鱼过敏，两个人吃晚饭")
    _say(h)

    def no_rebuild(*args, **kwargs):
        pytest.fail("相同历史应该命中缓存")

    monkeypatch.setattr(pipeline.turn, "rebuild", no_rebuild)
    assert "清蒸鲈鱼" not in _say(_user(h, "换一道"))[0]


def test_cache_without_history_fingerprint_is_rebuilt(live):
    h = _user([], "我对鱼过敏，两个人吃晚饭")
    _say(h)
    state = pipeline._store.get("s-1")
    state.pop("history_fingerprint", None)
    # 模拟更新前的缓存，内容属于另一段同轮数的对话。
    state["stack"]["hard"]["allergens"] = []
    pipeline._store.save("s-1", state)
    assert "清蒸鲈鱼" not in _say(_user(h, "换一道"))[0]
    assert "鱼" in pipeline._store.get("s-1")["stack"]["hard"]["allergens"]


# ── 档案字段兼容（2026-11-20）─────────────────────────────────────────────
#
# 组委会答疑里问过「user id 是不是 1–50 的整数」，评测侧可能把档案编号放在
# OpenAI 标准的 user 字段。原来只认 profile_id，实测 user=11 与不传档案结果一致，
# 档案约束静默丢失。


def test_profile_id_prefers_explicit_field():
    from api import pipeline

    assert pipeline.profile_id_of({"profile_id": 3, "user": 11}) == 3
    assert pipeline.profile_id_of({"profile_id": None, "user": 11}) == 11


def test_profile_id_falls_back_to_numeric_user():
    from api import pipeline

    assert pipeline.profile_id_of({"user": 11}) == 11
    assert pipeline.profile_id_of({"user": "11"}) == 11
    assert pipeline.profile_id_of({"user": " 7 "}) == 7


def test_profile_id_ignores_non_profile_user():
    from api import pipeline

    assert pipeline.profile_id_of({"user": "eval-01"}) is None
    assert pipeline.profile_id_of({"user": 0}) is None
    assert pipeline.profile_id_of({"user": 51}) is None
    assert pipeline.profile_id_of({"user": True}) is None  # bool 是 int 子类，必须挡掉
    assert pipeline.profile_id_of({}) is None

@pytest.mark.parametrize("stateless", [False, True])
def test_model_recovers_allergy_the_rules_missed_and_keeps_it_after_rebuild(live, monkeypatch, stateless):
    from gen import understanding

    understanding._classify.cache_clear()
    calls = []

    class Model:
        def complete(self, messages, *, timeout=None, max_tokens=None):
            if "食材的态度" in messages[0]["content"]:
                calls.append(json.loads(messages[1]["content"]))
                return '{"花生": "allergy"}'
            return None

    class Offline:
        def complete(self, messages, *, timeout=None, max_tokens=None):
            return None

    # Baseline: without the model the rules drop the clause and the peanut dish is served.
    monkeypatch.setattr(pipeline, "_model", Offline())
    baseline, _ = _say(_user([], "两个人吃晚饭，七个菜，我家孩子碰不得花生"), "baseline")
    assert "花生炖猪蹄" in baseline

    monkeypatch.setattr(pipeline, "_model", Model())
    history = _user([], "两个人吃晚饭，七个菜，我家孩子碰不得花生")
    text, _ = _say(history)
    assert "花生炖猪蹄" not in text
    assert "花生" in pipeline._store.get("s-1")["stack"]["hard"]["allergens"]
    if stateless:
        live()
    text, _ = _say(_user(history, "再加一个菜"))
    assert "花生炖猪蹄" not in text
    assert "花生" in pipeline._store.get("s-1")["stack"]["hard"]["allergens"]
    # Replaying history reuses the cached answer instead of asking the model again.
    assert len(calls) == 1
    understanding._classify.cache_clear()
