#!/usr/bin/env python3
"""演示前端的本机服务：托管 web/ 静态页面，并把 API 请求转发给后端。

为什么要转发
    页面和 API 不同源时浏览器会拦跨域请求。这里同源转发 /healthz 与 /v1/*，
    后端（api/app.py 或 api/mock_server.py）一行不用改，也不用开 CORS。

另外提供三个只读接口，给页面补充展示信息（不参与推荐，也不影响评测）：
    GET /web-api/recipes?name=菜名&name=菜名   按菜名查菜谱卡片（食材、步骤、标签）
    GET /web-api/profiles                      50 份健康档案
    GET /web-api/cases                         官方 20 组对话用例（用作快捷提问）

用法（只依赖 Python 标准库）：
    python api/mock_server.py --host 127.0.0.1 --port 8000   # 先起后端
    python web/serve.py                                      # 再起前端，打开 http://127.0.0.1:8080
    python web/serve.py --port 9000 --api http://43.132.213.177:8000
"""

import argparse
import contextlib
import http.client
import json
import logging
import mimetypes
import sys
from functools import cache, lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

WEB_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = WEB_ROOT.parent
CARDS_PATH = PROJECT_ROOT / "data/processed/recipe_cards.json"
PROFILES_PATH = PROJECT_ROOT / "data/raw/profiles_50.json"
CASES_PATH = PROJECT_ROOT / "data/raw/dialogue_cases_20.json"

if __package__ in (None, ""):
    sys.path.insert(0, str(PROJECT_ROOT))

from gen.supplement import recipe_options  # noqa: E402

# 转发给后端的路径前缀；其余 GET 一律按静态文件处理
PROXY_PREFIXES = ("/v1/", "/healthz")
# 转发时透传的请求头 / 响应头（小写比较）
FORWARD_REQUEST_HEADERS = ("content-type", "x-session-id", "accept")
FORWARD_RESPONSE_HEADERS = ("content-type", "x-session-id", "cache-control", "x-accel-buffering")
MAX_BODY_BYTES = 1_000_000
CARD_FIELDS = (
    "dish_id",
    "name",
    "role",
    "meat_veg",
    "temp",
    "cook_method",
    "duration_min",
    "raw_label",
    "allergens",
    "steps",
)

log = logging.getLogger("meal-agent.web")


@lru_cache(maxsize=1)
def recipe_index() -> dict[str, dict]:
    """菜名 → 精简后的菜谱卡片。同名菜只保留第一条。"""
    cards = json.loads(CARDS_PATH.read_text(encoding="utf-8"))
    cards.extend(card.model_dump() for card in recipe_options().values())
    index: dict[str, dict] = {}
    for card in cards:
        name = card.get("name")
        if not name or name in index:
            continue
        slim = {k: card.get(k) for k in CARD_FIELDS}
        slim["ingredients"] = [
            {"name": i.get("name"), "amount": i.get("amount_text") or ""}
            for i in card.get("ingredients") or []
        ]
        index[name] = slim
    return index


@cache
def read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


class Handler(BaseHTTPRequestHandler):
    server_version = "meal-agent-web/1.0"
    api_host = "127.0.0.1"
    api_port = 8000

    # ── 路由 ────────────────────────────────────────────────────────────────

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path.startswith(PROXY_PREFIXES):
            self._proxy("GET")
        elif path.startswith("/web-api/"):
            self._web_api(path)
        else:
            self._static(path)

    def do_POST(self) -> None:
        if urlsplit(self.path).path.startswith(PROXY_PREFIXES):
            self._proxy("POST")
        else:
            self._json(404, {"error": {"message": "未知路径", "code": "NOT_FOUND"}})

    def log_message(self, fmt: str, *args: object) -> None:
        log.info("%s %s", self.address_string(), fmt % args)

    # ── 只读数据接口 ────────────────────────────────────────────────────────

    def _web_api(self, path: str) -> None:
        try:
            if path == "/web-api/recipes":
                names = parse_qs(urlsplit(self.path).query).get("name", [])[:20]
                index = recipe_index()
                self._json(200, {"recipes": {n: index[n] for n in names if n in index}})
            elif path == "/web-api/profiles":
                self._json(200, {"profiles": read_json(PROFILES_PATH)})
            elif path == "/web-api/cases":
                self._json(200, {"cases": read_json(CASES_PATH)})
            else:
                self._json(404, {"error": {"message": "未知路径", "code": "NOT_FOUND"}})
        except (OSError, ValueError) as exc:
            log.exception("读取演示数据失败")
            self._json(
                500, {"error": {"message": f"读取演示数据失败：{exc}", "code": "DATA_ERROR"}}
            )

    # ── 静态文件 ────────────────────────────────────────────────────────────

    def _static(self, path: str) -> None:
        rel = path.lstrip("/") or "index.html"
        target = (WEB_ROOT / rel).resolve()
        # 只允许访问 web/ 目录内的文件，且不暴露本脚本
        if WEB_ROOT not in target.parents or not target.is_file() or target.suffix == ".py":
            self._json(404, {"error": {"message": "未知路径", "code": "NOT_FOUND"}})
            return
        data = target.read_bytes()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ── 转发 ────────────────────────────────────────────────────────────────

    def _proxy(self, method: str) -> None:
        body = None
        if method == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                self._json(413, {"error": {"message": "请求体过大", "code": "TOO_LARGE"}})
                return
            body = self.rfile.read(length)
        headers = {k: v for k, v in self.headers.items() if k.lower() in FORWARD_REQUEST_HEADERS}
        conn = http.client.HTTPConnection(self.api_host, self.api_port, timeout=60)
        try:
            conn.request(method, self.path, body=body, headers=headers)
            resp = conn.getresponse()
        except OSError as exc:
            conn.close()
            self._json(
                502,
                {
                    "error": {
                        "message": f"连不上后端 {self.api_host}:{self.api_port}（{exc}），请先启动 API 服务",
                        "code": "BACKEND_UNREACHABLE",
                    }
                },
            )
            return
        try:
            self.send_response(resp.status)
            for key, value in resp.getheaders():
                if key.lower() in FORWARD_RESPONSE_HEADERS:
                    self.send_header(key, value)
            # 不知道总长度（流式），用关闭连接表示结束
            self.send_header("Connection", "close")
            self.end_headers()
            # read1 有多少给多少，SSE 的每个分块到了就立刻转出去，不攒
            while chunk := resp.read1(8192):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器中途关闭页面
        finally:
            conn.close()
            self.close_connection = True

    def _json(self, status: int, payload: object) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="meal-agent 演示前端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--api", default="http://127.0.0.1:8000", help="后端地址，只支持 http")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    api = urlsplit(args.api)
    if api.scheme != "http" or not api.hostname:
        print(f"--api 需要形如 http://host:port 的地址，收到：{args.api}", file=sys.stderr)
        return 2
    Handler.api_host = api.hostname
    Handler.api_port = api.port or 80

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"前端：http://{args.host}:{args.port}    后端：{args.api}")
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
