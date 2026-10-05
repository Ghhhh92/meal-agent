import json

from api.streaming import (
    DONE,
    MAX_SENTENCE_CHARS,
    SentenceBuffer,
    chunk_base,
    content_chunk,
    role_chunk,
    split_sentences,
    sse,
    stop_chunk,
)


def test_split_on_sentence_ends():
    assert split_sentences("你好。今天吃什么？清淡点！") == ["你好。", "今天吃什么？", "清淡点！"]


def test_consecutive_ends_stay_together():
    """「。\\n」不能把换行单独切成一块空内容。"""
    assert split_sentences("第一句。\n第二句！？好") == ["第一句。\n", "第二句！？", "好"]


def test_split_keeps_text_intact():
    text = "第一句。\n第二句没有句号" + "长" * 100 + "；结尾"
    assert "".join(split_sentences(text)) == text


def test_long_sentence_is_forced_out():
    parts = split_sentences("长" * 100)
    assert all(len(p) <= MAX_SENTENCE_CHARS for p in parts)
    assert len(parts) == 3


def test_buffer_same_result_as_whole_text():
    """一次喂几个字（模拟大模型流式）和一次喂整段，切出来的结果必须一样。"""
    text = "为您安排一顿两人晚餐。主菜是清蒸鲈鱼，配一道时蔬；汤可以选冬瓜汤！"
    buf = SentenceBuffer()
    parts: list[str] = []
    for i in range(0, len(text), 3):
        parts.extend(buf.feed(text[i : i + 3]))
    rest = buf.flush()
    if rest:
        parts.append(rest)
    assert parts == split_sentences(text)


def test_buffer_can_send_completed_sentence_without_waiting_for_next_piece():
    buf = SentenceBuffer()
    assert buf.feed("第一句") == []
    assert buf.flush_complete() == ""
    assert buf.feed("。\n") == []
    assert buf.flush_complete() == "第一句。\n"
    assert buf.feed("后续尚未生成完") == []
    assert buf.flush_complete() == ""
    assert buf.flush() == "后续尚未生成完"


def test_chunk_shapes():
    base = chunk_base("chatcmpl-x", 1, "meal-agent")
    first = role_chunk(base)["choices"][0]["delta"]
    assert first == {"role": "assistant"}  # 首块不带 content（契约 §5.1）
    assert content_chunk(base, "你好")["choices"][0]["delta"] == {"content": "你好"}
    last = stop_chunk(base)["choices"][0]
    assert last["delta"] == {} and last["finish_reason"] == "stop"


def test_sse_format():
    line = sse({"a": "中文"})
    assert line.startswith("data: ") and line.endswith("\n\n")
    assert json.loads(line[len("data: ") :]) == {"a": "中文"}
    assert DONE == "data: [DONE]\n\n"
