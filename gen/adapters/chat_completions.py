"""Server-side client for an OpenAI-compatible Chat Completions endpoint."""

import http.client
import json
import logging
import os
from queue import Empty, Queue
from threading import TIMEOUT_MAX, BoundedSemaphore, Thread
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 64 * 1024
MAX_CONCURRENT_REQUESTS = 4


class ChatCompletions:
    def __init__(self, base_url: str, model: str, api_key: str, timeout: float) -> None:
        try:
            url = urlsplit(base_url)
            port = url.port
        except ValueError:
            raise ValueError("MEAL_AGENT_LLM_BASE_URL 不是有效的 HTTP(S) 地址") from None
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
        ):
            raise ValueError("MEAL_AGENT_LLM_BASE_URL 需为无凭据、无查询参数的 HTTP(S) 地址")
        self._host = url.hostname
        self._port = port
        self._connection = (
            http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        )
        base_path = url.path.rstrip("/")
        self._path = (
            base_path
            if base_path.endswith("/chat/completions")
            else f"{base_path}/chat/completions"
        )
        self._model = model
        self._api_key = api_key
        self._timeout = timeout
        self._slots = BoundedSemaphore(MAX_CONCURRENT_REQUESTS)

    @classmethod
    def from_env(cls) -> "ChatCompletions | None":
        base_url = os.environ.get("MEAL_AGENT_LLM_BASE_URL", "").strip()
        model = os.environ.get("MEAL_AGENT_LLM_MODEL", "").strip()
        if not base_url and not model:
            return None
        if not base_url or not model:
            raise ValueError("请同时配置 MEAL_AGENT_LLM_BASE_URL 和 MEAL_AGENT_LLM_MODEL")
        try:
            timeout = float(os.environ.get("MEAL_AGENT_LLM_TIMEOUT_S", "2.5"))
            if not 0 < timeout < TIMEOUT_MAX:
                raise ValueError
        except ValueError:
            raise ValueError("MEAL_AGENT_LLM_TIMEOUT_S 需为有效的正数") from None
        return cls(base_url, model, os.environ.get("MEAL_AGENT_LLM_API_KEY", "").strip(), timeout)

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        timeout: float | None = None,
        max_tokens: int | None = None,
    ) -> str | None:
        """Execute a single call within the caller's time budget.

        max_tokens defaults to a short selection answer; free-text callers pass a larger cap.
        """
        budget = min(self._timeout, timeout) if timeout is not None else self._timeout
        if not self._slots.acquire(blocking=False):
            log.warning("模型接口并发已满，继续使用规则回复")
            return None
        result: Queue[str | None] = Queue(maxsize=1)

        def request() -> None:
            try:
                result.put(self._request(messages, max_tokens))
            except (
                OSError,
                http.client.HTTPException,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
            ) as exc:
                log.warning("模型接口调用失败（%s），继续使用规则回复", type(exc).__name__)
                result.put(None)
            finally:
                self._slots.release()

        # Limit the caller's wait even during DNS lookup or a slow-trickling response.
        # A timed-out request retains its slot until the worker closes its connection.
        try:
            Thread(target=request, name="meal-agent-llm", daemon=True).start()
        except RuntimeError:
            self._slots.release()
            log.warning("无法启动模型请求，继续使用规则回复")
            return None
        try:
            return result.get(timeout=budget)
        except Empty:
            log.warning("等待模型回复超时，继续使用规则回复")
            return None

    def _request(self, messages: list[dict[str, str]], max_tokens: int | None = None) -> str | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload = {"model": self._model, "messages": messages, "stream": False}
        if self._host == "api.deepseek.com":
            payload.update(thinking={"type": "disabled"}, max_tokens=max_tokens or 24)
        elif max_tokens is not None:
            payload["max_tokens"] = max_tokens
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        connection = self._connection(self._host, self._port, timeout=self._timeout)
        try:
            connection.request("POST", self._path, body=body, headers=headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    log.warning("模型接口返回 HTTP %d，继续使用规则回复", response.status)
                    return None
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ValueError("模型响应过长")
            content = json.loads(raw)["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("模型响应未包含文本")
            return content.strip()
        finally:
            connection.close()
