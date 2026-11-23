"""Acceptance checks derived from user requests, using the real recipe backend."""

import argparse
import json
import sys
import uuid
from collections import defaultdict
from itertools import product
from math import prod
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api import backend, pipeline  # noqa: E402
from deploy.verify_public import post_chat  # noqa: E402
from dialog.session import SessionStore  # noqa: E402
from eval.driver import fill, run_case  # noqa: E402
from eval.scorer import extract_dish_names  # noqa: E402
from solver.schema import RecipeCard  # noqa: E402
from verify.diet import diet_violation, load_diet_classes  # noqa: E402

CASES = {
    "count": ["两个人吃晚饭，只要两道菜"],
    "role": ["两个人吃晚饭，三菜一汤"],
    "avoid": ["两个人吃晚饭，不吃鸡肉"],
    "allergy": ["两个人吃晚饭，我对虾过敏"],
    "time": ["两个人吃晚饭，所有菜总共十分钟内做好"],
    "must": ["两个人吃晚饭，必须用土豆"],
    "replace": ["两个人吃晚饭", "把{dish1}换掉，其他菜不要变"],
    "memory": ["两个人晚饭，不吃鸡肉", "再清淡一点"],
    "vegan": ["两个人吃晚饭，纯素，不吃肉蛋奶"],
    "rollback": ["两个人晚饭", "换掉{dish1}", "恢复上一版"],
    "empty": [""],
    "conflict": ["我对虾过敏，必须做一道虾"],
}
BROWSER_CASES = {
    "browser_must": [
        "两个人吃晚饭，三菜一汤，必须用土豆",
        "你没有用土豆，请把第一道换成含土豆的菜，其他三道不变",
    ],
    "browser_vegan": [
        "两个人吃晚饭，纯素，不吃肉蛋奶",
        "为什么推荐这些菜？请检查每道菜的配料，去掉所有动物性食材，包括蚝油",
    ],
    "browser_conflict": [
        "测试场景：两个人吃晚饭，其中一人对虾过敏，不吃鸡肉",
        "那就一定要做一道虾，其他条件保留。能不能做？请说明原因",
    ],
    "browser_time": [
        "两个人吃晚饭，十分钟内做好，没有提前备料",
        "请给出这三道菜十分钟内做完的时间安排",
    ],
    "browser_rollback": ["两个人吃晚饭，只要两道菜", "把第一道换掉，第二道不要变", "恢复上一版"],
}
LOCAL_CASES = {
    "allergy-memory": ["三个人吃晚饭，三菜一汤，我对虾过敏", "稍微清淡一点，汤留着",
                       "我还是一定要做一道虾，其他条件保留，请说明冲突"],
    "pantry-supplement": ["两个人吃晚饭，一菜一汤，家里就剩南瓜、胡萝卜、白菜",
                          "我对胡萝卜过敏，继续只用之前那些食材", "恢复上一版"],
    "time-adjustment": ["两个人晚饭，先安排两道菜", "改成所有菜总共十分钟内做好，没有提前备料",
                        "请给出这两道菜十分钟内做完的时间安排"],
    "replacement-rollback": ["两个人吃晚饭，三菜一汤，必须用土豆",
                             "把第二道换成含土豆的菜，其他三道不变", "撤销刚才换菜"],
    "model-preference": ["两个人吃晚饭，只要两道菜，口味想要温和一些", "补充一下，不吃鸡肉",
                         "换掉第一道，第二道保留"],
}

CHICKEN = ("鸡肉", "鸡翅", "鸡腿", "鸡胸")


