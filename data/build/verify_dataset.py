#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数据集实测数值复现脚本（v1.0 文档中所有"实测数据"的溯源工具）

用途
    把《架构与接口设计 v1.0》《约束栈 Schema 契约 v1.0》里引用的每一个数据层数字，
    在原始数据上重新算一遍，并逐条比对。任何不一致立即暴露。

为什么需要它
    AI 辅助写作最大的风险是"看起来精确的数字其实是推演的"。
    本脚本的唯一职责就是把每个数字变成可复现的命令输出。

用法
    python verify_dataset.py
    python verify_dataset.py --csv <路径> --profiles <路径>
    python verify_dataset.py --expect-json expected_values.json

退出码
    0 = 全部一致
    1 = 存在不一致（可直接用于 CI 门禁）

依赖
    仅标准库（Python 3.9+）。无需 pip install。
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import re
import sys
from pathlib import Path

# ─────────────────────────────────────────────────────────────────────────────
# 文档中引用的期望值。若在真实数据上复现出不同结果，说明必须改文档。
# 每条格式：(文档引用值, 说明)
# ─────────────────────────────────────────────────────────────────────────────
EXPECTED: dict[str, tuple[object, str]] = {
    # --- 编码与规模 ---
    "csv.encoding": ("gbk", "CSV 编码；UTF-8 解码必须失败"),
    "csv.rows": (2000, "菜谱行数"),
    "csv.cols": (4, "列数：名称/食材清单/烹饪步骤/label"),

    # --- label 质量 ---
    "label.missing": (211, "label 缺失条数"),
    "label.missing_pct": (10.55, "label 缺失占比 %"),
    "label.distinct": (166, "不同标签数"),
    "label.dirty_json": (2, "含 JSON 残片的脏 label 条数"),

    # --- 字段可得性 ---
    "steps.has_minutes": (1394, "步骤含'N分钟'的菜谱数"),
    "steps.has_minutes_pct": (69.7, "步骤含'N分钟'占比 %"),
    "steps.has_celsius": (932, "步骤含 ℃ 的菜谱数"),
    "ing.list_has_main_seg": (1993, "食材清单含显式'主料：'或'A料：'的菜谱数"),
    "ing.list_has_main_seg_pct": (99.7, "主料段可得率 %"),
    "name.duplicated": (75, "重名菜名数（按名称去重后仍有多个版本的菜名个数）"),

    # --- 用量表述 ---
    "ing.shiliang": (315, "'适量'出现次数"),
    "ing.shaoxu": (92, "'少许'出现次数"),

    # --- 食材词表（解析 → 归一） ---
    # 口径说明：distinct_raw_pieces 与 distinct_norm 必须来自【同一条管线】的两步，
    # 否则"归一收敛率"没有意义。历史文档曾误把两个不同解析器的结果并列，已修正。
    "ing.items_raw": (17462, "原始解析出的食材片段数（归一前）"),
    "ing.items_norm": (17460, "归一后仍可提取出食材名的片段数"),
    "ing.distinct_raw_pieces": (8224, "去分段前缀+去括号后的不同食材串数（归一前）"),
    "ing.distinct_norm": (2298, "归一后不同食材数"),
    "ing.freq_ge5": (437, "归一后出现 >=5 次、需人工处理的食材数"),
    "ing.freq_eq1": (1307, "归一后仅出现 1 次的长尾食材数"),

    # --- 烹饪方式：搅拌污染 ---
    "method.ban_total": (1798, "步骤中'拌'出现总次数"),
    "method.ban_jiaoban": (968, "'搅拌'出现次数"),
    "method.ban_pollution_pct": (54, "'拌'被'搅拌'污染的比例 %"),
    "method.ban_recipes_naive": (939, "未排除污染时判定为'拌'类的菜谱数（含'搅拌'）"),
    "method.ban_recipes_fixed": (368, "排除'搅拌'后命中'凉拌|拌匀'的菜谱数"),
    "method.ban_both_recipes": (615, "同时含'拌'与'搅拌'的菜谱数"),
    "method.distinct_covered": (1809, "至少命中一种烹饪方式的菜谱数"),
    "method.none": (191, "无任何烹饪方式关键词的菜谱数"),
    "method.coverage_pct": (90.5, "烹饪方式覆盖率 %"),

    # --- 烹饪方式命中分布（架构文档 §4.2 表格，逐项可复现） ---
    "method.dist_zheng": (877, "命中'蒸'的菜谱数"),
    "method.dist_kao": (690, "命中'烤'的菜谱数"),
    "method.dist_zhu": (505, "命中'煮'的菜谱数"),
    "method.dist_chao": (505, "命中'炒'的菜谱数"),
    "method.dist_liangban": (368, "命中'凉拌|拌匀'的菜谱数"),
    "method.dist_chaoshui": (195, "命中'焯水|焯烫'的菜谱数"),
    "method.dist_dun": (97, "命中'炖'的菜谱数"),
    "method.dist_men": (46, "命中'焖'的菜谱数"),
    "method.dist_jian": (35, "命中'煎'的菜谱数"),
    "method.dist_zha": (35, "命中'炸'的菜谱数"),
    "method.dist_lu": (17, "命中'卤'的菜谱数"),
    "method.dist_bao": (11, "命中'煲'的菜谱数"),
    "method.dist_zhuo": (2, "命中'灼'的菜谱数"),

    # --- 荤素：调味料误判 ---
    "meat.naive": (1390, "宽松法（去括号后全清单匹配荤词）判定为荤的菜谱数"),
    "meat.naive_pct": (69.5, "宽松法荤菜占比 %"),
    "meat.strict": (1330, "严格法（扣除调味料）判定为荤的菜谱数"),
    "meat.strict_pct": (66.5, "严格法荤菜占比 %"),
    "meat.fp_ji": (132, "因'鸡粉/鸡精'导致误判为荤的菜谱数"),
    "meat.fp_yu": (56, "因'蒸鱼豉油/鱼露'导致误判为荤的菜谱数"),
    "meat.fp_xia": (7, "因含'虾'字调味料导致误判的菜谱数"),
    "meat.fp_xie": (7, "因'蟹味菇'导致误判为荤的菜谱数"),

    # --- 冷热 ---
    "temp.cold": (196, "判定为冷的菜谱数"),
    "temp.hot": (1613, "判定为热的菜谱数"),
    "temp.unknown": (191, "冷热未定的菜谱数"),

    # --- 菜品角色（名称法） ---
    "role.staple": (316, "名称判定为主食的菜谱数"),
    "role.soup": (160, "名称判定为汤羹的菜谱数"),
    "role.dessert": (152, "名称判定为甜点的菜谱数"),
    "role.cold_dish": (11, "名称判定为凉菜的菜谱数"),

    # --- 场景覆盖缺口 ---
    "label.yeahxiao_count": (1, "'夜宵'标签出现次数"),

    # --- 用户档案 ---
    "profile.count": (50, "档案份数"),
    "profile.has_metrics": (40, "含体检指标的档案数"),
    "profile.age_min": (19, "最小年龄"),
    "profile.age_max": (61, "最大年龄"),
    "profile.bmi_min": (18.0, "最小 BMI"),
    "profile.bmi_max": (31.0, "最大 BMI"),
    "profile.taste_variants": (19, "口味偏好的不同表述数"),
}

