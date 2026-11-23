"""约束栈要读的数据：用户档案、过敏原归一与上位展开、食材主表、人群约束、功效词。

数据都在 data/lexicons/ 和 data/raw/，代码里不写词表。load_data() 读一次后缓存，
测试可以用 dataclasses.replace 换掉其中一项再传入。
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from retrieval.pool import load_cards
from solver.schema import ClinicalLevel
from verify import allergen_match
from verify.allergen_match import AllergenTables

DATA_ROOT = Path(__file__).resolve().parent.parent.parent / "data"


@dataclass(frozen=True)
class GroupRule:
    """clinical_map.json 里一类人群的约束：临床维度、禁忌食材、禁用标签（alcohol / raw 等）。"""

    clinical: Mapping[str, ClinicalLevel] = field(default_factory=dict)
    forbidden_ingredients: tuple[str, ...] = ()
    forbidden_tags: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.clinical or self.forbidden_ingredients or self.forbidden_tags)


@dataclass(frozen=True)
class Data:
    profiles: Mapping[int, Mapping[str, Any]]
    allergen_alias: Mapping[str, str]
    allergen_expansion: Mapping[str, tuple[str, ...]]
    ingredient_alias: Mapping[str, str]
    # 特殊人群 → 约束
    clinical_map: Mapping[str, GroupRule]
    # 功效说法 → 标准名
    efficacy: Mapping[str, str]
    # 功效标准名 → 菜谱标签里的对应说法（暖胃 → 养胃 / 健胃消食）
    efficacy_labels: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # 说整桌搭配的功效（均衡营养），单道菜满足不了，不按单菜检查
    table_efficacy: frozenset[str] = frozenset()
    # 配料名、菜名里不代表主料的词（蒸鱼豉油、鱼香），判断「有没有鱼」时先去掉
    seasonings: tuple[str, ...] = ()


# 档案字段别名：题目文档和实际 JSON 的字段名不一致，评测集可能还有别的叫法（契约 §3.2）。
_PROFILE_FIELDS = {
    "allergens": ("过敏食材", "过敏原", "过敏"),
    "forbidden": ("忌口", "忌口食材", "饮食禁忌", "禁忌食材"),
    "groups": ("特殊人群", "慢性疾病", "疾病"),
    "taste": ("口味偏好", "口味"),
    "efficacy": ("健康需求", "饮食需求"),
}
_EMPTY_VALUES = {"", "无", "没有", "暂无"}
_VALUE_SEP = re.compile(r"[、，,/;；\s]+")
# 档案里没有、对话用例里出现的功效说法。
_EXTRA_EFFICACY = {"暖胃": "暖胃", "营养均衡": "均衡营养"}


@cache
def load_data(root: Path = DATA_ROOT) -> Data:
    lexicons = root / "lexicons"
    profiles = {p["id"]: p for p in _read_json(root / "raw" / "profiles_50.json")}
    clinical = {
        group: GroupRule(
            clinical=dict(entry.get("clinical", {})),
            forbidden_ingredients=tuple(entry.get("forbidden_ingredients", ())),
            forbidden_tags=tuple(entry.get("forbidden_tags", ())),
        )
        for group, entry in _read_json(lexicons / "clinical_map.json", default={}).items()
        if not group.startswith("_")
    }
    efficacy = {term: term for p in profiles.values() for term in profile_values(p, "efficacy")[1]}
    efficacy_lexicon = _read_json(lexicons / "efficacy_labels.json", default={})
    ingredient_alias = _read_json(lexicons / "ingredient_dict.json")
    cards = load_cards() if root == DATA_ROOT else load_cards(root / "processed/recipe_cards.json")
    for card in cards:
        for ingredient in card.ingredients:
            if ingredient.normalized:
                ingredient_alias.setdefault(ingredient.name, ingredient.normalized)
                ingredient_alias.setdefault(ingredient.normalized, ingredient.normalized)
    return Data(
        profiles=profiles,
        allergen_alias=_read_json(lexicons / "allergen_alias.json"),
        allergen_expansion={
            k: tuple(v) for k, v in _read_json(lexicons / "allergen_expansion.json").items()
        },
        ingredient_alias=ingredient_alias,
        clinical_map=clinical,
        efficacy={**efficacy, **_EXTRA_EFFICACY},
        efficacy_labels={k: tuple(v) for k, v in efficacy_lexicon.get("labels", {}).items()},
        table_efficacy=frozenset(efficacy_lexicon.get("table_level", ())),
        seasonings=tuple(
            _read_json(lexicons / "seasoning_terms.json", default={}).get("terms", ())
        ),
    )


def _read_json(path: Path, default: Any = None) -> Any:
    if default is not None and not path.exists():
        return default
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def profile_values(profile: Mapping[str, Any], kind: str) -> tuple[str, list[str]]:
    """返回实际用到的字段名和取值。字段不存在时返回首选字段名和空列表。"""
    for name in _PROFILE_FIELDS[kind]:
        if name in profile:
            value = profile[name]
            items = _VALUE_SEP.split(value) if isinstance(value, str) else value
            if not isinstance(items, list):
                items = []
            return name, [
                s.strip() for s in items if isinstance(s, str) and s.strip() not in _EMPTY_VALUES
            ]
    return _PROFILE_FIELDS[kind][0], []


def expand_allergens(raw: Iterable[str], data: Data | None = None) -> list[str]:
    """过敏原归一 → 上位展开 → 去重排序（契约 §4.2）。词典里没有的原样保留，不丢。

    算法只有 verify/allergen_match 一份（D1 任务卡 E1），这里只把 Data 里的词表交过去，
    测试换掉的词表也照样生效。
    """
    data = data or load_data()
    tables = AllergenTables(alias=data.allergen_alias, expansion=data.allergen_expansion)
    return allergen_match.expand_allergens(raw, tables)


def ingredient_names(raw: str, data: Data) -> list[str]:
    """忌口归一：过敏词典认识的按过敏原展开（「不吃海鲜」），其余查食材主表。"""
    name = raw.strip()
    if name in data.allergen_alias or name in data.allergen_expansion:
        return expand_allergens([name], data)
    return [data.ingredient_alias.get(name, name)]
