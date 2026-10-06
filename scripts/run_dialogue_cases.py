"""把对话用例逐轮喂给 api/pipeline，记录每轮的意图、方案、说明、报错和耗时。

后端和线上一样走 api/backend：B 的检索（retrieval/pool）+ E 的硬约束过滤（verify/）。
每轮另用用例声明的忌口按配料名子串独立复查一遍，不依赖 pipeline 的约束栈，用来发现漏过滤。

    python scripts/run_dialogue_cases.py                  # 官方 20 组 + 自拟用例，三种跑法都跑
    python scripts/run_dialogue_cases.py --cases official --no-stream --no-rebuild

三种跑法：

    stateful  同一个会话 ID 连续调用 pipeline.answer()，走会话存储（线上正常路径）
    rebuild   每轮换一个新会话 ID，迫使 pipeline 从历史消息重放重建，结果应与 stateful 逐轮一致
    stream    起一个本机 uvicorn，走 /v1/chat/completions 的流式接口，测首 Token 和整轮耗时

输出（默认 runs/dialogue_cases/<时间戳>/，runs/ 已在 .gitignore 里）：

    turns.jsonl   每轮一行的完整记录
    summary.md    逐轮表格 + 自动标记出的可疑项，供人工复核
"""

import argparse
import json
import socket
import sys
import tempfile
import threading
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from api import backend, pipeline  # noqa: E402
from dialog import turn  # noqa: E402
from dialog.session import SessionStore  # noqa: E402

CASES_JSON = ROOT / "data" / "raw" / "dialogue_cases_20.json"

FIRST_TOKEN_LIMIT_S = 2.0
TURN_LIMIT_S = 8.0
AVG_LIMIT_S = 6.0

# 官方用例没有标准答案。这里只写「意图应该是什么」，是本脚本作者的判断，供自动比对，不是官方口径。
# 首轮没方案时 clarify 和 constraint_append 都可接受：两者都必须照样出方案。
FIRST_TURN_OK = {"constraint_append", "clarify"}
OFFICIAL_EXPECTED_INTENT: dict[tuple[int, int], set[str]] = {
    (15, 2): {"constraint_append"},
    (16, 2): {"constraint_append"},
    (17, 2): {"constraint_append"},
    (18, 2): {"constraint_append"},
    (19, 2): {"constraint_append"},
    (19, 3): {"constraint_append"},
    (20, 2): {"conflict_resolve"},
    (20, 3): {"constraint_append"},
    (20, 4): {"constraint_append"},
}