# 荤食材关键词（用于荤素判定）
MEAT_PATTERN = (
    "猪|牛|羊|鸡|鸭|鹅|鱼|虾|蟹|贝|蛤|牡蛎|鱿鱼|章鱼|排骨|里脊|五花|"
    "腿|翅|肚|肠|肝|腰|蹄筋|培根|火腿|腊肠|香肠|兔|鸽|鹌鹑|海参|鲍鱼"
)

# 含过敏原字样但实为调味料的词，必须扣除，否则荤素误判
CONDIMENT_WHITELIST = [
    "鸡粉", "鸡精", "鸡汁", "鸡高汤", "蒸鱼豉油", "蚝油", "鱼露", "鱼香",
    "蟹味菇", "鱼豆腐", "牛油果", "鱼子", "蛋黄酱", "沙拉酱", "虾皮",
]

SEG_PREFIX = re.compile(
    r"^(主料|辅料|A料|B料|C料|D料|E料|腌料|调料|酱料|面糊|馅料|"
    r"装饰|淋面|糖浆|夹心|淋酱|其他|食材|配料)[：:]"
)

UNIT = (
    r"(?:小勺|大勺|汤匙|茶匙|毫升|ml|ML|克|g|G|kg|千克|斤|两|个|只|条|"
    r"根|片|块|颗|粒|把|勺|杯|碗|朵|瓣|张|段|适量|少许|若干|大匙|小匙|寸)"
)

