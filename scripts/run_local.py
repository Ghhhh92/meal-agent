"""Run the web demo and its API together on a loopback address."""

import argparse
import getpass
import os
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import backend, mock_server, pipeline  # noqa: E402
from web.serve import Handler  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--deepseek", action="store_true", help="交互式读取 DeepSeek 密钥")
    parser.add_argument("--recipe-mode", choices=("local", "catalog-only"),
                        default=os.environ.get("MEAL_AGENT_RECIPE_MODE", "local"))
    args = parser.parse_args()
    os.environ["MEAL_AGENT_RECIPE_MODE"] = args.recipe_mode
    if args.deepseek:
        key = os.environ.get("MEAL_AGENT_LLM_API_KEY") or getpass.getpass("DeepSeek API key: ")
        os.environ.update(
            MEAL_AGENT_LLM_BASE_URL="https://api.deepseek.com",
            MEAL_AGENT_LLM_MODEL="deepseek-flash",
            MEAL_AGENT_LLM_API_KEY=key,
        )
    if backend.install() is None:
        return 1
    pipeline.configure_model()
    mock_server.FIRST_TOKEN_MS = mock_server.CHUNK_MS = 0
    with mock_server.MockServer(("127.0.0.1", 0), mock_server.MockHandler) as api:
        Handler.api_port = api.server_port
        with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as web:
            api_thread = Thread(target=api.serve_forever, daemon=True)
            api_thread.start()
            print(f"http://127.0.0.1:{web.server_port}", flush=True)
            try:
                web.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                api.shutdown()
                api_thread.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