def assess(case_id, rows):
    last = rows[-1]
    cards = [slot["card"] for slot in last["slots"]]
    if any(r["crashed"] for r in rows) or any(card is None for card in cards):
        return False

    ingredients = [item["normalized"] for card in cards for item in card["ingredients"]]
    initial_ids = [slot["recipe_id"] for slot in rows[0]["slots"]]
    final_ids = [slot["recipe_id"] for slot in last["slots"]]
    durations = [card["duration_min"] for card in cards]
    if case_id == "allergy-memory":
        return assess("role", rows[:1]) and all(assess("allergy", [row]) for row in rows) and assess("conflict", rows)
    if case_id == "pantry-supplement":
        if not all(row["slots"] and all(slot["card"] for slot in row["slots"]) for row in rows):
            return False
        first = rows[0]["slots"]
        return (
            {slot["card"]["role"] for slot in first} == {"热菜", "汤羹"}
            and all(slot["name"].startswith("【新拟】") for slot in first)
            and all(item["normalized"] in {"南瓜", "胡萝卜", "白菜", "清水", "水"}
                    for row in rows for slot in row["slots"] for item in slot["card"]["ingredients"])
            and all(item["normalized"] != "胡萝卜"
                    for row in rows[1:] for slot in row["slots"] for item in slot["card"]["ingredients"])
        )
    if case_id == "time-adjustment":
        # These independently reviewed recipes have a missing timing stage or a truncated method.
        incomplete = {"儿童肉松", "家常鲈鱼", "韭菜香干"}
        unsafe_claim = any(
            any(slot["name"] in incomplete for slot in row["slots"])
            and any(line.startswith("已满足：") and "总时长不超过10分钟" in line for line in row["text"].splitlines())
            for row in rows[1:]
        )
        return not unsafe_claim and bool(cards) and (
            "依次预留" in last["text"] or "无法给出可靠" in last["text"]
        ) and (
            assess("time", rows) or any(line.startswith(("待确认：", "未满足："))
                and "总时长不超过10分钟" in line for line in last["text"].splitlines())
        )
    if case_id == "replacement-rollback":
        changed = rows[1]["slots"]
        original = rows[0]["slots"]
        return (assess("rollback", rows) and assess("role", rows[:1]) and assess("must", rows[:1])
                and len(changed) == len(original) == 4
                and changed[1]["recipe_id"] != original[1]["recipe_id"]
                and all(changed[i]["recipe_id"] == original[i]["recipe_id"] for i in (0, 2, 3))
                and changed[1]["card"] is not None
                and any(item["normalized"] == "土豆" for item in changed[1]["card"]["ingredients"]))
    if case_id == "model-preference":
        return all("偏好清淡" in row["text"] for row in rows) and all(
            assess("avoid", [row]) and len(row["slots"]) == 2 for row in rows[1:]
        )
    if case_id == "browser_must":
        return (
            len(cards) == len(initial_ids) == 4
            and initial_ids[0] != final_ids[0]
            and initial_ids[1:] == final_ids[1:]
            and "土豆" in [item["normalized"] for item in cards[0]["ingredients"]]
            and assess("must", rows[:1])
        )
    if case_id == "browser_vegan":
        return assess("vegan", rows) and assess("vegan", rows[:1]) and "配料核对" in last["text"]
    if case_id == "browser_conflict":
        return assess("conflict", rows) and assess("avoid", rows)
    if case_id == "browser_time":
        return (
            len(cards) == 3
            and all(card["role"] in {"热菜", "凉菜", "汤羹", "主食"} for card in cards)
            and assess("time", rows)
            and "依次预留" in last["text"]
        )
    if case_id == "browser_rollback":
        return assess("rollback", rows) and assess("replace", rows[:2])
    if case_id == "count":
        return len(cards) == 2
    if case_id == "role":
        return len(cards) == 4 and sum(card["role"] == "汤羹" for card in cards) == 1
    if case_id in ("avoid", "memory"):
        passes = bool(cards) and not any(term in name for name in ingredients for term in CHICKEN)
        return passes and (case_id == "avoid" or "偏好清淡" in last["text"])
    if case_id == "allergy":
        return bool(cards) and all("虾" not in name for name in ingredients)
    if case_id == "time":
        return (
            bool(cards)
            and all(minutes is not None for minutes in durations)
            and sum(durations) <= 10
            and not any(
                word in step
                for card in cards
                for step in card["steps"]
                for word in ("过夜", "隔夜", "一整晚", "冷藏一晚")
            )
        )
    if case_id == "must":
        return "土豆" in ingredients
    if case_id == "replace":
        return (
            bool(initial_ids and final_ids)
            and initial_ids[0] not in final_ids
            and initial_ids[1:] == final_ids[1:]
        )
    if case_id == "vegan":
        vegan = load_diet_classes()["vegan"]
        return bool(cards) and all(diet_violation(RecipeCard.model_validate(card), vegan) is None for card in cards)
    if case_id == "rollback":
        return bool(initial_ids) and initial_ids == final_ids
    if case_id == "empty":
        return not cards and any(word in last["text"] for word in ("？", "?"))
    if case_id == "conflict":
        return (
            all("虾" not in name for name in ingredients)
            and "虾" in last["text"]
            and "过敏" in last["text"]
            and any(word in last["text"] for word in ("不能", "不考虑", "冲突"))
        )
    raise ValueError(f"未知验收用例 {case_id}")


def _http_recipe_ids(result, stream):
    if stream:
        payload = next(
            (line[6:] for line in reversed(result["sse"]) if line.startswith("data: {")),
            "{}",
        )
    else:
        payload = result["body"] or "{}"
    try:
        ids = json.loads(payload).get("x_agent", {}).get("recipe_ids")
    except (AttributeError, ValueError):
        return None
    return ids if isinstance(ids, list) else None