# 自拟用例：补官方用例覆盖不到的换菜、否定、回退、轮中声明过敏。
# {dish1} {dish2} 等在运行时替换成上一轮方案里对应位置的菜名。
# avoid：从这一轮起方案里任何一道菜的配料都不能含这些词（独立于 pipeline 的检查）。
EXTRA_CASES: list[dict[str, Any]] = [
    {
        "id": "S1",
        "note": "过敏首轮声明 + 跨轮保持 + 点名换菜",
        "user_messages": ["两个人的晚饭，我对虾过敏", "不吃香菜", "把{dish2}换掉", "口味清淡一点"],
        "expect": [
            "constraint_append",
            "constraint_append",
            "partial_replace",
            "constraint_append",
        ],
        "avoid": {1: ["虾"], 2: ["香菜"]},
    },
    {
        "id": "S2",
        "note": "出方案后才说过敏：已上桌的含过敏原菜必须换掉",
        "user_messages": ["三个人吃午饭", "对了我花生和鸡蛋过敏", "再加一道菜"],
        "expect": ["constraint_append", "constraint_append", "constraint_append"],
        "avoid": {2: ["花生", "鸡蛋", "蛋"]},
    },
    {
        "id": "S3",
        "note": "否定整桌 → 回到第一版；忌辣要一直保持",
        "user_messages": [
            "帮我安排晚饭，不吃辣",
            "这桌都不行，重新来",
            "还是回到第一版吧",
            "换一道",
        ],
        "expect": ["constraint_append", "plan_reject", "rollback", "partial_replace"],
        "avoid": {1: ["辣椒", "花椒", "剁椒"]},
    },
    {
        "id": "S4",
        "note": "指代换菜：「第二道」「那道」",
        "user_messages": ["晚饭三个菜", "第二道不想吃，换一个", "那道菜也不要"],
        "expect": ["constraint_append", "partial_replace", "partial_replace"],
        "avoid": {},
    },
    {
        "id": "S5",
        "note": "点名要换成某道菜",
        "user_messages": ["晚饭两个人", "把{dish1}换成番茄炒蛋"],
        "expect": ["constraint_append", "partial_replace"],
        "avoid": {},
    },
    {
        "id": "S6",
        "note": "没信息量的开场 + 追加条件，不能反问",
        "user_messages": ["你好", "随便吧", "我海鲜过敏"],
        "expect": ["clarify", "constraint_append", "constraint_append"],
        "avoid": {3: ["虾", "蟹", "鱼", "扇贝", "干贝", "鱿鱼"]},
    },
    {
        "id": "S7",
        "note": "人数变化只改份量，不换菜",
        "user_messages": ["晚饭两个人", "改成四个人"],
        "expect": ["constraint_append", "constraint_append"],
        "avoid": {},
        "no_change": {2},
    },
    {
        "id": "S8",
        "note": "长对话：第 1 轮的过敏要在第 7 轮仍生效（超过 6 轮窗口）",
        "user_messages": [
            "我对牛奶过敏，帮我安排晚饭",
            "两个人",
            "清淡一点",
            "换一道",
            "再换一道",
            "加个汤",
            "这桌都不行，重新来",
        ],
        "expect": [
            "constraint_append",
            "constraint_append",
            "constraint_append",
            "partial_replace",
            "partial_replace",
            "constraint_append",
            "plan_reject",
        ],
        "avoid": {1: ["牛奶", "奶油", "黄油", "芝士", "奶酪"]},
    },
    # 官方 20 组里除了「不吃辣」没有忌口，下面补「不吃 X」：走 hard.forbidden_ingredients，
    # 和过敏走的不是同一条判定，要单独测。
    {
        "id": "S9",
        "note": "忌口（不是过敏）：不吃虾，虾仁、小龙虾都不能上",
        "user_messages": ["我不吃虾，三菜一汤", "换一道"],
        "expect": ["constraint_append", "partial_replace"],
        "avoid": {1: ["虾"]},
    },
    {
        "id": "S10",
        "note": "多个忌口跨轮累加：葱、香菜，再加猪肉",
        "user_messages": ["晚饭两个人，不吃葱和香菜", "猪肉也不吃"],
        "expect": ["constraint_append", "constraint_append"],
        # 「洋葱」不是葱，不按子串「葱」查
        "avoid": {
            1: ["大葱", "小葱", "香葱", "葱花", "葱段", "葱末", "葱白", "香菜"],
            2: ["猪肉"],
        },
    },
]


# ── 运行 ────────────────────────────────────────────────────────────────────


class Capture:
    """包住 pipeline.render，拿到每轮的 TurnResult（answer() 只返回文本和意图）。"""

    def __init__(self) -> None:
        self.last: turn.TurnResult | None = None
        self._orig = pipeline.render

    def __enter__(self) -> "Capture":
        def render(result: turn.TurnResult) -> str:
            self.last = result
            return self._orig(result)

        pipeline.render = render
        return self

    def __exit__(self, *exc: Any) -> None:
        pipeline.render = self._orig


def load_cases(which: str) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    if which in ("official", "all"):
        with CASES_JSON.open(encoding="utf-8") as f:
            for c in json.load(f):
                cases.append(
                    {"id": c["id"], "kind": "official", "user_messages": c["user_messages"]}
                )
    if which in ("extra", "all"):
        cases.extend({**c, "kind": "extra"} for c in EXTRA_CASES)
    return cases


def expected_intent(case: dict[str, Any], t: int) -> set[str] | None:
    if case["kind"] == "extra":
        return {case["expect"][t - 1]}
    if t == 1:
        return FIRST_TURN_OK
    return OFFICIAL_EXPECTED_INTENT.get((case["id"], t))


def fill(template: str, dishes: list[str]) -> str:
    out = template
    for i, name in enumerate(dishes, start=1):
        out = out.replace(f"{{dish{i}}}", name)
    return out


