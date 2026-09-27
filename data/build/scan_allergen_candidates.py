import csv
import re
from collections import Counter, defaultdict
from pathlib import Path

CSV_PATH = Path("data/raw/recipes_sample_2000.csv")

# 这里只用于“捞候选词”，不是最终的过敏原判定规则。
# 可以故意放宽一点，之后人工审核。
KEYWORD_GROUPS = {
    "海鲜候选": ["虾", "蟹", "贝", "蛤", "牡蛎", "鱿鱼", "章鱼", "鱼"],
    "花生候选": ["花生"],
    "乳制品候选": ["牛奶", "奶", "乳", "芝士", "奶酪", "黄油"],
    "鸡蛋候选": ["鸡蛋", "蛋"],
    "芒果候选": ["芒果"],
    "坚果候选": ["核桃", "杏仁", "腰果", "开心果", "榛子", "松子", "碧根果", "夏威夷果"],
    "豆类候选": ["豆", "豆腐", "豆浆", "豆制品"],
    "啤酒候选": ["啤酒"],
}

GROUP_PREFIX_RE = re.compile(
    r"^(?:主料|辅料|配料|调料|调味料|A料|B料|C料|D料)\s*[：:]?\s*"
)

# 去括号说明，例如 （切块）、（（压碎））
PAREN_RE = re.compile(r"[（(]+.*?[）)]+")
# 去尾部数量单位。这里只做粗清洗，先不要追求一步到位。
QTY_RE = re.compile(
    r"\s*\d+(?:\.\d+)?\s*"
    r"(?:g|kg|克|千克|毫升|ml|mL|升|L|个|只|颗|枚|片|根|勺|小勺|大勺|杯|适量|少许)?\s*$",
    re.IGNORECASE,
)

def split_ingredients(text: str):
    if not text:
        return []

    # 食材主要用中文分号隔开
    parts = re.split(r"[；;]", text)

    result = []

    for part in parts:
        part = part.strip()
        if not part:
            continue

        # 一个字段里可能出现 “主料：梨肉...”
        part = GROUP_PREFIX_RE.sub("", part)

        # 有时同一段仍带 “B料：”
        if "：" in part:
            left, right = part.split("：", 1)
            if re.fullmatch(r"[A-Da-d]?料|主料|辅料|配料|调料|调味料", left.strip()):
                part = right.strip()

        raw = part

        # 清掉括号说明
        cleaned = PAREN_RE.sub("", part).strip()

        # 清掉常见数量单位
        cleaned = QTY_RE.sub("", cleaned).strip()

        # 再去一次常见的“适量/少许”
        cleaned = re.sub(r"(适量|少许)$", "", cleaned).strip()

        if cleaned:
            result.append((raw, cleaned))

    return result


candidate_counts = defaultdict(Counter)
candidate_recipes = defaultdict(lambda: defaultdict(set))

total_recipes = 0
total_items = 0

with CSV_PATH.open("r", encoding="gbk", newline="") as f:
    reader = csv.DictReader(f)

    for row in reader:
        total_recipes += 1
        recipe_name = (row.get("名称") or "").strip()
        ingredient_text = row.get("食材清单") or ""

        for raw, cleaned in split_ingredients(ingredient_text):
            total_items += 1

            for group, keywords in KEYWORD_GROUPS.items():
                if any(keyword in cleaned for keyword in keywords):
                    candidate_counts[group][cleaned] += 1
                    candidate_recipes[group][cleaned].add(recipe_name)


print("=" * 70)
print(f"菜谱数：{total_recipes}")
print(f"拆出的食材项：{total_items}")
print("=" * 70)

for group in KEYWORD_GROUPS:
    print(f"\n### {group}")

    counter = candidate_counts[group]

    if not counter:
        print("（未发现）")
        continue

    for ingredient, count in counter.most_common():
        recipes = sorted(candidate_recipes[group][ingredient])
        sample = "、".join(recipes[:3])

        print(f"{ingredient:<20} {count:>3} 次    示例菜谱：{sample}")