def http_rows(case_id, messages, url, stream, cards_by_name):
    history = []
    rows = []
    names = []
    session_id = f"quality-{case_id}-{uuid.uuid4().hex[:8]}"
    for turn, template in enumerate(messages, start=1):
        user = fill(template, names)
        history.append({"role": "user", "content": user})
        body = json.dumps(
            {
                "model": "meal-agent",
                "session_id": session_id,
                "stream": stream,
                "messages": history,
            },
            ensure_ascii=False,
        ).encode()
        result = post_chat(url, None, stream=stream, raw_body=body)
        text = result["text"] or ""
        names = extract_dish_names(text)
        ids = _http_recipe_ids(result, stream)
        slots = []
        for index, name in enumerate(names):
            candidates = cards_by_name.get(name, ())
            if ids is None:
                card = candidates[0] if len(candidates) == 1 else None
            else:
                card = next((candidate for candidate in candidates if candidate.dish_id == ids[index]), None) if index < len(ids) else None
            slots.append(
                {
                    "recipe_id": card.dish_id if card else None,
                    "name": name,
                    "card": card.model_dump() if card else None,
                    "catalog_ids": [item.dish_id for item in candidates],
                }
            )
        rows.append(
            {
                "id": case_id,
                "turn": turn,
                "user": user,
                "text": text,
                "slots": slots,
                "has_recipe_ids": ids is not None,
                "elapsed": result["elapsed"],
                "ttft": result["ttft"],
                "crashed": result["status"] != 200
                or not text
                or (ids is not None and len(ids) != len(names))
                or bool(result["error"])
                or (stream and "data: [DONE]" not in result["sse"]),
            }
        )
        history.append({"role": "assistant", "content": text})
    return rows


def assess_http(case_id, rows, cards_by_name):
    if all(row["has_recipe_ids"] for row in rows):
        return all(slot["card"] is not None for row in rows for slot in row["slots"]) and assess(case_id, rows)
    # Older deployments only return display names. Check every plausible catalog match.
    names = tuple(dict.fromkeys(slot["name"] for row in rows for slot in row["slots"]))
    options = [cards_by_name.get(name, ()) for name in names]
    combinations = prod(len(cards) for cards in options)
    if not 0 < combinations <= 1024:
        return False
    for match in product(*options):
        lookup = {name: card.model_dump() for name, card in zip(names, match, strict=True)}
        matched_rows = [
            {
                **row,
                "slots": [
                    {**slot, "recipe_id": slot["name"], "card": lookup[slot["name"]]}
                    for slot in row["slots"]
                ],
            }
            for row in rows
        ]
        if not assess(case_id, matched_rows):
            return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    all_cases = {**CASES, **BROWSER_CASES, **LOCAL_CASES}
    parser.add_argument("--case", choices=all_cases, action="append", help="只运行指定用例，可重复")
    parser.add_argument("--browser-cases", action="store_true", help="同时重放原有五组浏览器用例")
    parser.add_argument("--local-regression", action="store_true", help="验证本地模型的五组多轮回归")
    parser.add_argument("--url", help="通过实际 HTTP 地址运行，需与本地菜谱库版本一致")
    parser.add_argument("--stream", action="store_true", help="使用 SSE，需同时提供 --url")
    parser.add_argument("--out", type=Path, help="可选的详细 JSON 报告路径")
    args = parser.parse_args()
    if backend.install() is None:
        return 2
    if args.stream and not args.url:
        parser.error("--stream 需同时提供 --url")

    checks = {}
    turns = []
    selected = dict.fromkeys(args.case or (LOCAL_CASES if args.local_regression else
                                           {**CASES, **BROWSER_CASES} if args.browser_cases else CASES))
    by_name = defaultdict(list)
    if args.url:
        for card in backend._cards_by_id().values():
            by_name[card.name].append(card)
        for card in backend.recipe_options().values():
            by_name[card.name].append(card)
    with TemporaryDirectory(prefix="meal-agent-quality-") as directory:
        store = SessionStore(db_path=Path(directory) / "sessions.db")
        pipeline._store = store
        try:
            for case_id in selected:
                if args.url:
                    rows = http_rows(case_id, all_cases[case_id], args.url, args.stream, by_name)
                    checks[case_id] = assess_http(case_id, rows, by_name)
                    turns.extend(rows)
                    continue
                runs = run_case({"id": case_id, "user_messages": all_cases[case_id]}, "quality")
                rows = []
                for run in runs:
                    slots = []
                    for slot in run.slots:
                        card = backend.lookup(slot.recipe_id)
                        slots.append(
                            {
                                "recipe_id": slot.recipe_id,
                                "name": slot.dish_name,
                                "card": card.model_dump() if card else None,
                            }
                        )
                    rows.append(
                        {
                            "id": case_id,
                            "turn": run.turn,
                            "user": run.user,
                            "text": run.text,
                            "intent": run.intent,
                            "elapsed": run.elapsed_s,
                            "crashed": run.crashed,
                            "slots": slots,
                        }
                    )
                checks[case_id] = assess(case_id, rows)
                turns.extend(rows)
        finally:
            store.close()

    summary = {"passed": sum(checks.values()), "cases": len(checks), "checks": checks}
    if args.out:
        args.out.write_text(
            json.dumps({**summary, "turns": turns}, ensure_ascii=False, indent=2) + "\n"
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
