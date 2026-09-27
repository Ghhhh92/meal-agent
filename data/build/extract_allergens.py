import json
from collections import Counter
from pathlib import Path

PROFILE_PATH = Path("data/raw/profiles_50.json")

with PROFILE_PATH.open("r", encoding="utf-8") as f:
    profiles = json.load(f)

counter = Counter()

for profile in profiles:
    allergens = profile.get("过敏食材", [])

    if not isinstance(allergens, list):
        print(f"警告：id={profile.get('id')} 的过敏食材不是列表：{allergens}")
        continue

    for allergen in allergens:
        if not isinstance(allergen, str):
            continue

        allergen = allergen.strip()

        if allergen:
            counter[allergen] += 1

print("=" * 60)
print(f"档案数量：{len(profiles)}")
print(f"有过敏记录的档案：{sum(bool(p.get('过敏食材')) for p in profiles)}")
print(f"过敏原不同表述数量：{len(counter)}")
print("=" * 60)

print("\n过敏原统计：")

for allergen, count in counter.most_common():
    print(f"{allergen:<15} {count} 次")

print("\n去重后的过敏原：")
print(json.dumps(sorted(counter.keys()), ensure_ascii=False, indent=2))
