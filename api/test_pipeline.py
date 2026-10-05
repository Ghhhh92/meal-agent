"""api/pipeline.py 单测：会话层接进 answer() 之后的多轮行为。不需要 fastapi。

后端用 dialog/test_turn 里的假检索 + 假过滤，真实实现由 B / E 提供。
"""

import pytest

from api import pipeline
from api.session import rebuild_session_id
from dialog.session import SessionStore
from dialog.test_turn import FakeBackend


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


def test_without_backend_keeps_skeleton(monkeypatch):
    monkeypatch.setattr(pipeline, "BACKEND", None)
    text = "".join(pipeline.answer([{"role": "user", "content": "晚饭"}], "s").pieces)
    assert text.startswith("【骨架响应】")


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