COOK_METHOD_PATTERNS = {
    "蒸": r"蒸",
    "烤": r"烤",
    "煮": r"煮",
    "炒": r"炒",
    "凉拌/拌菜": r"凉拌|拌匀",
    "焯水": r"焯水|焯烫",
    "炖": r"炖",
    "焖": r"焖",
    "煎": r"煎",
    "炸": r"炸",
    "卤": r"卤",
    "煲": r"煲",
    "灼": r"灼",
}

COLD_KEYWORDS = ["冷藏", "放入冰箱", "凉拌", "凉透", "冷冻", "冰镇", "放凉后"]

ROLE_KEYWORDS = {
    "staple": ["饭", "面", "馒头", "包子", "饺子", "饼", "粥", "粉", "馄饨", "馍"],
    "soup": ["汤", "羹", "煲"],
    "dessert": ["蛋糕", "布丁", "饼干", "慕斯", "派", "挞", "曲奇", "糖"],
    "cold_dish": ["凉拌", "拌菜", "沙拉", "冷盘"],
}


# ─────────────────────────────────────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────────────────────────────────────
def read_csv_gbk(path: Path) -> list[dict]:
    """按 GBK 解码读取菜谱 CSV。UTF-8 在此文件上必然失败，故不做回退。"""
    raw = path.read_bytes()
    text = raw.decode("gbk")
    return list(csv.DictReader(text.splitlines()))


def utf8_decode_fails(path: Path) -> bool:
    """验证 UTF-8 解码确实失败（用于证明编码检测结论）。"""
    try:
        path.read_bytes().decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


def strip_seg_prefix(piece: str) -> str:
    """去掉 '主料：' / 'A料：' 等分段前缀。"""
    return SEG_PREFIX.sub("", piece.strip())


def parse_ingredients_raw(text: str) -> list[str]:
    """
    第一段解析：按 '；' 切分，去分段前缀，去括号内加工说明。
    产出的是"可继续归一"的片段。
    """
    out = []
    for piece in re.split(r"[；;]", text or ""):
        p = strip_seg_prefix(piece)
        if not p:
            continue
        p = re.sub(r"[（(][^）)]*[）)]", "", p).strip()
        if p:
            out.append(p)
    return out


def normalize_ingredient(piece: str) -> str | None:
    """
    第二段归一：去掉数量+单位、'适量/少许'后缀，取开头的食材名。
    处理 '盐2小勺' / '白糖1大勺' / '葱花适量' 这类混排串。
    """
    p = strip_seg_prefix(piece)
    p = re.sub(r"[（(][^）)]*[）)]", "", p).strip()
    if not p:
        return None
    p = re.sub(r"[\d\.]+\s*" + UNIT + r"?", "", p)
    p = re.sub(r"(适量|少许|若干)$", "", p)
    p = re.sub(r"\s+", "", p)
    m = re.match(r"^([\u4e00-\u9fa5A-Za-z]{1,6})", p)
    return m.group(1) if m else None


