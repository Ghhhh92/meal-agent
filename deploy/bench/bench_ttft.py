#!/usr/bin/env python3
"""并发 + 首 Token 压测（A / 性能基线）。

官方计时的口径是 **首 token + 流式最后一段**，所以这里两头都测：
每次请求既记 TTFT（第一个**带内容**的 SSE 帧），也记整轮耗时，最后给 P50/P95。

零第三方依赖（只用标准库），本机 / 服务器都能跑：

    python bench_ttft.py                                   # 默认 https://…:8000，并发 1/4/8
    python bench_ttft.py http://127.0.0.1:8000 --levels 1,4,8,16 --rounds 3
    python bench_ttft.py --content "六个人聚餐" --levels 8

退出码恒为 0 —— 这是基准工具不是门禁；门禁在 eval/runner（CI 第 4 道闸）。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request

with contextlib.suppress(Exception):  # 老终端不支持 reconfigure 就算了
    sys.stdout.reconfigure(encoding="utf-8")

DEFAULT_BASE = "http://43.132.213.177:8000"


def stream_once(base: str, content: str, timeout: float) -> dict:
    """发一条流式请求，返回 {ttft, total, ok, status, frames, error}。"""
    url = base.rstrip("/") + "/v1/chat/completions"
    body = json.dumps(
        {"model": "meal-agent", "stream": True,
         "messages": [{"role": "user", "content": content}]},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("Accept", "text/event-stream")

    out = {"ttft": None, "total": None, "ok": False, "status": None, "frames": 0, "error": None}
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out["status"] = resp.status
            for raw in resp:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line.startswith("data:"):
                    continue
                out["frames"] += 1
                if out["ttft"] is None and "[DONE]" not in line:
                    try:
                        delta = json.loads(line[5:].strip())["choices"][0].get("delta") or {}
                    except Exception:  # noqa: BLE001
                        delta = {}
                    if delta.get("content"):
                        out["ttft"] = time.perf_counter() - t0
            out["ok"] = out["status"] == 200
    except urllib.error.HTTPError as e:
        out["status"] = e.code
        out["error"] = f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
    out["total"] = time.perf_counter() - t0
    return out


def pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))]


def run_level(base: str, level: int, rounds: int, content: str, timeout: float) -> dict:
    """按并发 level 打 rounds 轮，每轮 level 条并发请求。"""
    results: list[dict] = []
    lock = threading.Lock()
    for _ in range(rounds):
        batch: list[dict] = []

        def worker(sink: list[dict] = batch) -> None:
            # sink 用默认参数绑定当轮的 batch：闭包直接引用循环变量会被下一轮覆盖（ruff B023）
            r = stream_once(base, content, timeout)
            with lock:
                sink.append(r)

        threads = [threading.Thread(target=worker) for _ in range(level)]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wall = time.perf_counter() - t0
        for r in batch:
            r["wall"] = wall
        results.extend(batch)

    ok = [r for r in results if r["ok"]]
    ttfts = [r["ttft"] for r in ok if r["ttft"] is not None]
    totals = [r["total"] for r in ok if r["total"] is not None]
    return {
        "level": level,
        "n": len(results),
        "ok": len(ok),
        "ttft_p50": pct(ttfts, 0.50),
        "ttft_p95": pct(ttfts, 0.95),
        "ttft_max": max(ttfts) if ttfts else float("nan"),
        "total_p50": pct(totals, 0.50),
        "total_p95": pct(totals, 0.95),
        "total_avg": statistics.fmean(totals) if totals else float("nan"),
        "errors": [r["error"] for r in results if r["error"]][:3],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="meal-agent 并发 / 首 token 压测")
    ap.add_argument("base", nargs="?", default=DEFAULT_BASE)
    ap.add_argument("--levels", default="1,4,8", help="并发档位，逗号分隔（默认 1,4,8）")
    ap.add_argument("--rounds", type=int, default=2, help="每档跑几轮（默认 2）")
    ap.add_argument("--content", default="两个人吃晚饭，想清淡一点")
    ap.add_argument("--timeout", type=float, default=60.0)
    args = ap.parse_args(argv)

    levels = [int(x) for x in args.levels.split(",") if x.strip()]

    print("=" * 84)
    print(f"meal-agent 压测　目标：{args.base}　输入：「{args.content}」")
    print(f"首 token 预算 2.0s（评分口径）；每档 {args.rounds} 轮 × 并发数")
    print("=" * 84)
    print(f"{'并发':>4} {'成功':>7} {'TTFT p50':>10} {'TTFT p95':>10} {'TTFT max':>10}"
          f" {'整轮 p50':>10} {'整轮 p95':>10} {'整轮 avg':>10}")

    worst_p95 = 0.0
    for level in levels:
        r = run_level(args.base, level, args.rounds, args.content, args.timeout)
        worst_p95 = max(worst_p95, r["ttft_p95"] if r["ttft_p95"] == r["ttft_p95"] else 0.0)
        print(f"{r['level']:>4} {r['ok']:>3}/{r['n']:<3} {r['ttft_p50']:>9.3f}s"
              f" {r['ttft_p95']:>9.3f}s {r['ttft_max']:>9.3f}s"
              f" {r['total_p50']:>9.3f}s {r['total_p95']:>9.3f}s {r['total_avg']:>9.3f}s")
        for e in r["errors"]:
            print(f"     └ 失败样例：{e}")

    print("-" * 84)
    verdict = "✅ 在预算内" if worst_p95 < 2.0 else "⚠️ 超出 2.0s 首 token 预算"
    print(f"最差档 TTFT p95 = {worst_p95:.3f}s　{verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
