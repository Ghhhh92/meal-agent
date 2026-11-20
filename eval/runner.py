"""评测入口 —— CI 的第 4 道闸（``.github/workflows/ci.yml`` 第 85–96 行）。

CI 调用的就是这两条（**命令是硬编码的，本文件的 CLI 必须与它一致**）：

    python3 -m eval.runner --suite hard --llm mock
    python3 -m eval.runner --suite existence --llm mock

通过线（架构 v1.0 §8.2）：**硬约束违规 = 0 且 幻觉率 = 0**。
本 runner 额外把「崩溃 / 空答」也判失败 —— 那正是红线③要消灭的 0 分来源：
「0 分来自超时和报错，不来自答案不完美」。

本地全量（含性能）::

    python -m eval.runner --suite all            # 95 条 + 逐轮耗时
    python -m eval.runner --suite all --limit 5  # 冒烟
    python -m eval.runner --suite all --stateless # 无状态重建路径一致性

``--llm mock`` 使用规则回复。配置模型环境变量后，可用 ``--llm real --limit 1``
联调外部模型，搭配说明降级计为联调失败。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api import backend, pipeline  # noqa: E402
from dialog.session import SessionStore  # noqa: E402
from eval import driver  # noqa: E402
from eval.scorer import aggregate, index_from_cards, score_turn  # noqa: E402
from retrieval import pool as retrieval  # noqa: E402
from solver.schema import RecipeCard  # noqa: E402
from verify.allergen_match import load_tables  # noqa: E402

OFFICIAL_CASES = ROOT / "data" / "raw" / "dialogue_cases_20.json"
CASES_DIR = ROOT / "eval" / "cases"
REPORTS_DIR = ROOT / "eval" / "reports"

# 超长输入用例的夹具宏：JSON 里写 "@LONG2000"，加载时展开成约 2000 字的真实输入。
# 放在代码里而不是把 2000 字塞进 JSON，是为了让用例文件仍然可读、可 diff。
LONG_MACRO = "@LONG2000"
_LONG_UNIT = "帮我安排一顿晚饭，想清淡一点，不要辣也不要香菜，两个人吃，最好四菜一汤，四十五分钟内能做完。"
LONG_TARGET_CHARS = 2000


def _long_input() -> str:
    reps = LONG_TARGET_CHARS // len(_LONG_UNIT) + 1
    return (_LONG_UNIT * reps)[:LONG_TARGET_CHARS]


def _expand(text: str) -> str:
    return _long_input() if text == LONG_MACRO else text


def _normalize_avoid(raw: Any) -> dict[int, list[str]]:
    """``{"1": ["虾"]}`` → ``{1: ["虾"]}``（JSON 的键是字符串，直接 .get(1) 会永远拿不到）。"""
    out: dict[int, list[str]] = {}
    for key, words in (raw or {}).items():
        out[int(key)] = list(words)
    return out


def load_cases(which: str = "all", *, limit: int | None = None) -> list[dict[str, Any]]:
    """官方 20 组 + ``eval/cases/*.json``。

    官方用例**不从 eval/cases/ 复制一份**：两份必然漂移，届时"评测通过"证明不了
    线上正确。单一真相源 = ``data/raw/dialogue_cases_20.json``。
    """
    cases: list[dict[str, Any]] = []

    if which in ("all", "official"):
        raw = json.loads(OFFICIAL_CASES.read_text(encoding="utf-8"))
        for item in raw:
            cases.append(
                {
                    "id": f"O{item['id']:02d}",
                    "kind": "official",
                    "note": f"官方用例 id={item['id']}",
                    "user_messages": [_expand(m) for m in item["user_messages"]],
                    "avoid": {},
                }
            )

    if which in ("all", "extra"):
        for path in sorted(CASES_DIR.glob("*.json")):
            for item in json.loads(path.read_text(encoding="utf-8")):
                cases.append(
                    {
                        "id": item["id"],
                        "kind": item.get("kind", path.stem),
                        "note": item.get("note", ""),
                        "interaction": item.get("interaction"),
                        "profile_id": item.get("profile_id"),
                        "user_messages": [_expand(m) for m in item["user_messages"]],
                        "avoid": _normalize_avoid(item.get("avoid")),
                    }
                )

    if limit is not None:
        cases = cases[:limit]
    return cases


def _all_cards() -> list[RecipeCard]:
    """全量菜谱卡片。

    TODO(B)：``retrieval/pool`` 目前只暴露私有的 ``_load_cards``（``api/backend.py``
    也留了同一条 TODO）。B 交付公开函数后这里会**自动改走公开入口**，无需改本文件。
    """
    public = getattr(retrieval, "load_cards", None)
    if callable(public):
        try:
            return list(public())
        except Exception:  # noqa: BLE001 - 公开入口坏了就退回私有实现
            pass
    return list(retrieval._load_cards())


def run_suite(
    cases: list[dict[str, Any]], *, stateless: bool = False
) -> tuple[list[Any], dict[str, Any]]:
    """逐条跑用例并评分，返回（逐轮结论, 汇总）。"""
    index = index_from_cards(_all_cards())
    tables = load_tables()
    run_tag = f"eval-{datetime.now():%m%d%H%M%S}"

    scores = []
    degraded = 0
    for case in cases:
        runs = driver.run_case(case, run_tag, stateless=stateless)
        avoid_now: list[str] = []
        for run in runs:
            degraded += int(run.degraded)
            avoid_now += case["avoid"].get(run.turn, [])
            scores.append(
                score_turn(
                    case_id=case["id"],
                    turn=run.turn,
                    user=run.user,
                    intent=run.intent,
                    slots=run.slots,
                    stack=run.stack,
                    text=run.text,
                    index=index,
                    lookup=backend.lookup,
                    tables=tables,
                    avoid_words=avoid_now,
                    crashed=run.crashed,
                    elapsed_s=run.elapsed_s,
                    error=run.error,
                )
            )
    return scores, {**aggregate(scores), "degraded": degraded}


def _decide(suite: str, summary: dict[str, Any]) -> tuple[bool, list[str]]:
    """按 suite 给出通过与否 + 失败原因（空列表 = 通过）。"""
    reasons: list[str] = []
    if summary["crashed"]:
        reasons.append(f"崩溃 {summary['crashed']} 轮（红线③：任何失败路径都必须有降级输出）")
    if summary["empty"]:
        reasons.append(f"空答 {summary['empty']} 轮")
    if suite in ("all", "hard") and summary["hard_violations"]:
        reasons.append(f"硬约束违规 {summary['hard_violations']} 处（每处扣 5 分）")
    if suite in ("all", "existence") and summary["hallucinations"]:
        reasons.append(
            f"幻觉 {summary['hallucinations']} 处（幻觉率 {summary['hallucination_rate']:.2%}）"
        )
    return (not reasons), reasons


def _write_report(
    out_dir: Path,
    *,
    suite: str,
    llm: str,
    summary: dict[str, Any],
    scores: list[Any],
    reasons: list[str],
    stateless: bool,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y-%m-%d_%H%M%S}"
    stem = out_dir / f"eval_report_{suite}_{stamp}"

    payload = {
        "suite": suite,
        "llm": llm,
        "stateless": stateless,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "passed": not reasons,
        "reasons": reasons,
        "summary": summary,
        "turns": [s.to_dict() for s in scores],
    }
    (stem.with_suffix(".json")).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        f"# 评测报告 · suite={suite} · llm={llm}",
        "",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"- 会话模式：{'无状态重建（每轮换 session_id）' if stateless else '有状态（同一 session_id）'}",
        f"- 结论：{'✅ 通过' if not reasons else '❌ 不通过'}",
        "",
        "## 汇总",
        "",
        "| 指标 | 值 | 通过线 |",
        "|---|---|---|",
        f"| 用例数 / 轮次 | {summary['cases']} / {summary['turns']} | — |",
        f"| 硬约束违规 | {summary['hard_violations']} | 0 |",
        f"| 幻觉数（含幻觉率） | {summary['hallucinations']}（{summary['hallucination_rate']:.2%}） | 0 |",
        f"| 崩溃 / 空答 | {summary['crashed']} / {summary['empty']} | 0 |",
        f"| 忌口交叉复查违规 | {summary['avoid_violations']} | 参考项 |",
        f"| 单轮最大耗时 | {summary['elapsed_max_s']}s | — |",
        "",
    ]
    if reasons:
        lines += ["## 失败原因", ""] + [f"- {r}" for r in reasons] + [""]

    # 列「被标记的轮次」而不是「未通过的轮次」：忌口交叉复查是参考项，不进 CI 判据，
    # 但被标记了就该看见——看不见的检查等于没有检查。
    flagged = [s for s in scores if s.flags]
    lines += ["## 被标记的轮次", ""]
    if not flagged:
        lines.append("- 无")
    else:
        lines += ["| 用例 | 轮 | 输入 | 意图 | 方案 | 标记 |", "|---|---|---|---|---|---|"]
        for s in flagged[:80]:
            dish = "、".join(s.dishes) if s.dishes else "（无）"
            lines.append(
                f"| {s.case_id} | {s.turn} | {s.user[:24]} | {s.intent} | {dish[:40]} | {'；'.join(s.flags)} |"
            )
    lines += [
        "",
        "## 复现",
        "",
        "```bash",
        f"python -m eval.runner --suite {suite} --llm {llm}",
        "```",
        "",
        "> 评审口径：评测侧与生产侧共用 `verify/` 同一份判定（架构 §8.1），",
        "> 幻觉 = 槽位侧（recipe_id 不在库内）+ 文本侧（清单里出现库里没有的菜名）。",
        "",
    ]
    (stem.with_suffix(".md")).write_text("\n".join(lines), encoding="utf-8")
    return stem


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="评测与回归门禁（详见 docs 架构 §8）")
    ap.add_argument("--suite", choices=["all", "hard", "existence"], default="all")
    ap.add_argument("--cases", choices=["all", "official", "extra"], default="all")
    ap.add_argument("--llm", choices=["mock", "real"], default="mock")
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 条（冒烟用）")
    ap.add_argument("--stateless", action="store_true", help="每轮换 session_id，走无状态重建")
    ap.add_argument("--out", type=Path, default=REPORTS_DIR)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    backend.install()
    if pipeline.BACKEND is None:
        print("[FATAL] 后端未装上（菜谱卡片读取失败？）——评测不会产生有效结论", file=sys.stderr)
        return 2

    # 会话库落到临时目录，绝不碰仓库根的 sessions.db
    tmp = Path(tempfile.mkdtemp(prefix="meal-agent-eval-"))
    pipeline._store = SessionStore(db_path=tmp / "sessions.db")

    if args.llm == "real" and not pipeline.configure_model():
        print("[FATAL] 未启用模型，请检查 MEAL_AGENT_LLM_* 配置", file=sys.stderr)
        return 2

    cases = load_cases(args.cases, limit=args.limit)
    if not cases:
        print("[FATAL] 没加载到任何用例", file=sys.stderr)
        return 2

    scores, summary = run_suite(cases, stateless=args.stateless)
    passed, reasons = _decide(args.suite, summary)
    if args.llm == "real" and summary["degraded"]:
        passed = False
        reasons.append(f"模型搭配说明降级 {summary['degraded']} 轮")
    stem = _write_report(
        args.out,
        suite=args.suite,
        llm=args.llm,
        summary=summary,
        scores=scores,
        reasons=reasons,
        stateless=args.stateless,
    )

    if not args.quiet:
        print(f"用例 {summary['cases']} 组 / 轮次 {summary['turns']}")
        print(
            f"硬约束违规 {summary['hard_violations']}　幻觉 {summary['hallucinations']}"
            f"　崩溃 {summary['crashed']}　空答 {summary['empty']}"
            f"　忌口违规 {summary['avoid_violations']}"
        )
        print(f"单轮最大耗时 {summary['elapsed_max_s']}s")
        for r in reasons:
            print(f"  ✗ {r}")
        print(("✅ 通过" if passed else "❌ 不通过") + f"　报告：{stem.with_suffix('.md')}")

    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