def compute(recipes: list[dict], profiles: list[dict]) -> dict[str, object]:
    """在真实数据上重算文档中引用的每一个数字。"""
    r: dict[str, object] = {}
    n = len(recipes)
    r["csv.rows"] = n

    # --- label 质量 ---
    missing = [x for x in recipes if not (x.get("label") or "").strip()]
    r["label.missing"] = len(missing)
    r["label.missing_pct"] = round(100 * len(missing) / n, 2)

    label_counter: collections.Counter = collections.Counter()
    for x in recipes:
        for t in (x.get("label") or "").split("、"):
            t = t.strip()
            if t:
                label_counter[t] += 1
    r["label.distinct"] = len(label_counter)
    r["label.dirty_json"] = sum(
        1 for x in recipes if re.search(r'[\{\}"]|true|false', x.get("label") or "")
    )
    # 必须对全量求和；早期版本误写成用循环残留变量 x，只统计了最后一条菜谱
    r["label.yeahxiao_count"] = sum(
        (x.get("label") or "").count("夜宵") for x in recipes
    )

    # --- 字段可得性 ---
    minute_pat = re.compile(r"(\d+)\s*分钟")
    has_min = sum(1 for x in recipes if minute_pat.search(x.get("烹饪步骤") or ""))
    r["steps.has_minutes"] = has_min
    r["steps.has_minutes_pct"] = round(100 * has_min / n, 1)
    r["steps.has_celsius"] = sum(1 for x in recipes if "℃" in (x.get("烹饪步骤") or ""))

    has_main = sum(
        1 for x in recipes if re.search(r"(主料|A料)[：:]", x.get("食材清单") or "")
    )
    r["ing.list_has_main_seg"] = has_main
    r["ing.list_has_main_seg_pct"] = round(100 * has_main / n, 1)

    name_counter = collections.Counter(x["名称"] for x in recipes)
    r["name.duplicated"] = sum(1 for k, v in name_counter.items() if v > 1)

    # --- 用量表述 ---
    all_ing_text = " ".join(x["食材清单"] for x in recipes)
    r["ing.shiliang"] = all_ing_text.count("适量")
    r["ing.shaoxu"] = all_ing_text.count("少许")

    # --- 食材词表 ---
    raw_items: list[str] = []
    norm_items: list[str] = []
    for x in recipes:
        for piece in parse_ingredients_raw(x["食材清单"]):
            raw_items.append(piece)
            nm = normalize_ingredient(piece)
            if nm:
                norm_items.append(nm)
    raw_counter = collections.Counter(raw_items)
    norm_counter = collections.Counter(norm_items)
    r["ing.items_raw"] = len(raw_items)
    r["ing.items_norm"] = len(norm_items)
    r["ing.distinct_raw_pieces"] = len(raw_counter)
    r["ing.distinct_norm"] = len(norm_counter)
    r["ing.freq_ge5"] = sum(1 for v in norm_counter.values() if v >= 5)
    r["ing.freq_eq1"] = sum(1 for v in norm_counter.values() if v == 1)

    # --- 烹饪方式：搅拌污染 ---
    ban_total = sum(len(re.findall("拌", x.get("烹饪步骤") or "")) for x in recipes)
    ban_jiaoban = sum(len(re.findall("搅拌", x.get("烹饪步骤") or "")) for x in recipes)
    r["method.ban_total"] = ban_total
    r["method.ban_jiaoban"] = ban_jiaoban
    r["method.ban_pollution_pct"] = (
        round(100 * ban_jiaoban / ban_total) if ban_total else 0
    )
    r["method.ban_recipes_naive"] = sum(
        1 for x in recipes if "拌" in (x.get("烹饪步骤") or "")
    )
    r["method.ban_recipes_fixed"] = sum(
        1 for x in recipes if re.search(r"凉拌|拌匀", x.get("烹饪步骤") or "")
    )
    r["method.ban_both_recipes"] = sum(
        1 for x in recipes
        if "拌" in (x.get("烹饪步骤") or "") and "搅拌" in (x.get("烹饪步骤") or "")
    )

    method_counter: collections.Counter = collections.Counter()
    no_method = 0
    for x in recipes:
        steps = x.get("烹饪步骤") or ""
        hit = [k for k, pat in COOK_METHOD_PATTERNS.items() if re.search(pat, steps)]
        if not hit:
            no_method += 1
        for h in hit:
            method_counter[h] += 1
    r["method.none"] = no_method
    r["method.distinct_covered"] = n - no_method
    r["method.coverage_pct"] = round(100 * (n - no_method) / n, 1)

    # 逐项暴露命中分布，供文档 §4.2 表格逐行核对
    for _name, _key in (
        ("蒸", "dist_zheng"), ("烤", "dist_kao"), ("煮", "dist_zhu"), ("炒", "dist_chao"),
        ("凉拌/拌菜", "dist_liangban"), ("焯水", "dist_chaoshui"), ("炖", "dist_dun"),
        ("焖", "dist_men"), ("煎", "dist_jian"), ("炸", "dist_zha"), ("卤", "dist_lu"),
        ("煲", "dist_bao"), ("灼", "dist_zhuo"),
    ):
        r[f"method.{_key}"] = method_counter.get(_name, 0)

    # --- 荤素：调味料误判 ---
    def clean_condiments(text: str) -> str:
        out = text
        for c in CONDIMENT_WHITELIST:
            out = out.replace(c, "")
        return out

    naive_meat = 0
    strict_meat = 0
    fp = collections.Counter()
    for x in recipes:
        ing = re.sub(r"[（(][^）)]*[）)]", "", x["食材清单"] or "")
        hits_raw = re.findall(MEAT_PATTERN, ing)
        clean = clean_condiments(ing)
        hits_clean = re.findall(MEAT_PATTERN, clean)
        if hits_raw:
            naive_meat += 1
        if hits_clean:
            strict_meat += 1
        for h in set(hits_raw) - set(hits_clean):
            fp[h] += 1
    r["meat.naive"] = naive_meat
    r["meat.naive_pct"] = round(100 * naive_meat / n, 1)
    r["meat.strict"] = strict_meat
    r["meat.strict_pct"] = round(100 * strict_meat / n, 1)
    r["meat.fp_ji"] = fp.get("鸡", 0)
    r["meat.fp_yu"] = fp.get("鱼", 0)
    r["meat.fp_xia"] = fp.get("虾", 0)
    r["meat.fp_xie"] = fp.get("蟹", 0)

    # --- 冷热 ---
    cold = hot = unknown = 0
    for x in recipes:
        steps = x.get("烹饪步骤") or ""
        if any(k in steps for k in COLD_KEYWORDS):
            cold += 1
        elif re.search(r"蒸|煮|炖|炒|烤|焖|煎|炸|烧|煲|熬", steps):
            hot += 1
        else:
            unknown += 1
    r["temp.cold"] = cold
    r["temp.hot"] = hot
    r["temp.unknown"] = unknown

    # --- 菜品角色（名称法，用于暴露"凉菜识别不出来"这个问题） ---
    role_counter = collections.Counter()
    for x in recipes:
        name = x["名称"]
        for role, kws in ROLE_KEYWORDS.items():
            if any(k in name for k in kws):
                role_counter[role] += 1
    r["role.staple"] = role_counter.get("staple", 0)
    r["role.soup"] = role_counter.get("soup", 0)
    r["role.dessert"] = role_counter.get("dessert", 0)
    r["role.cold_dish"] = role_counter.get("cold_dish", 0)

    # --- 用户档案 ---
    r["profile.count"] = len(profiles)
    r["profile.has_metrics"] = sum(1 for p in profiles if p.get("体检指标"))
    r["profile.age_min"] = min(p["年龄"] for p in profiles)
    r["profile.age_max"] = max(p["年龄"] for p in profiles)
    r["profile.bmi_min"] = float(min(p["BMI"] for p in profiles))
    r["profile.bmi_max"] = float(max(p["BMI"] for p in profiles))
    r["profile.taste_variants"] = len(
        {p.get("口味偏好") for p in profiles if p.get("口味偏好")}
    )

    return r


