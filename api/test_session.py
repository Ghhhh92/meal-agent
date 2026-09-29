from api.session import (
    SOURCE_BODY,
    SOURCE_HEADER,
    SOURCE_REBUILT,
    SOURCE_USER,
    resolve_session,
)

MSGS = [{"role": "user", "content": "帮我想顿晚饭。"}]


def test_priority_order():
    body = {"session_id": "s-A", "user": "u-C", "messages": MSGS}
    assert resolve_session(body, {"X-Session-Id": "s-B"}) == ("s-A", SOURCE_BODY)

    body = {"user": "u-C", "messages": MSGS}
    assert resolve_session(body, {"X-Session-Id": "s-B"}) == ("s-B", SOURCE_HEADER)

    assert resolve_session(body, {}) == ("u-C", SOURCE_USER)


def test_blank_values_fall_through():
    body = {"session_id": "  ", "user": "", "messages": MSGS}
    sid, source = resolve_session(body, {"X-Session-Id": ""})
    assert source == SOURCE_REBUILT
    assert sid.startswith("rebuilt-")


def test_header_is_case_insensitive():
    body = {"messages": MSGS}
    assert resolve_session(body, {"x-session-id": "s-B"}) == ("s-B", SOURCE_HEADER)


def test_rebuilt_id_stable_across_turns():
    """官方多轮用例不带会话 ID：第 1 轮和第 2 轮必须认成同一段对话。"""
    turn1 = [{"role": "user", "content": "帮我想顿晚饭。"}]
    turn2 = turn1 + [
        {"role": "assistant", "content": "推荐……"},
        {"role": "user", "content": "别做辣的，口味清淡一点。"},
    ]
    sid1, _ = resolve_session({"messages": turn1}, {})
    sid2, _ = resolve_session({"messages": turn2}, {})
    assert sid1 == sid2


def test_rebuilt_id_differs_between_conversations():
    a, _ = resolve_session({"messages": [{"role": "user", "content": "帮我想顿晚饭。"}]}, {})
    b, _ = resolve_session({"messages": [{"role": "user", "content": "给我推荐个早餐吧。"}]}, {})
    assert a != b


def test_content_parts_list_is_read():
    parts = [{"role": "user", "content": [{"type": "text", "text": "帮我想顿晚饭。"}]}]
    plain = [{"role": "user", "content": "帮我想顿晚饭。"}]
    assert resolve_session({"messages": parts}, {}) == resolve_session({"messages": plain}, {})


def test_garbage_messages_do_not_crash():
    for messages in (None, "abc", [1, None, {"role": "user"}]):
        sid, source = resolve_session({"messages": messages}, {})
        assert source == SOURCE_REBUILT