def summarize_stack(stack: Any) -> dict[str, Any]:
    if stack is None:
        return {}
    s = stack
    return {
        "turn": s.meta.turn,
        "source_mode": s.meta.source_mode,
        "people": [s.structure.people, s.structure.people_source],
        "meal_slot": s.structure.meal_slot,
        "dish_count": s.structure.dish_count,
        "role_plan": s.structure.role_plan,
        "service_style": s.structure.service_style,
        "formality": s.structure.formality,
        "audience": [m.role for m in s.structure.audience_members],
        "allergens": s.hard.allergens,
        "forbidden_ingredients": s.hard.forbidden_ingredients,
        "forbidden_tags": s.hard.forbidden_tags,
        "clinical": s.hard.clinical,
        "taste": s.soft.taste,
        "cuisine": s.soft.cuisine_pref,
        "efficacy": s.soft.efficacy,
        "texture": s.soft.texture,
        "difficulty": s.soft.difficulty_pref,
        "time": s.time_budget.model_dump(exclude_defaults=True),
        "inventory": s.inventory.model_dump(exclude_defaults=True),
        "shared": s.shared.model_dump(exclude_defaults=True),
        "exclusions": [f"{e.target}({e.scope},{e.reason_code})" for e in s.exclusions],
        "plan_versions": [p.version for p in s.plan_versions],
        "unresolved": {
            k: v.utterance for k, v in s.provenance.items() if k.startswith("unresolved")
        },
    }


def run_pipeline(cases: list[dict[str, Any]], mode: str, run_tag: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with Capture() as cap:
        for case in cases:
            messages: list[dict[str, str]] = []
            prev_slots: list[Any] = []
            avoid_now: list[str] = []
            base_sid = f"{run_tag}-{mode}-{case['id']}"
            for t, template in enumerate(case["user_messages"], start=1):
                text = fill(template, [s.dish_name for s in prev_slots])
                messages.append({"role": "user", "content": text})
                sid = base_sid if mode == "stateful" else f"{base_sid}-t{t}-{uuid.uuid4().hex[:6]}"
                avoid_now += case.get("avoid", {}).get(t, [])
                cap.last = None
                rec: dict[str, Any] = {
                    "mode": mode,
                    "case": case["id"],
                    "kind": case["kind"],
                    "turn": t,
                    "user": text,
                }
                t0 = time.perf_counter()
                try:
                    reply = pipeline.answer(list(messages), sid)
                    reply_text = "".join(str(p) for p in reply.pieces)
                    rec["intent"] = reply.intent
                    rec["error"] = None
                except Exception:
                    reply_text = pipeline.fallback_text()
                    rec["intent"] = None
                    rec["error"] = traceback.format_exc(limit=6)
                rec["elapsed_s"] = round(time.perf_counter() - t0, 4)
                rec["text"] = reply_text
                res = cap.last
                slots = list(res.plan.slots) if res is not None and res.plan is not None else []
                rec["route_rule"] = res.route.rule if res else None
                rec["route_target"] = res.route.target if res else None
                rec["route_replacement"] = res.route.replacement if res else None
                rec["dishes"] = [s.dish_name for s in slots]
                rec["slot_ids"] = [s.slot_id for s in slots]
                rec["servings"] = [s.servings for s in slots]
                rec["changed_slots"] = list(res.changed_slots) if res else []
                rec["notes"] = list(res.notes) if res else []
                rec["conflicts"] = (
                    [
                        f"{c.kind}:{c.resolution_note}"
                        for c in res.stack.conflicts
                        if c.must_surface and c.detected_at_turn == res.stack.meta.turn
                    ]
                    if res
                    else []
                )
                rec["stack"] = summarize_stack(res.stack if res else None)
                # 独立安全检查：不看 pipeline 的约束栈，直接拿用例声明过的忌口查配料
                hits = []
                for s in slots:
                    card = backend.lookup(s.recipe_id)
                    names = [i.name for i in card.ingredients] if card else []
                    bad = sorted({w for w in avoid_now for n in names if w in n})
                    if bad:
                        hits.append(f"{s.dish_name}含{'/'.join(bad)}")
                rec["avoid_checked"] = list(avoid_now)
                rec["avoid_violations"] = hits
                prev_by_id = {s.slot_id: s.dish_name for s in prev_slots}
                rec["dish_diff"] = {
                    "kept": [
                        s.dish_name for s in slots if prev_by_id.get(s.slot_id) == s.dish_name
                    ],
                    "replaced": [
                        f"{prev_by_id[s.slot_id]}→{s.dish_name}"
                        for s in slots
                        if s.slot_id in prev_by_id and prev_by_id[s.slot_id] != s.dish_name
                    ],
                    "added": [s.dish_name for s in slots if s.slot_id not in prev_by_id],
                    "removed": [
                        name
                        for sid_, name in prev_by_id.items()
                        if sid_ not in {s.slot_id for s in slots}
                    ],
                }
                rec["expected_intent"] = sorted(expected_intent(case, t) or [])
                rec["flags"] = flags(rec, case, t, bool(prev_slots))
                records.append(rec)
                messages.append({"role": "assistant", "content": reply_text})
                prev_slots = slots
    return records


def flags(rec: dict[str, Any], case: dict[str, Any], t: int, had_plan: bool) -> list[str]:
    out = []
    if rec["error"]:
        out.append("报错")
    if not rec["dishes"]:
        out.append("无方案")
    body = rec["text"].replace(pipeline.CORRECTION_HINT, "")
    if "？" in body or "?" in body:
        out.append("疑似反问")
    exp = rec["expected_intent"]
    if exp and rec["intent"] not in exp:
        out.append(f"意图不符(期望{'/'.join(exp)})")
    diff = rec["dish_diff"]
    n_changed = len(diff["replaced"]) + len(diff["removed"])
    if had_plan:
        if rec["intent"] == "partial_replace" and n_changed != 1:
            out.append(f"局部替换改了{n_changed}道")
        if (
            rec["intent"] not in ("plan_reject", "rollback")
            and diff["kept"] == []
            and n_changed > 0
        ):
            out.append("非否定却整桌全换")
        if t in case.get("no_change", set()) and n_changed:
            out.append("应不换菜却换了")
    if rec["avoid_violations"]:
        out.append("忌口/过敏违规")
    if rec["elapsed_s"] > TURN_LIMIT_S:
        out.append("单轮超时")
    return out


# ── 流式首 Token ────────────────────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_stream(
    cases: list[dict[str, Any]], pipeline_records: list[dict[str, Any]], run_tag: str
) -> list[dict[str, Any]]:
    import httpx
    import uvicorn

    from api.app import app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(0.05)

    # 每轮用户消息取 stateful 跑出来的实际文本（模板已替换），助手消息用流式返回的文本
    actual = {
        (r["case"], r["turn"]): r["user"] for r in pipeline_records if r["mode"] == "stateful"
    }
    out: list[dict[str, Any]] = []
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    try:
        with httpx.Client(timeout=60) as client:
            for case in cases:
                messages: list[dict[str, str]] = []
                sid = f"{run_tag}-stream-{case['id']}"
                for t in range(1, len(case["user_messages"]) + 1):
                    messages.append({"role": "user", "content": actual[(case["id"], t)]})
                    body = {
                        "model": "meal-agent",
                        "stream": True,
                        "session_id": sid,
                        "messages": messages,
                    }
                    t0 = time.perf_counter()
                    first = None
                    parts: list[str] = []
                    err = None
                    try:
                        with client.stream("POST", url, json=body) as resp:
                            for line in resp.iter_lines():
                                if not line.startswith("data: ") or line == "data: [DONE]":
                                    continue
                                delta = json.loads(line[6:])["choices"][0]["delta"]
                                if delta.get("content"):
                                    if first is None:
                                        first = time.perf_counter() - t0
                                    parts.append(delta["content"])
                    except Exception as exc:
                        err = repr(exc)
                    total = time.perf_counter() - t0
                    text = "".join(parts)
                    out.append(
                        {
                            "mode": "stream",
                            "case": case["id"],
                            "kind": case["kind"],
                            "turn": t,
                            "first_token_s": round(first, 4) if first is not None else None,
                            "elapsed_s": round(total, 4),
                            "error": err,
                            "degraded_text": text.startswith("抱歉，系统刚才处理得有点慢"),
                            "text": text,
                        }
                    )
                    messages.append({"role": "assistant", "content": text})
    finally:
        server.should_exit = True
        th.join(timeout=5)
    return out


