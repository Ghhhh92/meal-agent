"""前置硬约束过滤（L2，在线关键路径）：检索之前把违规候选剔掉。

与生成后复查 ``verify/hard.py`` 共用 ``violations_for_card`` 这一个判定——
「过滤」和「校验」是同一份代码的正反两面（D1 任务卡 E1），禁止各写一份。

每次用户请求都会跑（retrieval/hybrid 的前置），所以它是纯函数：
无 IO、无全局状态；词表经 ``allergen_match.load_tables`` 缓存，不重复读盘。
候选为空不是错误，返回空列表，由上游转生成分支（架构 v1.0 §3.2 L2 失败处理）。
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from solver.schema import ConstraintStack, HardConstraints, RecipeCard
from verify.allergen_match import (
    AllergenTables,
    allergen_hits,
    expand_allergens,
    load_tables,
)
from verify.diet import diet_violation, load_diet_classes

ViolationKind = Literal["allergen", "forbidden_ingredient", "forbidden_tag", "clinical"]

# 临床维度 → 营养倾向键。只有「偏高有害」的四个维度参与过滤；
# 纤维 / 蛋白的 high 是「需要多补」的诉求，交给打分（软偏好），不做硬过滤。
_CLINICAL_TENDENCY_KEY = {"sodium": "钠", "sugar": "糖", "purine": "嘌呤", "fat": "脂"}

# 临床约束等级 → 拒绝阈值：倾向分 >= 阈值即判违规。
# 倾向分口径（contracts/recipe_card.md §2）：+2 显著偏高 / +1 偏高 / 0 中性 / 负值偏低。
#   low        → 拒绝 +2（显著偏高）
#   strict_low → 拒绝 +1 及以上（偏高即拒）
#   normal/high → 不过滤
# 倾向为 null（规则未覆盖）时不判违规——无法证明的事不当事实报，交给营养偏差评估。
_CLINICAL_REJECT_THRESHOLD = {"low": 2, "strict_low": 1}


@dataclass(frozen=True)
class TagEvidence:
    """一个禁用标签的判定证据词表（外置可注入，默认见 DEFAULT_TAG_EVIDENCE）。"""

    labels: frozenset[str] = frozenset()  # raw_label 精确匹配
    name_words: tuple[str, ...] = ()  # 菜名子串
    ingredients: frozenset[str] = frozenset()  # 食材归一名精确匹配


@dataclass(frozen=True)
class Violation:
    """一条硬约束违规：哪类约束、被违反的约束值、命中证据。"""

    kind: ViolationKind
    constraint: str
    evidence: str


# 默认标签证据词表。label 词与全量数据实测对齐（辣/微辣/微微辣/香辣/麻辣、酒香/啤酒味）；
# 待 B 的 taste_lexicon.json 交付后迁移为外置词表，此处保持可注入。
DEFAULT_TAG_EVIDENCE: Mapping[str, TagEvidence] = {
    "spicy": TagEvidence(
        labels=frozenset({"辣", "微辣", "微微辣", "香辣", "麻辣", "酸辣", "甜辣", "鲜辣"}),
        name_words=("辣", "椒麻"),
        # 词表按全量 2000 卡实际出现的辣源食材归一值对齐（「不吃辣」的召回证据）。
        # 「青椒 / 彩椒 / 甜椒」等不辣品种**故意不收**，避免误伤「青椒炒肉」这类家常菜。
        ingredients=frozenset(
            {
                "辣椒", "干辣椒", "干辣椒段", "干红辣椒", "辣椒段",
                "辣椒粉", "红辣椒粉", "辣椒面", "辣椒碎",
                "辣椒油", "豆豉辣椒油",
                "辣椒酱", "红辣椒酱", "香辣酱", "蒜蓉辣椒酱", "黄灯笼辣椒酱",
                "韩式辣椒酱", "韩式辣酱", "甜辣酱", "泰式甜辣酱", "番茄辣酱",
                "小米辣", "小米椒", "小米椒圈", "小米椒碎",
                "朝天椒", "红辣椒", "小红辣椒", "新鲜小红辣椒", "红尖椒",
                "尖椒", "青尖椒", "杭椒", "线椒", "青线椒",
                "辣椒丝", "红辣椒丝",
                "剁椒", "红剁椒", "青剁椒", "剁椒酱", "泡椒",
                "辣酱", "辣豆瓣酱", "红油豆瓣酱", "豆瓣酱", "郫县豆瓣酱",
                "干辣椒丝", "干红辣椒段", "朝天椒末", "红小米椒", "红辣椒块", "青红辣椒",
            }
        ),
    ),
    "alcohol": TagEvidence(
        labels=frozenset({"酒香", "啤酒味"}),
        name_words=("酒",),
        ingredients=frozenset(
            {"料酒", "黄酒", "白酒", "啤酒", "红酒", "葡萄酒", "米酒", "醪糟", "花雕酒"}
        ),
    ),
    "raw": TagEvidence(
        labels=frozenset({"生"}),
        name_words=("刺身", "生腌", "醉蟹", "醉虾"),
        ingredients=frozenset(),
    ),
}


def violations_for_card(
    card: RecipeCard,
    hard: HardConstraints,
    tables: AllergenTables | None = None,
    tag_evidence: Mapping[str, TagEvidence] | None = None,
) -> list[Violation]:
    """判定一张卡片违反了哪些硬约束。前置过滤与生成后复查共用的唯一判定。

    四类检查：过敏原（归一 + 上位展开）、忌口食材、禁用标签、临床禁忌。
    空约束集对任何卡片都返回空列表（无约束即不过滤）。
    """
    tag_evidence = tag_evidence if tag_evidence is not None else DEFAULT_TAG_EVIDENCE
    violations: list[Violation] = []

    for hit in allergen_hits(card, hard.allergens, tables):
        violations.append(
            Violation(kind="allergen", constraint=hit.allergen, evidence=hit.evidence)
        )

    if hard.forbidden_ingredients:
        # 忌口 / 临床禁忌食材：**只做同义归一（alias 表），不做上位展开**。
        # 展开是给过敏原用的（海鲜 ⊇ 虾蟹贝）；用到忌口上会明显过度——
        # 「豆瓣酱」→ alias →「大豆」→ 展开成「豆制品 / 黄豆」，「炼乳」→「奶」→「牛奶」，
        # 于是「忌一样食材」变成「禁一整类」。
        # 归一是必需的：B 的 ingredient_dict 大多是恒等映射（「虾仁」→「虾仁」），
        # 不查 alias 就永远匹配不到「虾」（改这里之前召回仅 4%，漏 138 道含虾）。
        # 词表里没有的原样保留，所以它仍是精确匹配，不会退化成子串匹配
        # （子串会把「蟹味菇」判成「蟹」、「鸡粉」判成「鸡蛋」）。
        tables = tables or load_tables()
        names = {
            tables.alias.get(i.normalized or i.name, i.normalized or i.name)
            for i in card.ingredients
        }
        names |= {tables.alias.get(entry, entry) for entry in card.allergens}
        for item in hard.forbidden_ingredients:
            normalized = tables.alias.get(item, item)
            if normalized in names:
                violations.append(
                    Violation(
                        kind="forbidden_ingredient",
                        constraint=item,
                        evidence=normalized,
                    )
                )

    if hard.forbidden_tags:
        violations.extend(_tag_violations(card, hard.forbidden_tags, tag_evidence))

    for dim, level in hard.clinical.items():
        threshold = _CLINICAL_REJECT_THRESHOLD.get(level)
        tendency_key = _CLINICAL_TENDENCY_KEY.get(dim)
        if threshold is None or tendency_key is None:
            continue
        tendency = card.nutrition_tendency.get(tendency_key)
        if tendency is not None and tendency >= threshold:
            violations.append(
                Violation(
                    kind="clinical",
                    constraint=f"{dim}:{level}",
                    evidence=f"{tendency_key}倾向{tendency:+d}",
                )
            )

    return violations


def _tag_violations(
    card: RecipeCard,
    forbidden_tags: Iterable[str],
    tag_evidence: Mapping[str, TagEvidence],
) -> list[Violation]:
    violations: list[Violation] = []
    ingredient_names = {i.normalized or i.name for i in card.ingredients}
    for tag in forbidden_tags:
        if diet := load_diet_classes().get(tag):
            hit = diet_violation(card, diet)
            if hit is not None:
                violations.append(Violation("forbidden_tag", tag, hit))
            continue
        evidence = tag_evidence.get(tag)
        if evidence is None:
            continue  # 未定义证据词表的标签不过滤，不猜
        hit = next(
            (
                label
                for label in sorted(evidence.labels)
                if label in card.raw_label
            ),
            None,
        )
        if hit is None:
            hit = next((w for w in evidence.name_words if w in card.name), None)
        if hit is None:
            hit = next(
                (
                    name
                    for name in sorted(evidence.ingredients)
                    if name in ingredient_names
                ),
                None,
            )
        if hit is not None:
            violations.append(Violation(kind="forbidden_tag", constraint=tag, evidence=hit))
    return violations


def _hard_of(source: ConstraintStack | HardConstraints) -> HardConstraints:
    return source.hard if isinstance(source, ConstraintStack) else source


def filter_candidates(
    cards: Iterable[RecipeCard],
    source: ConstraintStack | HardConstraints,
    tables: AllergenTables | None = None,
) -> list[RecipeCard]:
    """前置过滤：返回通过全部硬约束的候选子集，保持输入顺序。

    输入可以是整个约束栈（取 ``hard`` 段）或硬约束本身。
    候选为空返回空列表——空池转生成分支是上游的事（架构 v1.0 §3.2）。
    """
    hard = _hard_of(source)
    return [card for card in cards if not violations_for_card(card, hard, tables)]


def partition_candidates(
    cards: Iterable[RecipeCard],
    source: ConstraintStack | HardConstraints,
    tables: AllergenTables | None = None,
) -> tuple[list[RecipeCard], list[tuple[RecipeCard, list[Violation]]]]:
    """与 ``filter_candidates`` 同一次判定，同时给出 (通过集, 被剔除集及违规原因)。

    评测与失败归因用：被剔除的每一道菜都能回答「为什么被删」（R5 字段带来源）。
    """
    hard = _hard_of(source)
    kept: list[RecipeCard] = []
    dropped: list[tuple[RecipeCard, list[Violation]]] = []
    for card in cards:
        violations = violations_for_card(card, hard, tables)
        if violations:
            dropped.append((card, violations))
        else:
            kept.append(card)
    return kept, dropped


def expand_stack_allergens(
    allergen_source: Collection[str] | Sequence[str],
    tables: AllergenTables | None = None,
) -> list[str]:
    """便捷入口：把原始过敏表述（如档案「过敏食材」）归一展开成原子名集合。

    等价于 ``allergen_match.expand_allergens``，在这里再导出一次，
    让调用方只需要 import 本模块即可完成「建档 → 过滤」两步。
    """
    return expand_allergens(allergen_source, tables)
