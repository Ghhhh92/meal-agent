"""过敏原归一 + 匹配的唯一实现（C + E 共用件，E 写、C 审骨架）。

两个方向共用这一个判定（架构 v1.0 §3.2 L2/L5、§3.2.1 归属表）：

- 前置过滤 ``verify/hard_filter.py``：检索之前把违规候选剔掉；
- 生成后复查 ``verify/hard.py``：检查方案与生成文本里有没有违规菜。

词表全部外置在 ``data/lexicons/``（B 维护，B + C 共审），本模块只读、不写死词表。

归一算法严格按契约 §4.2：读原始值 → 查 alias 表归一 → 查 expansion 表展开 →
展开结果递归再查 alias/expansion（最多 3 层，防环）→ 去重排序；
原始表述由调用方存入 ``hard.allergen_source``。

注意：``dialog/constraint/lexicon.py`` 里的 ``expand_allergens`` 是过渡期的第二份
实现（该文件内 TODO 已注明），迁移时应改为调用本模块并删除那份。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Literal

from solver.schema import RecipeCard

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LEXICONS_DIR = PROJECT_ROOT / "data" / "lexicons"

# 上位展开最多几层，防词典里成环（契约 §4.2 第 3 步）。
MAX_EXPANSION_DEPTH = 3

HitSource = Literal["ingredient", "card_allergens", "text"]


@dataclass(frozen=True)
class AllergenTables:
    """过敏原词表：同义归一 + 上位展开。只读快照，测试可直接构造注入。"""

    alias: Mapping[str, str] = field(default_factory=dict)
    expansion: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class AllergenHit:
    """一次过敏原命中：哪个原子过敏原、由什么证据命中、证据来自哪里。"""

    allergen: str
    evidence: str
    source: HitSource


@cache
def load_tables(root: Path = LEXICONS_DIR) -> AllergenTables:
    """从 data/lexicons/ 加载词表并缓存；文件缺失时按空表处理（不过滤，不崩）。"""
    alias_path = root / "allergen_alias.json"
    expansion_path = root / "allergen_expansion.json"
    alias = json.loads(alias_path.read_text(encoding="utf-8")) if alias_path.exists() else {}
    expansion_raw = (
        json.loads(expansion_path.read_text(encoding="utf-8")) if expansion_path.exists() else {}
    )
    return AllergenTables(
        alias=alias,
        expansion={k: tuple(v) for k, v in expansion_raw.items()},
    )


def normalize_name(name: str, tables: AllergenTables | None = None) -> str:
    """查 alias 表归一；词典里没有的原样保留，不丢。"""
    tables = tables or load_tables()
    return tables.alias.get(name, name)


def expand_allergens(raw: Iterable[str], tables: AllergenTables | None = None) -> list[str]:
    """过敏原归一 → 上位展开 → 去重排序（契约 §4.2）。词典里没有的原样保留，不丢。

    对已展开的原子名幂等：``hard.allergens`` 按契约已是展开后的原子名集合，
    再过一遍本函数不改变结果，因此过滤入口可以防御性地先调用本函数。
    """
    tables = tables or load_tables()
    atoms: set[str] = set()
    for item in raw:
        if item.strip():
            atoms |= _expand(item.strip(), tables, MAX_EXPANSION_DEPTH)
    return sorted(atoms)


def _expand(item: str, tables: AllergenTables, depth: int) -> set[str]:
    name = tables.alias.get(item, item)
    children = tables.expansion.get(name)
    if not children or depth == 0:
        return {name}
    atoms: set[str] = set()
    for child in children:
        child = tables.alias.get(child, child)
        # 「豆制品」展开后还含「豆制品」本身：自己就是原子名，不再往下展开。
        atoms |= {child} if child == name else _expand(child, tables, depth - 1)
    return atoms


def allergen_hits(
    card: RecipeCard,
    allergens: Iterable[str],
    tables: AllergenTables | None = None,
) -> list[AllergenHit]:
    """判定一张菜谱卡片命中了哪些过敏原（契约 §4.2 匹配规则）。

    两路证据，均为**归一后的精确匹配**，不做子串匹配——子串会把「蟹味菇」
    误判成「蟹」、把「鸡粉」误判成「鸡蛋」：

    1. 食材清单：每个食材的 ``normalized`` 过 alias 表后命中原子名 → 命中；
    2. 卡片 ``allergens`` 字段（B 的重建结果）：过 alias 表后命中原子名 → 命中。

    复合调味料（鸡粉/鸡精/蒸鱼豉油/蚝油/鱼露）的「是否含该过敏原」依赖
    ``ingredient_dict.json`` 补 ``contains_allergens`` 标注（契约 §4.2 末段，
    B 尚未交付）；标注落地前这两类食材按归一名精确匹配，不过度外推。
    """
    tables = tables or load_tables()
    atoms = set(expand_allergens(allergens, tables))
    if not atoms:
        return []

    hits: dict[str, AllergenHit] = {}
    for ingredient in card.ingredients:
        raw_name = ingredient.normalized or ingredient.name
        normalized = tables.alias.get(raw_name, raw_name)
        if normalized in atoms and normalized not in hits:
            hits[normalized] = AllergenHit(
                allergen=normalized, evidence=ingredient.name, source="ingredient"
            )
    for entry in card.allergens:
        normalized = tables.alias.get(entry, entry)
        if normalized in atoms and normalized not in hits:
            hits[normalized] = AllergenHit(
                allergen=normalized, evidence=entry, source="card_allergens"
            )
    return sorted(hits.values(), key=lambda hit: hit.allergen)


def text_hits(
    text: str,
    allergens: Iterable[str],
    tables: AllergenTables | None = None,
) -> list[AllergenHit]:
    """在自由文本里直接扫描过敏原原子名（子串匹配）。

    只用于生成后复查中「库外生成菜谱」这类拿不到食材清单的场景；
    有卡片可走的一律用 ``allergen_hits``，不要调用本函数——文本子串会把
    「蟹味菇」误判成「蟹」，是下策兜底。
    """
    tables = tables or load_tables()
    return [
        AllergenHit(allergen=atom, evidence=atom, source="text")
        for atom in expand_allergens(allergens, tables)
        if atom in text
    ]