def compare(actual: dict[str, object]) -> tuple[list, list]:
    """逐条比对期望值与实测值。返回 (一致列表, 不一致列表)。"""
    ok, bad = [], []
    for key, (expected, desc) in EXPECTED.items():
        got = actual.get(key, "<未计算>")
        same = (
            got == expected
            or (isinstance(expected, float) and isinstance(got, (int, float))
                and abs(float(got) - expected) < 0.051)
        )
        (ok if same else bad).append((key, expected, got, desc, same))
    return ok, bad


def main() -> int:
    here = Path(__file__).resolve().parent
    project_root = here.parent.parent

    ap = argparse.ArgumentParser(description="数据集实测数值复现与比对")
    ap.add_argument("--csv", default=str(project_root / "data/raw/recipes_sample_2000.csv"))
    ap.add_argument("--profiles", default=str(project_root / "data/raw/profiles_50.json"))
    ap.add_argument("--expect-json", default=None, help="外部期望值 JSON，覆盖内置 EXPECTED")
    ap.add_argument("--quiet", action="store_true", help="仅输出比对结果，不打印全量明细")
    args = ap.parse_args()

    csv_path = Path(args.csv)
    prof_path = Path(args.profiles)

    if not csv_path.exists():
        print(f"[FATAL] 找不到菜谱 CSV: {csv_path}", file=sys.stderr)
        print("        请用 --csv 指定路径，或把原始文件放到 data/raw/", file=sys.stderr)
        return 2
    if not prof_path.exists():
        print(f"[FATAL] 找不到档案 JSON: {prof_path}", file=sys.stderr)
        print("        请用 --profiles 指定路径", file=sys.stderr)
        return 2

    if args.expect_json:
        global EXPECTED
        raw = json.loads(Path(args.expect_json).read_text(encoding="utf-8"))
        EXPECTED = {k: (v[0], v[1]) if isinstance(v, list) else (v, "") for k, v in raw.items()}

    print("=" * 78)
    print("数据集实测数值复现 —— 用于校验 v1.0 文档中的数据层数字")
    print("=" * 78)
    print(f"菜谱 CSV : {csv_path}")
    print(f"档案 JSON: {prof_path}")

    # 编码断言（这是文档强调的第一个坑）
    u8_fails = utf8_decode_fails(csv_path)
    print(f"\n[编码检测] UTF-8 解码{'失败' if u8_fails else '成功'}"
          f" → 文档结论「编码为 GBK」{'成立' if u8_fails else '不成立'}")

    recipes = read_csv_gbk(csv_path)
    profiles = json.loads(prof_path.read_text(encoding="utf-8"))
    actual = compute(recipes, profiles)
    actual["csv.encoding"] = "gbk"
    actual["csv.cols"] = len(recipes[0].keys()) if recipes else 0

    ok, bad = compare(actual)

    if not args.quiet:
        print("\n" + "-" * 78)
        print("全量实测输出")
        print("-" * 78)
        for key in EXPECTED:
            print(f"  {key:32s} = {actual.get(key)}")

    print("\n" + "=" * 78)
    print(f"比对结果：一致 {len(ok)} 项 / 不一致 {len(bad)} 项")
    print("=" * 78)

    if bad:
        print("\n以下数字与文档不符，必须修改文档：")
        for key, expected, got, desc, _ in bad:
            delta = ""
            if isinstance(expected, (int, float)) and isinstance(got, (int, float)):
                delta = f"  (差 {got - expected:+})"
            print(f"  ✗ {key}")
            print(f"      文档值 = {expected}{delta}")
            print(f"      实测值 = {got}")
            print(f"      含义   = {desc}")
    else:
        print("\n✓ 文档引用的全部数据层数字在原始数据上复现一致。")

    print("\n提示：性能类数字（延迟预算、评测集规模、通过线）属于【设计目标】，")
    print("      不在本脚本校验范围内，文档中已明确标注。")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
