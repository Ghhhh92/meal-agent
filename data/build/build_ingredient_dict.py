import csv
import json
from collections import Counter
from pathlib import Path

from verify_dataset import parse_ingredients_raw, normalize_ingredient

CSV_PATH = Path("data/raw/recipes_sample_2000.csv")
OUTPUT_PATH = Path("data/lexicons/ingredient_dict.json")
OVERRIDES_PATH = Path("data/lexicons/ingredient_overrides.json")

raw_count = 0
norm_items = []

with CSV_PATH.open("r", encoding="gbk", newline="") as f:
    reader = csv.DictReader(f)

    for row in reader:
        for piece in parse_ingredients_raw(row.get("食材清单") or ""):
            raw_count += 1

            name = normalize_ingredient(piece)

            if name:
                norm_items.append(name)

counter = Counter(norm_items)

high_freq = {
    name: count
    for name, count in counter.items()
    if count >= 5
}

# 强制与项目当前统一数据口径一致
assert raw_count == 17462, f"原始片段数异常：{raw_count} != 17462"
assert len(norm_items) == 17460, f"归一片段数异常：{len(norm_items)} != 17460"
assert len(counter) == 2298, f"不同食材数异常：{len(counter)} != 2298"
assert len(high_freq) == 437, f"高频食材数异常：{len(high_freq)} != 437"

# 读取人工高置信度归一规则
if OVERRIDES_PATH.exists():
    overrides = json.loads(
        OVERRIDES_PATH.read_text(encoding="utf-8")
    )
else:
    overrides = {}

# 437 个高频词全部保留；
# 只有明确写在 overrides 中的词才发生归一
ingredient_dict = {}

for name, count in sorted(
    high_freq.items(),
    key=lambda x: (-x[1], x[0])
):
    ingredient_dict[name] = overrides.get(name, name)

OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)

OUTPUT_PATH.write_text(
    json.dumps(
        ingredient_dict,
        ensure_ascii=False,
        indent=2
    ) + "\n",
    encoding="utf-8"
)

changed = {
    source: target
    for source, target in ingredient_dict.items()
    if source != target
}

print("=" * 70)
print(f"原始食材片段：{raw_count}")
print(f"有效归一片段：{len(norm_items)}")
print(f"不同食材：{len(counter)}")
print(f"高频食材（>=5 次）：{len(high_freq)}")
print("=" * 70)

print(f"\n✓ 写入 {OUTPUT_PATH}")
print(f"✓ 共 {len(ingredient_dict)} 个词条")
print(f"✓ 实际发生归一：{len(changed)} 个")

print("\n当前归一规则：")

for source, target in changed.items():
    print(f"{source} -> {target}")

print("\n出现频率最高的前 80 个食材：")

for i, (name, count) in enumerate(
    sorted(
        high_freq.items(),
        key=lambda x: (-x[1], x[0])
    )[:80],
    1
):
    target = ingredient_dict[name]

    if target != name:
        display = f"{name} -> {target}"
    else:
        display = name

    print(f"{i:>3}. {display:<24} {count:>4} 次")
