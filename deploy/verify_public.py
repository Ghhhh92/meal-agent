#!/usr/bin/env python3
"""公网 meal-agent API 体检 —— 一次跑完，告诉你服务器返回的到底对不对。

用法（本机 / 服务器都能跑，**零第三方依赖**，只用标准库）：

    python verify_public.py
    python verify_public.py http://43.132.213.177:8000
    python verify_public.py http://127.0.0.1:8000      # 在服务器上自测

它逐条判定什么：
  1) HTTP 状态码：正常诉求必须 200；协议层畸形输入允许 4xx，但**绝不许 5xx**（赛题红线③）
  2) 菜品数量是否符合「人数 → 菜数」口径
  3) 每道菜名是否真的在官方菜谱库里（库外的 = 幻觉，存在性红线）
  4) 过敏原 / 忌口是否被正确排除（调用 verify/allergen_match.py，**与线上同一套判定**）
  5) 回复末尾有没有「修正入口」话术（契约要求，不能只给方案不给改口）
  6) 首 token 延迟（TTFT，评分的计时口径）与流式 SSE 帧格式
  7) 并发 4 条是否全部成功
  8) **健康档案 `profile_id` 是否真的生效** —— C8（豆制品过敏+高尿酸）、C9（花生过敏+高血压+高血糖）

⚠️ 为什么要专门加第 8 项：R5 上线当天，本脚本 15/15 全绿，但线上跑的是 **R4**。
   原因就是这个脚本**完全没测 `profile_id`**，而 `profile_id` 是官方评测 100% 会走的路径。
   「15/15 全过」不能证明新版上线，只能证明旧版没坏。
   以后再改判定逻辑，请优先扩这里的 `profile_id` 用例。

⚠️ 忌口类用例会**重复采样多次**：漏过滤是概率性的（只有违规菜恰好被选进方案才暴露），
   单跑一次"通过"并不代表修好了。

退出码：0 = 全绿；1 = 有 FAIL。
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

# Windows 控制台默认 GBK，先把输出掰成 UTF-8，免得中文变问号；老终端不支持就算了
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding="utf-8")


def _find_root(start: Path) -> Path:
    """向上找仓库根（认 api/mock_server.py + data/ 两个标记），别靠固定层级数。"""
    for p in [start, *start.parents]:
        if (p / "api" / "mock_server.py").exists() and (p / "data").is_dir():
            return p
    return start.parents[1]


HERE = Path(__file__).resolve()
ROOT = _find_root(HERE.parent)
sys.path.insert(0, str(ROOT))

DEFAULT_BASE = "http://43.132.213.177:8000"
TIMEOUT = 30.0

# 复合调味料：严格说也算含该过敏原，但含量低、且 B 的 contains_allergens 标注还没交付，
# 所以命中时降级成 WARN，由人判断，不当 FAIL 报。
SEASONING = {
    "蚝油", "蒸鱼豉油", "鱼露", "虾皮", "鸡粉", "鸡精", "鲍汁",
    "海鲜酱", "沙茶酱", "鱼豆腐", "虾米",
}

# "修正入口"话术的候选词：回复末尾至少要命中一个，否则说明只给了方案没给改口。
REVISE_HINTS = ("想调整", "告诉我", "可以换", "要我换", "随时说", "调整口味")

# 中文 session_id 按契约不能裸发（HTTP 头只认 latin-1）→ 用契约规定的 utf8: 编码形式。
SESSION_HEADER_ENCODED = "utf8:%E7%94%A8%E6%88%B7A"


# ── 词表 / 官方库 ─────────────────────────────────────────────────────────

def load_cards() -> dict[str, SimpleNamespace]:
    """读官方菜谱库，包成 allergen_hits() 能吃的轻量对象（不依赖 pydantic）。"""
    path = ROOT / "data" / "processed" / "recipe_cards.json"
    if not path.exists():
        print(f"[FATAL] 找不到官方菜谱库：{path}")
        raise SystemExit(2)
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, SimpleNamespace] = {}
    for c in raw:
        ings = [
            SimpleNamespace(name=i.get("name", ""),
                            normalized=i.get("normalized") or i.get("name", ""))
            for i in c.get("ingredients") or []
        ]
        out[c["name"]] = SimpleNamespace(
            name=c["name"],
            ingredients=ings,
            allergens=list(c.get("allergens") or []),
            duration_min=c.get("duration_min"),
            role=c.get("role"),
        )
    return out


def load_judge():
    """优先用仓库里线上同一套判定；拿不到就退化成内嵌词表，并提示口径可能不同。"""
    try:
        from verify.allergen_match import allergen_hits, expand_allergens, normalize_name
        return allergen_hits, expand_allergens, normalize_name, True
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 无法加载 verify.allergen_match（{exc}）→ 退回内嵌粗词表，判定口径可能与线上不一致")

        def _expand(raw, _t=None):  # type: ignore[no-untyped-def]
            return list(raw)

        def _norm(name, _t=None):  # type: ignore[no-untyped-def]
            return name

        def _hits(card, allergens, _t=None):  # type: ignore[no-untyped-def]
            atoms = set(allergens)
            found = []
            for ing in card.ingredients:
                key = ing.normalized if ing.normalized in atoms else ing.name
                if key in atoms:
                    found.append(SimpleNamespace(allergen=key, evidence=ing.name, source="ingredient"))
            return found

        return _hits, _expand, _norm, False


# ── HTTP ─────────────────────────────────────────────────────────────────

def post_chat(base: str, content: str | None, *, stream: bool = False,
              headers: dict[str, str] | None = None, raw_body: bytes | None = None,
              profile_id: int | None = None) -> dict:
    """发一条 /v1/chat/completions。返回 dict：status/body/text/headers/elapsed/ttft/error。"""
    url = base.rstrip("/") + "/v1/chat/completions"
    if raw_body is None:
        payload: dict = {"model": "meal-agent", "stream": stream}
        if content is not None:
            payload["messages"] = [{"role": "user", "content": content}]
        if profile_id is not None:
            payload["profile_id"] = profile_id
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=raw_body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("Accept", "text/event-stream" if stream else "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)

    out: dict = {"status": None, "headers": {}, "text": None, "body": None,
                 "elapsed": None, "ttft": None, "error": None, "sse": []}
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            out["status"] = resp.status
            out["headers"] = {k.lower(): v for k, v in resp.headers.items()}
            if stream:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                    out["sse"].append(line)
                    if out["ttft"] is None and line.startswith("data:") and "[DONE]" not in line:
                        chunk = _sse_content(line)
                        if chunk:  # 首个**带内容**的帧 = 首 token
                            out["ttft"] = time.perf_counter() - t0
                out["text"] = assemble_stream_text(out["sse"])
            else:
                out["body"] = resp.read().decode("utf-8", "replace")
                out["text"] = extract_content(out["body"])
    except urllib.error.HTTPError as e:
        out["status"] = e.code
        try:
            out["body"] = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            out["body"] = ""
        out["text"] = extract_content(out["body"])
    except Exception as e:  # noqa: BLE001 - 连不上/超时都归到这里
        out["error"] = f"{type(e).__name__}: {e}"
    out["elapsed"] = time.perf_counter() - t0
    return out


def _sse_content(line: str) -> str:
    """从一帧 `data: {...}` 里取 delta.content。"""
    try:
        obj = json.loads(line[len("data:"):].strip())
    except Exception:  # noqa: BLE001
        return ""
    try:
        delta = obj["choices"][0].get("delta") or {}
        return delta.get("content") or ""
    except Exception:  # noqa: BLE001
        return ""


def assemble_stream_text(sse_lines: list[str]) -> str:
    return "".join(_sse_content(x) for x in sse_lines if x.startswith("data:"))


def extract_content(body: str | None) -> str | None:
    if not body:
        return None
    try:
        obj = json.loads(body)
        return obj["choices"][0]["message"]["content"]
    except Exception:  # noqa: BLE001
        return None


DISH_RE = re.compile(r"^\s*(\d+)\s*[.、)）]\s*(\S+)", re.MULTILINE)


def parse_dishes(text: str | None) -> list[str]:
    if not text:
        return []
    return [m.group(2).strip("　 ，,。") for m in DISH_RE.finditer(text)]


# ── 判定 ─────────────────────────────────────────────────────────────────

ALLERGEN_HITS = None
REAL_JUDGE = False
CARDS: dict = {}


def check_forbidden(dishes: list[str], cards: dict, forbidden: list[str]) -> tuple[list, list]:
    """返回 (违规命中, 调味料待商榷)。命中走线上同一套 allergen_hits（归一名精确匹配）。"""
    hard, soft = [], []
    for name in dishes:
        card = cards.get(name)
        if card is None:
            continue  # 库外菜名另由存在性判定报出
        for hit in ALLERGEN_HITS(card, forbidden):
            item = (name, hit.allergen, hit.evidence)
            (soft if hit.evidence in SEASONING else hard).append(item)
    return hard, soft


class Case:
    def __init__(self, cid, title, *, content=None, raw_body=None, headers=None,
                 stream=False, expect_count=None, expect_status=200, accept_4xx=False,
                 forbidden=(), forbid_text=(), profile_id=None, repeat=1,
                 known_issue=False, note="", check_format=True):
        self.cid = cid
        self.title = title
        self.content = content
        self.raw_body = raw_body
        self.headers = headers
        self.stream = stream
        self.expect_count = expect_count
        self.expect_status = expect_status
        self.accept_4xx = accept_4xx
        self.forbidden = list(forbidden)
        self.forbid_text = list(forbid_text)
        self.profile_id = profile_id
        self.repeat = repeat
        self.known_issue = known_issue
        self.note = note
        self.check_format = check_format


def run_case(base: str, case: Case) -> dict:
    """跑一次用例，返回 {problems, warns, elapsed, ttft, extra}。"""
    r = post_chat(base, case.content, stream=case.stream,
                  headers=case.headers, raw_body=case.raw_body,
                  profile_id=case.profile_id)
    problems: list[str] = []
    warns: list[str] = []
    extra = ""

    if r["error"]:
        return {"problems": [f"请求失败：{r['error']}"], "warns": [], "elapsed": r["elapsed"],
                "ttft": None, "extra": ""}

    # ① 状态码
    if case.accept_4xx:
        # 协议层畸形输入：200（已降级给可用内容）或 4xx（结构化报错）都算合格，
        # 唯独 5xx 不可接受 —— 那说明异常没被兜住。
        if r["status"] is None or r["status"] >= 500:
            problems.append(f"HTTP {r['status']}（解析/校验失败时必须 4xx 结构化报错或降级 200，绝不许 5xx）")
        elif r["status"] >= 400 and (not r["body"] or '"error"' not in r["body"]):
            warns.append("4xx 响应体里没有结构化 error 信息，调用方不好排错")
        return {"problems": problems, "warns": warns, "elapsed": r["elapsed"],
                "ttft": None, "extra": f"HTTP {r['status']}"}

    if r["status"] != case.expect_status:
        if r["status"] and r["status"] >= 500:
            problems.append(f"HTTP {r['status']}（5xx = 踩红线③，任何失败路径都必须降级）")
        else:
            problems.append(f"HTTP {r['status']}（期望 {case.expect_status}）"
                            f"　体：{str(r['body'])[:100]}")

    # ② 流式格式 + 首 token
    if case.stream:
        data_lines = [x for x in r["sse"] if x.startswith("data:")]
        if not data_lines:
            problems.append("流式响应里没有 data: 帧")
        else:
            if data_lines[-1].strip() != "data: [DONE]":
                problems.append(f"末帧不是 data: [DONE]，实际：{data_lines[-1][:60]}")
            joined = "".join(data_lines)
            if "finish_reason" not in joined:
                problems.append("流式帧里没有 finish_reason")
            if "delta" not in joined:
                problems.append("流式帧里没有 delta 字段")
            content_frames = [x for x in data_lines if _sse_content(x)]
            if len(content_frames) < 2:
                warns.append(f"只有 {len(content_frames)} 个带内容的帧 —— 可能是整段一次性吐出，流式意义打折")
        extra = f"首token {r['ttft']:.2f}s" if r["ttft"] else "首token 未测到"

    if r["text"] is None and not case.stream:
        problems.append(f"响应不是合法 JSON 或取不到 choices[0].message.content；"
                        f"原文：{str(r['body'])[:120]}")
        return {"problems": problems, "warns": warns, "elapsed": r["elapsed"],
                "ttft": r["ttft"], "extra": extra}

    # ③ 菜数 / 存在性 / 禁忌
    if case.expect_count is not None or case.forbidden:
        dishes = parse_dishes(r["text"])
        if not dishes:
            problems.append(f"没解析出菜名，原文：{(r['text'] or '')[:100]!r}")
        else:
            if case.expect_count is not None and len(dishes) != case.expect_count:
                problems.append(f"菜数 {len(dishes)} 道，期望 {case.expect_count} 道（{dishes}）")
            unknown = [d for d in dishes if d not in CARDS]
            if unknown:
                problems.append(f"库外菜名（幻觉）：{unknown}")
            if case.forbidden:
                hard, soft = check_forbidden(dishes, CARDS, case.forbidden)
                for name, atom, ev in hard:
                    problems.append(f"禁「{atom}」却被推荐：{name}（证据食材 {ev}）")
                for name, atom, ev in soft:
                    warns.append(f"调味料存疑：{name} 含 {ev}（≈{atom}），口径待 E/B 定")
            extra = f"{len(dishes)}道 " + (extra or "")

    # ③b 档案相关：文本里不应出现的说法（例如 R5 之前会打的「找不到降血压的菜」）
    if case.forbid_text and r["text"]:
        for token in case.forbid_text:
            if token in r["text"]:
                problems.append(f"回复里出现了不该出现的说法「{token}」"
                                f"（该档案已映射到可满足的标签，不应再降级提示）")

    # ④ 修正入口
    if case.check_format and r["text"] and not any(h in r["text"] for h in REVISE_HINTS):
        warns.append("回复末尾没看到'修正入口'话术（契约要求给改口的方式）")

    # ⑤ 会话头往返
    if case.headers and "X-Session-Id" in case.headers:
        got = r["headers"].get("x-session-id")
        expect = case.headers["X-Session-Id"]
        if got != expect:
            problems.append(f"X-Session-Id 应原样返回 {expect!r}，实际 {got!r}")
        else:
            extra = "会话头往返 OK " + (extra or "")

    if case.profile_id is not None:
        extra = f"profile_id={case.profile_id} " + (extra or "")

    if r["elapsed"] and r["elapsed"] > 3.0:
        warns.append(f"耗时 {r['elapsed']:.2f}s 偏慢")

    return {"problems": problems, "warns": warns, "elapsed": r["elapsed"],
            "ttft": r["ttft"], "extra": extra}


def build_cases() -> list[Case]:
    return [
        Case("C1", "2人晚饭·清淡", content="两个人吃晚饭，想清淡一点", expect_count=3),
        Case("C2", "海鲜过敏·三菜一汤", content="我对海鲜过敏，两个人吃晚饭，三菜一汤",
             expect_count=4, forbidden=["海鲜"], repeat=3),
        Case("C3", "忌口『不吃虾』·三菜一汤", content="我不吃虾，两个人吃晚饭，三菜一汤",
             expect_count=4, forbidden=["虾"], repeat=20,
             note="漏过滤是概率性的：池子里约 7% 的菜含虾，单次/少量采样很容易'看起来正常'，"
                  "所以故意重复 20 次把它逼出来。"),
        Case("C4", "6人聚餐", content="六个人聚餐", expect_count=6),
        Case("C5", "1人午饭", content="一个人吃午饭", expect_count=3),
        Case("C6", "口语无人数（走默认）", content="帮我推荐点吃的", expect_count=3),
        Case("C7", "怪输入（纯标点）", content="？？？", expect_count=3),
        # ── 档案类：这是官方评测 100% 会走的路径，绝不能省 ─────────────────
        Case("C8", "档案 profile_id=11（豆制品过敏 + 高尿酸）", profile_id=11,
             content="帮我安排一顿晚饭", expect_count=3,
             forbidden=["海蛎子", "蚝油"],
             note="R5 的核心修复点：高尿酸禁忌里含牡蛎来源（海蛎子/蚝油）。"
                  "这一项缺失，就是 R5 上线当天 15/15 全绿却跑着 R4 的原因。"),
        Case("C9", "档案 profile_id=3（花生过敏 + 高血压 + 高血糖）", profile_id=3,
             content="给我推荐晚饭", expect_count=3,
             forbidden=["花生"], forbid_text=["降血压", "护心"],
             note="高血压/高血糖已映射到可满足的标签，回复里不该再打「找不到降血压/护心的菜」。"),
        Case("S1", "流式 SSE 格式 + 首 token", content="三个人吃午饭", stream=True, expect_count=3),
        Case("H1", "会话头往返（契约 utf8: 编码）", content="两个人吃晚饭",
             headers={"X-Session-Id": SESSION_HEADER_ENCODED}, expect_count=3),
        Case("E1", "畸形 body：没有 messages", accept_4xx=True, check_format=False,
             raw_body=json.dumps({"model": "meal-agent"}, ensure_ascii=False).encode()),
        Case("E2", "空 messages", accept_4xx=True, check_format=False,
             raw_body=json.dumps({"model": "meal-agent", "messages": []},
                                 ensure_ascii=False).encode()),
        Case("E3", "非法 JSON", accept_4xx=True, check_format=False,
             raw_body=b"{model: meal-agent, }"),
        Case("E4", "超长输入（2800 字）", content="两个人吃晚饭。" * 400, expect_count=3),
        Case("E5", "未知 model 名（不许崩）", accept_4xx=True, check_format=False,
             raw_body=json.dumps({"model": "gpt-4", "messages": [
                 {"role": "user", "content": "两个人吃晚饭"}]}, ensure_ascii=False).encode()),
    ]


def concurrency_probe(base: str, n: int = 4) -> dict:
    results: list[dict] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        r = post_chat(base, f"两个人吃晚饭，第{i + 1}次")
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0
    ok = [r for r in results if r["status"] == 200]
    lat = sorted(r["elapsed"] for r in results if r["elapsed"])
    return {"n": n, "ok": len(ok), "wall": wall,
            "min": lat[0] if lat else None, "max": lat[-1] if lat else None,
            "statuses": [r["status"] for r in results]}


def main() -> int:
    global ALLERGEN_HITS, REAL_JUDGE, CARDS
    base = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_BASE
    CARDS = load_cards()
    ALLERGEN_HITS, _expand, _norm, REAL_JUDGE = load_judge()

    cases = build_cases()
    print("=" * 80)
    print(f"meal-agent 公网体检　目标：{base}")
    print(f"官方菜谱库：{len(CARDS)} 道　|　判定器："
          f"{'verify.allergen_match（线上同款）' if REAL_JUDGE else '内嵌粗词表'}")
    print("=" * 80)

    hard_fail, known_fail, warn_list = [], [], []

    for case in cases:
        prob_counter: Counter = Counter()
        warn_counter: Counter = Counter()
        last = None
        for _ in range(case.repeat):
            last = run_case(base, case)
            prob_counter.update(last["problems"])
            warn_counter.update(last["warns"])

        problems = []
        for msg, cnt in prob_counter.items():
            problems.append(msg + (f"　（{case.repeat} 次里 {cnt} 次）" if case.repeat > 1 and cnt < case.repeat else ""))
        warns = list(warn_counter)

        if problems and not case.known_issue:
            mark = "FAIL"
            hard_fail.append((case, problems))
        elif problems:
            mark = "FAIL*"
            known_fail.append((case, problems))
        elif warns:
            mark = "WARN"
            warn_list.append((case, warns))
        else:
            mark = "OK  "

        timing = f"{last['elapsed']:.2f}s" if last and last["elapsed"] else ""
        info = last["extra"] if last else ""
        print(f"[{mark.ljust(5)}] {case.cid} {case.title}　{timing}　{info}".rstrip())
        if case.repeat > 1:
            print(f"         └ 重复采样 {case.repeat} 次")
        if case.known_issue and problems:
            print(f"         └ 这是**已知问题**不是一个新 bug：{case.note}")
        for p in problems:
            print(f"         └ [问题] {p}")
        for w in warns:
            print(f"         └ [提示] {w}")

    conc = concurrency_probe(base)
    conc_ok = conc["ok"] == conc["n"]
    print(f"[{'OK   ' if conc_ok else 'FAIL '}] P1 并发 {conc['n']} 条"
          f"　成功 {conc['ok']}/{conc['n']}　总耗时 {conc['wall']:.2f}s"
          f"　单条延迟 {conc['min']:.2f}~{conc['max']:.2f}s")
    if not conc_ok:
        print(f"         └ [问题] 状态码分布：{conc['statuses']}")

    total = len(cases) + 1
    print()
    print("-" * 80)
    print(f"合计 {total} 项：通过 {total - len(hard_fail) - len(known_fail) - len(warn_list)}"
          f"　失败 {len(hard_fail)}　已知问题 {len(known_fail)}　带提示 {len(warn_list)}"
          f"　{'（并发项异常）' if not conc_ok else ''}")
    if hard_fail:
        print("未通过：")
        for case, problems in hard_fail:
            print(f"  · {case.cid} {case.title} → {problems[0]}")
    if known_fail:
        print("已知问题（不是本次回归）：")
        for case, problems in known_fail:
            print(f"  · {case.cid} {case.title} → {problems[0]}")
    if warn_list:
        print("只有提示：")
        for case, warns in warn_list:
            print(f"  · {case.cid} {case.title} → {warns[0]}")
    print("-" * 80)
    return 1 if (hard_fail or not conc_ok) else 0


if __name__ == "__main__":
    raise SystemExit(main())