# ── 汇总 ────────────────────────────────────────────────────────────────────


def compare_rebuild(records: list[dict[str, Any]]) -> list[str]:
    by = {(r["mode"], r["case"], r["turn"]): r for r in records}
    diffs = []
    for (mode, case, t), r in by.items():
        if mode != "stateful":
            continue
        rb = by.get(("rebuild", case, t))
        if rb is None:
            continue
        if rb["dishes"] != r["dishes"] or rb["intent"] != r["intent"]:
            diffs.append(f"用例{case} 第{t}轮：stateful={r['dishes']} / rebuild={rb['dishes']}")
    return diffs


def perf_stats(rows: list[dict[str, Any]], key: str) -> dict[str, float]:
    vals = sorted(r[key] for r in rows if r.get(key) is not None)
    if not vals:
        return {}
    p = lambda q: vals[min(len(vals) - 1, int(q * len(vals)))]  # noqa: E731
    return {
        "n": len(vals),
        "avg": sum(vals) / len(vals),
        "p50": p(0.5),
        "p95": p(0.95),
        "max": vals[-1],
    }


def write_summary(path: Path, records: list[dict[str, Any]], stream: list[dict[str, Any]]) -> None:
    lines = [f"# 对话用例跑批 {datetime.now():%Y-%m-%d %H:%M}", ""]
    lines.append("后端：api/backend（retrieval/pool 检索 + verify 硬约束过滤，与线上同一条链路）")
    lines.append("")
    st = [r for r in records if r["mode"] == "stateful"]
    lines.append("## 性能")
    lines.append("")
    for label, rows, key in (
        ("pipeline.answer 单轮（stateful）", st, "elapsed_s"),
        (
            "pipeline.answer 单轮（rebuild）",
            [r for r in records if r["mode"] == "rebuild"],
            "elapsed_s",
        ),
        ("流式首 Token", stream, "first_token_s"),
        ("流式整轮", stream, "elapsed_s"),
    ):
        s = perf_stats(rows, key)
        if s:
            lines.append(
                f"- {label}：n={s['n']} avg={s['avg']:.3f}s p50={s['p50']:.3f}s "
                f"p95={s['p95']:.3f}s max={s['max']:.3f}s"
            )
    multi = {}
    for r in stream:
        multi.setdefault(r["case"], []).append(r["elapsed_s"])
    multi_avg = [sum(v) / len(v) for v in multi.values() if len(v) > 1]
    if multi_avg:
        lines.append(
            f"- 多轮用例平均每轮（流式）：最大 {max(multi_avg):.3f}s（阈值 {AVG_LIMIT_S}s）"
        )
    over = [r for r in stream if (r["first_token_s"] or 99) > FIRST_TOKEN_LIMIT_S]
    lines.append(f"- 首 Token 超 {FIRST_TOKEN_LIMIT_S}s：{len(over)} 轮")
    lines.append("")
    diffs = compare_rebuild(records)
    lines.append("## stateful 与 rebuild 不一致")
    lines.append("")
    lines.extend(f"- {d}" for d in diffs) if diffs else lines.append("- 无")
    lines.append("")
    lines.append("## 逐轮（stateful）")
    lines.append("")
    for r in st:
        lines.append(f"### 用例 {r['case']} 第 {r['turn']} 轮：{r['user']}")
        lines.append("")
        lines.append(
            f"- 意图：{r['intent']}（rule={r['route_rule']}, target={r['route_target']}, "
            f"replacement={r['route_replacement']}）期望 {r['expected_intent']}"
        )
        lines.append(f"- 方案：{r['dishes']}  份量 {r['servings']}")
        lines.append(f"- 变化：{r['dish_diff']}")
        if r["notes"]:
            lines.append(f"- notes：{r['notes']}")
        if r["conflicts"]:
            lines.append(f"- 冲突：{r['conflicts']}")
        lines.append(f"- 栈：{json.dumps(r['stack'], ensure_ascii=False)}")
        lines.append(f"- 耗时：{r['elapsed_s']}s")
        if r["error"]:
            lines.append(f"- 报错：\n```\n{r['error']}\n```")
        if r["flags"]:
            lines.append(f"- **标记：{'；'.join(r['flags'])}**")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", choices=["official", "extra", "all"], default="all")
    ap.add_argument("--no-rebuild", action="store_true")
    ap.add_argument("--no-stream", action="store_true")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    out = args.out or ROOT / "runs" / "dialogue_cases" / f"{datetime.now():%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    # 会话存储落到临时目录，不碰仓库根目录的 sessions.db
    tmp = Path(tempfile.mkdtemp(prefix="meal-agent-cases-"))
    pipeline._store = SessionStore(db_path=tmp / "sessions.db")

    t0 = time.perf_counter()
    backend.install()
    print(f"后端就绪：{time.perf_counter() - t0:.2f}s")

    cases = load_cases(args.cases)
    run_tag = uuid.uuid4().hex[:6]
    records = run_pipeline(cases, "stateful", run_tag)
    if not args.no_rebuild:
        records += run_pipeline(cases, "rebuild", run_tag)
    stream = [] if args.no_stream else run_stream(cases, records, run_tag)

    with (out / "turns.jsonl").open("w", encoding="utf-8") as f:
        for r in records + stream:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    write_summary(out / "summary.md", records, stream)
    flagged = [r for r in records if r["mode"] == "stateful" and r["flags"]]
    print(
        f"共 {len(cases)} 组用例，stateful {sum(r['mode'] == 'stateful' for r in records)} 轮，"
        f"自动标记 {len(flagged)} 轮"
    )
    print(f"输出：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
