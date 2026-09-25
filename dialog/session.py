"""会话存储：按会话 ID 存取每段对话的状态（约束栈、方案版本等）。

设计见架构文档 §6.2：

    - 内存（热）+ SQLite 落盘（冷）。每轮回答结束调用 save() 写两处；
      get() 先查内存，查不到再去磁盘读（惰性恢复），所以服务重启后会话不丢。
    - TTL 30 分钟：从最后一次 save() 算起，超时视为不存在，调用方走无状态重建。
    - 内存最多放 500 个会话，超出按「最久没用」淘汰（LRU）。
      被淘汰的会话磁盘上还在，下次 get() 会读回来。

状态暂用普通 dict，只要能被 JSON 序列化即可。等 C 冻结 solver/schema.py 后，
由调用方负责 dict 与 Pydantic 模型之间的转换，本模块不用改。

落盘出错（磁盘满、文件被锁等）只记日志不抛异常：契约 §6 要求任何情况都给出回答，
会话存不下最多退化成无状态重建，不能因此让请求失败。

假设单进程部署（uvicorn 单 worker）。多 worker 时各进程内存缓存会不一致，
需要改成只读磁盘或换 Redis，见架构文档 §3.7 并发。
"""

import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 30 * 60
DEFAULT_MAX_IN_MEMORY = 500

# 部署时可用环境变量改落盘位置（比如指向容器挂载的数据卷）。
# 默认放仓库根目录的 sessions.db，已在 .gitignore 里排除。
DB_PATH_ENV = "MEAL_AGENT_SESSION_DB"
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "sessions.db"


class SessionStore:
    def __init__(
        self,
        db_path: str | Path | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_in_memory: int = DEFAULT_MAX_IN_MEMORY,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """db_path 传 None 时读环境变量，再没有就用默认路径。

        clock 只给测试用：传入假时钟就能测 TTL，不用真等 30 分钟。
        """
        self._ttl = ttl_seconds
        self._max = max_in_memory
        self._clock = clock
        self._lock = threading.Lock()
        # 会话 ID -> (状态的 JSON 文本, 最后写入时间)。
        # 存 JSON 文本而不是 dict：每次 get() 解析出一份新 dict，
        # 调用方随便改都不会悄悄改掉存储里的内容。
        self._hot: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._db = self._open_db(db_path)
        self.purge_expired()

    def get(self, session_id: str) -> dict[str, Any] | None:
        """取会话状态。不存在或已过期返回 None。"""
        now = self._clock()
        with self._lock:
            entry = self._hot.get(session_id)
            if entry is None:
                entry = self._load_from_disk(session_id)
                if entry is None:
                    return None
                self._hot[session_id] = entry
            if now - entry[1] > self._ttl:
                self._forget(session_id)
                return None
            self._hot.move_to_end(session_id)
            self._evict_overflow()
            return json.loads(entry[0])

    def save(self, session_id: str, state: dict[str, Any]) -> None:
        """写入会话状态，覆盖旧值，同时刷新 TTL。

        state 不能被 JSON 序列化时直接抛 TypeError：这是调用方的编程错误，
        应该在开发阶段暴露出来，而不是悄悄存丢。
        """
        payload = json.dumps(state, ensure_ascii=False)
        now = self._clock()
        with self._lock:
            self._hot[session_id] = (payload, now)
            self._hot.move_to_end(session_id)
            self._evict_overflow()
            self._write_to_disk(session_id, payload, now)

    def delete(self, session_id: str) -> None:
        with self._lock:
            self._forget(session_id)

    def purge_expired(self) -> int:
        """删除磁盘和内存里所有过期会话，返回删掉的条数。启动时会自动调一次。"""
        cutoff = self._clock() - self._ttl
        with self._lock:
            for sid in [sid for sid, (_, ts) in self._hot.items() if ts < cutoff]:
                del self._hot[sid]
            if self._db is None:
                return 0
            try:
                with self._db:
                    cur = self._db.execute("DELETE FROM sessions WHERE updated_at < ?", (cutoff,))
                return cur.rowcount
            except sqlite3.Error:
                logger.warning("清理过期会话失败", exc_info=True)
                return 0

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    # ── 内部 ─────────────────────────────────────────────────────────────

    def _open_db(self, db_path: str | Path | None) -> sqlite3.Connection | None:
        path = Path(db_path or os.environ.get(DB_PATH_ENV) or DEFAULT_DB_PATH)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # check_same_thread=False：FastAPI 会在线程池里调用，所有访问都已被 self._lock 串行化。
            db = sqlite3.connect(path, check_same_thread=False)
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS sessions ("
                    " session_id TEXT PRIMARY KEY,"
                    " state TEXT NOT NULL,"
                    " updated_at REAL NOT NULL)"
                )
        except (OSError, sqlite3.Error):
            logger.warning("会话落盘文件打不开，只用内存存储：%s", path, exc_info=True)
            return None
        return db

    def _load_from_disk(self, session_id: str) -> tuple[str, float] | None:
        if self._db is None:
            return None
        try:
            row = self._db.execute(
                "SELECT state, updated_at FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        except sqlite3.Error:
            logger.warning("读取会话失败：%s", session_id, exc_info=True)
            return None
        return (row[0], row[1]) if row else None

    def _write_to_disk(self, session_id: str, payload: str, updated_at: float) -> None:
        if self._db is None:
            return
        try:
            with self._db:
                self._db.execute(
                    "INSERT INTO sessions (session_id, state, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT(session_id) DO UPDATE SET"
                    " state = excluded.state, updated_at = excluded.updated_at",
                    (session_id, payload, updated_at),
                )
        except sqlite3.Error:
            logger.warning("会话落盘失败，仅保留在内存：%s", session_id, exc_info=True)

    def _forget(self, session_id: str) -> None:
        self._hot.pop(session_id, None)
        if self._db is None:
            return
        try:
            with self._db:
                self._db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        except sqlite3.Error:
            logger.warning("删除会话失败：%s", session_id, exc_info=True)

    def _evict_overflow(self) -> None:
        # 只从内存淘汰；每次 save() 都已落盘，磁盘上的副本还在。
        while len(self._hot) > self._max:
            self._hot.popitem(last=False)
