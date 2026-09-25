"""dialog/session.py 单测。只用标准库 + pytest，CI 能直接跑。"""

import json
import sqlite3

import pytest

from dialog.session import DB_PATH_ENV, SessionStore


class FakeClock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "sessions.db"


@pytest.fixture
def clock():
    return FakeClock()


def make_store(db_path, clock, **kwargs):
    return SessionStore(db_path=db_path, clock=clock, **kwargs)


def test_save_then_get(db_path, clock):
    store = make_store(db_path, clock)
    store.save("s1", {"people": 2, "exclusions": ["花生"]})
    assert store.get("s1") == {"people": 2, "exclusions": ["花生"]}


def test_missing_session_returns_none(db_path, clock):
    assert make_store(db_path, clock).get("nope") is None


def test_save_overwrites(db_path, clock):
    store = make_store(db_path, clock)
    store.save("s1", {"v": 1})
    store.save("s1", {"v": 2})
    assert store.get("s1") == {"v": 2}


def test_survives_restart(db_path, clock):
    """模拟服务重启：旧实例关掉，新实例用同一个文件，会话还在。"""
    old = make_store(db_path, clock)
    old.save("s1", {"dish": "咸肉蒸蛋"})
    old.close()

    new = make_store(db_path, clock)
    assert new.get("s1") == {"dish": "咸肉蒸蛋"}


def test_chinese_stored_readable(db_path, clock):
    """落盘的是可读中文而不是 \\uXXXX 转义，出问题时能直接打开文件排查。"""
    make_store(db_path, clock).save("s1", {"dish": "蒸菜卷"})
    raw = sqlite3.connect(db_path).execute("SELECT state FROM sessions").fetchone()[0]
    assert "蒸菜卷" in raw


def test_expires_after_ttl(db_path, clock):
    store = make_store(db_path, clock, ttl_seconds=1800)
    store.save("s1", {"v": 1})

    clock.now += 1800
    assert store.get("s1") == {"v": 1}  # 刚好 30 分钟，还算有效

    clock.now += 1
    assert store.get("s1") is None


def test_expired_session_removed_from_disk(db_path, clock):
    store = make_store(db_path, clock, ttl_seconds=60)
    store.save("s1", {"v": 1})
    clock.now += 61
    assert store.get("s1") is None
    store.close()

    clock.now -= 61  # 即使时间倒回去，过期时已删掉的会话也不会复活
    assert make_store(db_path, clock).get("s1") is None


def test_save_refreshes_ttl(db_path, clock):
    store = make_store(db_path, clock, ttl_seconds=60)
    store.save("s1", {"turn": 1})
    clock.now += 50
    store.save("s1", {"turn": 2})
    clock.now += 50  # 距第一次写入 100 秒，距第二次 50 秒
    assert store.get("s1") == {"turn": 2}


def test_expired_session_after_restart(db_path, clock):
    """服务停了超过 TTL 再启动，旧会话应视为过期。"""
    make_store(db_path, clock, ttl_seconds=60).save("s1", {"v": 1})
    clock.now += 61
    assert make_store(db_path, clock, ttl_seconds=60).get("s1") is None


def test_purge_expired_on_startup(db_path, clock):
    store = make_store(db_path, clock, ttl_seconds=60)
    store.save("old", {"v": 1})
    clock.now += 30
    store.save("fresh", {"v": 2})
    store.close()

    clock.now += 40  # old 已 70 秒，fresh 才 40 秒
    make_store(db_path, clock, ttl_seconds=60)
    rows = sqlite3.connect(db_path).execute("SELECT session_id FROM sessions").fetchall()
    assert rows == [("fresh",)]


def test_lru_evicts_from_memory_but_keeps_on_disk(db_path, clock):
    store = make_store(db_path, clock, max_in_memory=2)
    store.save("a", {"v": "a"})
    store.save("b", {"v": "b"})
    store.save("c", {"v": "c"})  # 内存只装得下 2 个，a 最久没用，被挤出内存

    assert list(store._hot) == ["b", "c"]
    assert store.get("a") == {"v": "a"}  # 从磁盘读回
    assert list(store._hot) == ["c", "a"]  # 读回后 a 变成最近使用，b 被挤出


def test_get_marks_recently_used(db_path, clock):
    store = make_store(db_path, clock, max_in_memory=2)
    store.save("a", {})
    store.save("b", {})
    store.get("a")  # a 刚被用过
    store.save("c", {})
    assert list(store._hot) == ["a", "c"]


def test_returned_state_is_a_copy(db_path, clock):
    """调用方改拿到的 dict，不应影响存储里的内容。"""
    store = make_store(db_path, clock)
    store.save("s1", {"exclusions": ["花生"]})
    state = store.get("s1")
    state["exclusions"].append("虾")
    assert store.get("s1") == {"exclusions": ["花生"]}


def test_saved_state_is_a_copy(db_path, clock):
    store = make_store(db_path, clock)
    state = {"exclusions": ["花生"]}
    store.save("s1", state)
    state["exclusions"].append("虾")
    assert store.get("s1") == {"exclusions": ["花生"]}


def test_delete(db_path, clock):
    store = make_store(db_path, clock)
    store.save("s1", {"v": 1})
    store.delete("s1")
    assert store.get("s1") is None
    store.close()
    assert make_store(db_path, clock).get("s1") is None


def test_unserializable_state_raises(db_path, clock):
    store = make_store(db_path, clock)
    with pytest.raises(TypeError):
        store.save("s1", {"bad": {1, 2}})
    assert store.get("s1") is None


def test_falls_back_to_memory_when_db_unusable(tmp_path, clock):
    """落盘位置不可用时，不抛异常，退化成纯内存存储。"""
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    store = SessionStore(db_path=blocker / "sessions.db", clock=clock)
    store.save("s1", {"v": 1})
    assert store.get("s1") == {"v": 1}


def test_disk_write_error_keeps_memory(db_path, clock):
    """落盘中途出错（比如文件被外部删表），本轮状态仍留在内存里。"""
    store = make_store(db_path, clock)
    store._db.execute("DROP TABLE sessions")
    store.save("s1", {"v": 1})
    assert store.get("s1") == {"v": 1}


def test_db_path_from_env(tmp_path, clock, monkeypatch):
    target = tmp_path / "from_env" / "s.db"
    monkeypatch.setenv(DB_PATH_ENV, str(target))
    SessionStore(clock=clock).save("s1", {"v": 1})
    raw = sqlite3.connect(target).execute("SELECT state FROM sessions").fetchone()[0]
    assert json.loads(raw) == {"v": 1}
