"""约束栈：建初始栈、从用户的话里抽约束、合并进栈、检测冲突。

语义见 contracts/constraint_stack.md §3、§4、§5、§6.1，字段以 solver/schema.py 为准。
本模块产出 dialog/patch.reflow(before, after, sources) 里的 after。

    initial_stack  按 profile_id 读档案：过敏、忌口、临床条件写进 hard，口味、健康需求写进 soft
    extract        从一句话里抽条件，得到 ConstraintPatch；不碰约束栈
    merge          把 ConstraintPatch 合并进栈，同时检测冲突
    update         extract + merge，会话层每轮调它

合并规则：

    硬约束    只增不减（R2）。过敏原先归一、再上位展开、最后去重排序（契约 §4.2）；
              临床条件同一维度只接受同方向加强，放宽或反向时保留原值并记冲突（§6.1）。
    软偏好    同一维度以最新一轮为准（R3）。功效、口感是一条条的诉求，只累加不覆盖。
    其余      人数、餐次、正式度、时长、共用、主菜蛋白等以最新一轮为准。
    来源      每个非默认字段都在 provenance 里记来源（R5）。字典字段按键记（soft.taste.spicy），
              列表字段按元素记（hard.forbidden_tags.spicy、hard.allergens.海鲜），标量按字段记。
              硬约束保留最早的来源，其余字段记最新一次。

冲突（契约 §3.10 判定表，R4 一律 must_surface）：

    hard_hard  临床条件被放宽或反向：保留原约束，说明并请用户裁决
    hard_soft  有人不吃辣时另一人想吃辣；主菜、现有食材里有过敏或忌口的东西：保留硬约束，去掉软诉求
    soft_soft  口味前后相反：按最新一轮；同一轮里两人相反时偏向不要的一方；要辣又要清淡同理
    resource   时间、人数导致做不出来，要看候选菜谱才知道，归 solver/compose，本模块不判

几条约定：

    1. 纯函数。merge 返回深拷贝，不改传入的栈；轮次和时间由调用方传入。
    2. 判断不出来的分句不丢弃也不报错：原话记进 provenance["unresolved.<轮次>"]，栈照常更新
       （契约 §5.1 不阻塞）。
    3. 过敏原、食材归一和临床映射读 data/lexicons/，代码里不写这些词表；功效词取档案里出现过的
       健康需求，外加对话用例里的两种说法。数据由 load_data() 读一次后缓存，测试可传入自己的 Data。
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from solver.schema import (
    AudienceMember,
    ClinicalLevel,
    Conflict,
    ConflictKind,
    ConflictResolution,
    ConstraintStack,
    ProfileRef,
    ProvenanceEntry,
    RatioTarget,
    SessionMeta,
    SourceMode,
)

DATA_ROOT = Path(__file__).resolve().parent.parent / "data"
# 上位展开最多几层，防词典里成环（契约 §4.2 第 3 步）。
MAX_EXPANSION_DEPTH = 3
# 契约 §3.5：人数 1–20。
MAX_PEOPLE = 20
# 「几个人」没说具体数：先按 4 人出方案，people_source 记为 inferred_default，生成层照常说明。
SEVERAL_PEOPLE = 4
# 口味权重到这个强度才算「明确要 / 明确不要」，和 dialog/patch 的口径一致。
STRONG_PREFERENCE = 0.5
# 「别太难做」「太麻烦的不行」→ max_difficulty 3（契约 §7.1 第 4 轮）；「简单点」→ 偏好 2。
NOT_TOO_HARD = 3
EASY_PREFERENCE = 2


# ── 数据 ─────────────────────────────────────────────────────────────────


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
    efficacy = {term: term for p in profiles.values() for term in _profile_values(p, "efficacy")[1]}
    return Data(
        profiles=profiles,
        allergen_alias=_read_json(lexicons / "allergen_alias.json"),
        allergen_expansion={
            k: tuple(v) for k, v in _read_json(lexicons / "allergen_expansion.json").items()
        },
        ingredient_alias=_read_json(lexicons / "ingredient_dict.json"),
        clinical_map=clinical,
        efficacy={**efficacy, **_EXTRA_EFFICACY},
    )


def _read_json(path: Path, default: Any = None) -> Any:
    if default is not None and not path.exists():
        return default
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def _profile_values(profile: Mapping[str, Any], kind: str) -> tuple[str, list[str]]:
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

    TODO(D)：这是过敏原归一的临时第二份实现。verify/allergen_match.py 交付后，
    改为调用那边的归一函数并删掉这份。过敏原的归一和匹配只能有一份实现，
    两份迟早分叉（D1 任务卡 E1）。
    """
    data = data or load_data()
    atoms: set[str] = set()
    for item in raw:
        if item.strip():
            atoms |= _expand(item.strip(), data, MAX_EXPANSION_DEPTH)
    return sorted(atoms)


def _expand(item: str, data: Data, depth: int) -> set[str]:
    name = data.allergen_alias.get(item, item)
    children = data.allergen_expansion.get(name)
    if not children or depth == 0:
        return {name}
    atoms: set[str] = set()
    for child in children:
        child = data.allergen_alias.get(child, child)
        # 「豆制品」展开后还含「豆制品」本身：自己就是原子名，不再往下展开。
        atoms |= {child} if child == name else _expand(child, data, depth - 1)
    return atoms


def _ingredient_names(raw: str, data: Data) -> list[str]:
    """忌口归一：过敏词典认识的按过敏原展开（「不吃海鲜」），其余查食材主表。"""
    name = raw.strip()
    if name in data.allergen_alias or name in data.allergen_expansion:
        return expand_allergens([name], data)
    return [data.ingredient_alias.get(name, name)]


# ── 抽约束 ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Found:
    """从一句话里抽到的一条条件。path 是要写的字段，也是 provenance 键的前缀。"""

    path: str
    value: Any
    # 出处分句，写进 provenance 和冲突说明。
    clause: str
    # 抽取规则名，写进 provenance.via。
    via: str
    # 这句话说的是哪位成员（小孩、老人……），没提到为 None。
    role: str | None = None
    # 分句里有「一个人」「有人」这类不具名的一方。
    someone: bool = False


@dataclass(frozen=True)
class ConstraintPatch:
    utterance: str
    found: tuple[Found, ...] = ()
    # 一条条件都没抽到、又不全是寒暄的分句，原样保留。
    unresolved: tuple[str, ...] = ()
    # 提到的成员称呼（不论是否带条件），用来估人数。
    roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Hit:
    path: str
    value: Any
    via: str
    span: tuple[int, int]


def extract(utterance: str, data: Data | None = None) -> ConstraintPatch:
    """按分句抽条件。餐次全句只取一个：夜宵 > 下午茶 > 早 > 午 > 晚（「晚上有点饿，想吃夜宵」）。"""
    data = data or load_data()
    text = utterance.strip() if isinstance(utterance, str) else ""
    found: list[Found] = []
    meals: list[Found] = []
    unresolved: list[str] = []
    roles: list[str] = []
    for clause in _clauses(text):
        roles += _ROLE.findall(clause)
        hits = [h for extractor in _EXTRACTORS for h in extractor(clause, data)]
        role = m.group() if (m := _ROLE.search(clause)) else None
        someone = bool(_SOMEONE.search(clause))
        for h in hits:
            item = Found(h.path, h.value, clause, h.via, role, someone)
            (meals if h.path == "structure.meal_slot" else found).append(item)
        if _leftover(clause, [h.span for h in hits]):
            unresolved.append(clause)
    if meals:
        found.append(min(meals, key=lambda f: _MEAL_RANK[f.value]))
    return ConstraintPatch(text, tuple(found), tuple(unresolved), tuple(dict.fromkeys(roles)))


_CLAUSE_SEP = re.compile(r"[，,。.！!？?；;~～\n]+")


def _clauses(text: str) -> list[str]:
    return [c.strip() for c in _CLAUSE_SEP.split(text) if c.strip()]


_NUM = r"[零一二两三四五六七八九十\d]+"
_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _to_int(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    if "十" in text:
        tens, _, ones = text.partition("十")
        t = _DIGITS.get(tens) if tens else 1
        o = _DIGITS.get(ones) if ones else 0
        return None if t is None or o is None else t * 10 + o
    return _DIGITS.get(text)


_LIST_SEP = re.compile(r"或者|或是|还是|以及|或|和|跟|与|及|、|/")
_TRAILING = re.compile(r"(吧|啊|呀|的|了|都行|都可以|也行|之类)+$")


def _split_items(text: str) -> list[str]:
    return [s for s in (_TRAILING.sub("", p.strip()) for p in _LIST_SEP.split(text)) if s]


# 成员与不具名的一方。成员只用来记 audience_members，不改变条件本身。
_ROLES = (
    r"小孩|孩子|宝宝|儿子|女儿|老人|爷爷|奶奶|外公|外婆|爸爸|妈妈|老公|老婆|爱人|对象"
    r"|朋友|客人|同事|室友"
)
_ROLE = re.compile(_ROLES)
_SOMEONE = re.compile(r"另一?个人|一个人|有人|另一位|一位|其中一?个")

# ── 硬约束：过敏、忌口、禁用标签、人群 ──

_ALLERGY = re.compile(r"(?P<x>[一-鿿、]{1,12}?)过敏")
_NOT_ALLERGIC = re.compile(r"不过敏|没有?过敏|不会过敏")
_SUBJECT = re.compile(rf"^(?:我家|我们?|他们?|她们?|家里人?|{_ROLES})*(?:对|吃)?")


def _allergy(clause: str, data: Data) -> list[_Hit]:
    if _NOT_ALLERGIC.search(clause):
        return []
    return [
        _Hit("hard.allergens", item, "rule:过敏抽取", m.span())
        for m in _ALLERGY.finditer(clause)
        for item in _split_items(_SUBJECT.sub("", m.group("x")))
    ]


_FORBID = re.compile(
    r"(?:不吃|不能吃|吃不了|不要放|别放|不放|不碰|忌口|忌)"
    r"(?P<x>[一-鿿、和跟]{1,10}?)(?=也|还|但|都|就|不|别|做|放|的|了|吧|啊|$)"
)
# 「不吃辣」「不放糖」「别太油」归口味规则，这里只收食材。
_NOT_INGREDIENT = re.compile(r"^(辣|甜|咸|酸|油|糖|盐|生|酒|太|饭|东西)")


# 「不要 X」也可能是在否定方案里的一道菜（「不要红烧肉」），那归 router 记 exclusion，回溯能撤销；
# 写进 hard 就再也撤不掉了。所以只有 X 是词典里认得的食材时才算忌口。
_DONT_WANT = re.compile(
    r"(?:不要|别要|不想要|不加|别加)"
    r"(?P<x>[一-鿿、和跟]{1,10}?)(?=也|还|但|都|就|不|别|做|放|的|了|吧|啊|$)"
)


def _forbidden(clause: str, data: Data) -> list[_Hit]:
    hits = [
        _Hit("hard.forbidden_ingredients", item, "rule:忌口抽取", m.span())
        for m in _FORBID.finditer(clause)
        for item in _split_items(m.group("x"))
        if not _NOT_INGREDIENT.match(item)
    ]
    hits += [
        _Hit("hard.forbidden_ingredients", item, "rule:忌口抽取", m.span())
        for m in _DONT_WANT.finditer(clause)
        for item in _split_items(m.group("x"))
        if _known_ingredient(item, data)
    ]
    return hits


def _known_ingredient(name: str, data: Data) -> bool:
    return (
        name in data.ingredient_alias
        or name in data.allergen_alias
        or name in data.allergen_expansion
    )


def _groups(clause: str, data: Data) -> list[_Hit]:
    # 映射为空的人群（孕妇等，契约 §8 待核）不算抽到，分句会进 unresolved，不至于悄悄丢掉。
    return [
        _Hit("hard.clinical", group, "rule:人群抽取", (i, i + len(group)))
        for group, rule in data.clinical_map.items()
        if rule and (i := clause.find(group)) >= 0
    ]


# ── 口味 ──

# 每个维度按顺序取第一条命中的规则：先认「别太辣」这类弱否定，再认「不吃辣」，最后认「想吃辣」。
# 第三项是同时写进 hard.forbidden_tags 的标签：明确不吃辣是硬约束（契约 §7.1 第 2 轮）。
_TASTE_RULES: dict[str, tuple[tuple[re.Pattern[str], float, str | None], ...]] = {
    "spicy": (
        (re.compile(r"(别|不要|不能|不用|不)太辣|不太能吃辣|少(放)?(一)?点?辣|微辣"), -0.5, None),
        (re.compile(r"不(爱|喜欢|太喜欢|大喜欢)吃?辣"), -0.8, None),
        (
            re.compile(
                r"(不|别|没法)(要|吃|做|放|碰|想吃|能吃|敢吃|想要|想碰)?辣"
                r"|辣[^，]{0,4}?不(想|能|敢|要)?(吃|碰)|吃不了辣|忌辣"
            ),
            -1.0,
            "spicy",
        ),
        (
            re.compile(r"(想|爱|要|喜欢|能)吃?(点|些)?辣|(偏|重|香|麻|酸)辣|辣味|辛辣|无辣不欢"),
            0.8,
            None,
        ),
    ),
    "light": (
        (re.compile(r"(别|不要|不能|不)太?(抢味|重口味?|油腻)"), 0.5, None),
        (re.compile(r"(别|不要|不用|不)太清淡|重口味?|口味(重|浓)"), -0.6, None),
        (re.compile(r"清淡|口味淡|淡一?点"), 0.8, None),
        (re.compile(r"清爽|爽口"), 0.6, None),
    ),
    "sweet": (
        (
            re.compile(r"(别|不要|不能|不)太甜|不(爱|喜欢)吃?太?甜|少(放)?(一)?点?糖|少糖|低糖"),
            -0.8,
            None,
        ),
        (re.compile(r"无糖|不(吃|要|能吃|放)(甜|糖)|别放糖"), -1.0, None),
        (re.compile(r"(偏|爱吃?|喜欢吃?|想吃)甜|甜食|酸甜|甜口"), 0.6, None),
    ),
    "sodium": (
        (re.compile(r"(别|不要|不)太咸|少(放)?(一)?点?盐|少盐|低盐"), -0.8, None),
        (re.compile(r"偏咸|重盐|口重"), 0.6, None),
    ),
    "oil": (
        (re.compile(r"(别|不要|不)太油|少(放)?(一)?点?油|少油|(不要|不|别)太?油腻"), -0.8, None),
        (re.compile(r"重油|偏油|油大"), 0.6, None),
    ),
    "sour": (
        (re.compile(r"(别|不要|不)太酸|不(吃|要|能吃)酸"), -0.8, None),
        (re.compile(r"(偏|爱吃?|喜欢吃?|想吃)酸|酸味|酸甜|酸辣"), 0.6, None),
    ),
}
_TAG_RULES = (
    (re.compile(r"不(喝|能喝|要放|放|能碰|碰)酒|别放酒|忌酒|不含?酒精|酒精过敏"), "alcohol"),
    (re.compile(r"不(吃|能吃|要|碰)生(的|冷|食)|别(做|放|吃)生的"), "raw"),
)
# 口味维度与禁用标签的对应：想吃辣碰上不吃辣才算硬软冲突。
_TASTE_TAG = {"spicy": "spicy"}
_TAG_LABEL = {"spicy": "不辣", "alcohol": "不喝酒", "raw": "不吃生食"}
_TASTE_NAME = {
    "spicy": "辣",
    "light": "清淡",
    "sweet": "甜",
    "sodium": "咸",
    "oil": "油",
    "sour": "酸",
    "umami": "鲜",
}


def _taste(clause: str, data: Data) -> list[_Hit]:
    hits = []
    for dim, rules in _TASTE_RULES.items():
        for pattern, weight, tag in rules:
            if m := pattern.search(clause):
                hits.append(_Hit(f"soft.taste.{dim}", weight, "rule:口味抽取", m.span()))
                if tag is not None:
                    hits.append(_Hit("hard.forbidden_tags", tag, "rule:忌口抽取", m.span()))
                break
    for pattern, tag in _TAG_RULES:
        if m := pattern.search(clause):
            hits.append(_Hit("hard.forbidden_tags", tag, "rule:忌口抽取", m.span()))
    return hits


# ── 结构：人数、餐次、场景、正式度、菜数 ──

_PEOPLE = re.compile(
    rf"一家(?:人)?(?P<home>{_NUM})口"
    rf"|(?P<n>{_NUM})(?:个|位)?(?:人|口人)(?P<ok>吃|用餐|的|份|一起|聚|$)?"
)
_PAIR = re.compile(r"俩|两口子|二人世界")
_SEVERAL = re.compile(r"几(个|位)(人|朋友|客人)|几位|一些(人|朋友|客人)")


def _people(clause: str, data: Data) -> list[_Hit]:
    if m := _PAIR.search(clause):
        return [_Hit("structure.people", (2, "from_phrase"), "rule:人数抽取", m.span())]
    for m in _PEOPLE.finditer(clause):
        n = _to_int(m.group("home") or m.group("n"))
        # 「一个人想吃辣」说的是其中一位，不是人数；「一个人吃」才是。
        if n is None or n < 1 or (n == 1 and not m.group("home") and m.group("ok") is None):
            continue
        return [_Hit("structure.people", (n, "from_phrase"), "rule:人数抽取", m.span())]
    if m := _SEVERAL.search(clause):
        return [
            _Hit(
                "structure.people", (SEVERAL_PEOPLE, "inferred_default"), "rule:人数估计", m.span()
            )
        ]
    return []


_MEALS = (
    ("夜宵", re.compile(r"夜宵|宵夜")),
    ("下午茶", re.compile(r"下午茶")),
    ("早餐", re.compile(r"早餐|早饭|早上|早晨")),
    ("午餐", re.compile(r"午餐|午饭|中饭|中午")),
    ("晚餐", re.compile(r"晚餐|晚饭|晚上|今晚|明晚")),
)
_MEAL_RANK = {slot: i for i, (slot, _) in enumerate(_MEALS)}


def _meal(clause: str, data: Data) -> list[_Hit]:
    return [
        _Hit("structure.meal_slot", slot, "rule:餐次抽取", m.span())
        for slot, pattern in _MEALS
        for m in pattern.finditer(clause)
    ]


_STYLES = (
    ("便当", re.compile(r"带去(公司|单位|学校)|带饭|便当|饭盒|上班带")),
    (
        "宴请",
        re.compile(r"请[^，。]{0,6}?(来家里|来吃饭|吃饭|做客)|请客|宴请|招待|聚餐|待客|一桌菜?"),
    ),
    ("单人简餐", re.compile(r"(我|自己)一个人吃|单人")),
    ("家常", re.compile(r"家常")),
)
_FORMALITY = (
    (2, re.compile(r"(不用|别|不要|不必)太?正式|随便吃|家常")),
    (5, re.compile(r"(很|非常|特别)正式|隆重|高档|上档次")),
    (4, re.compile(r"正式|仪式感|体面|像样")),
)


def _style(clause: str, data: Data) -> list[_Hit]:
    hits = []
    for style, pattern in _STYLES:
        if m := pattern.search(clause):
            hits.append(_Hit("structure.service_style", style, "rule:场景抽取", m.span()))
            break
    for level, pattern in _FORMALITY:
        if m := pattern.search(clause):
            hits.append(_Hit("structure.formality", level, "rule:正式度抽取", m.span()))
            break
    return hits


_ROLE_PLAN = re.compile(rf"(?P<a>{_NUM})(个|道)?菜(?P<b>{_NUM})(个|道)?汤")
_DISH_COUNT = re.compile(rf"(?P<n>{_NUM})(个|道)菜")
_MEAT_VEG = re.compile(rf"(?P<meat>{_NUM})荤(?P<veg>{_NUM})素(?:(?P<soup>{_NUM})汤)?")


def _dishes(clause: str, data: Data) -> list[_Hit]:
    if (
        (m := _MEAT_VEG.search(clause))
        and (meat := _to_int(m.group("meat")))
        and (veg := _to_int(m.group("veg")))
    ):
        # 「一荤一素一汤」：荤素都是热菜，荤素比按用户说的定死（容差 0）。
        soup = _to_int(m.group("soup")) if m.group("soup") else 0
        plan = (("热菜", meat + veg), ("汤羹", soup)) if soup else (("热菜", meat + veg),)
        return [
            _Hit("structure.role_plan", plan, "rule:菜数抽取", m.span()),
            _Hit("structure.meat_veg_ratio", f"{meat}:{veg}", "rule:荤素抽取", m.span()),
        ]
    if (
        (m := _ROLE_PLAN.search(clause))
        and (a := _to_int(m.group("a")))
        and (b := _to_int(m.group("b")))
    ):
        # 「四菜一汤」：角色名沿用契约 §3.5 的「热菜 / 汤羹」。
        plan = (("热菜", a), ("汤羹", b))
        return [_Hit("structure.role_plan", plan, "rule:菜数抽取", m.span())]
    if (m := _DISH_COUNT.search(clause)) and (n := _to_int(m.group("n"))):
        return [_Hit("structure.dish_count", n, "rule:菜数抽取", m.span())]
    return []


# ── 时间与难度 ──

_MINUTES = re.compile(rf"(?P<n>{_NUM})?(个)?(?P<half>半)?(个)?(?P<unit>分钟|小时|钟头)")
_PER_DISH = re.compile(r"每(道|个)菜?|单(道|个)菜|一道菜")
_HARD_TO_MAKE = re.compile(
    r"(别|不要|不想|不能|不用|不愿意?)[^，。]{0,4}?太(难|复杂|麻烦|费事|费劲|折腾)"
    r"|太(难|复杂|麻烦|费事|费劲|折腾)[^，。]{0,3}?(不行|不要|算了|搞不定|做不来)"
)
_EASY = re.compile(r"简单|省事|方便|快手|好做|容易做")


def _time(clause: str, data: Data) -> list[_Hit]:
    for m in _MINUTES.finditer(clause):
        n = _to_int(m.group("n")) if m.group("n") else 0
        if n is None or (not m.group("n") and not m.group("half")):
            continue
        hours = m.group("unit") != "分钟"
        minutes = n * 60 + (30 if m.group("half") else 0) if hours else n
        if minutes >= 1:
            path = "per_dish_max_minutes" if _PER_DISH.search(clause) else "max_minutes"
            return [_Hit(f"time_budget.{path}", minutes, "rule:时长抽取", m.span())]
    return []


def _difficulty(clause: str, data: Data) -> list[_Hit]:
    if m := _HARD_TO_MAKE.search(clause):
        return [_Hit("time_budget.max_difficulty", NOT_TOO_HARD, "rule:难度抽取", m.span())]
    if m := _EASY.search(clause):
        return [_Hit("soft.difficulty_pref", EASY_PREFERENCE, "rule:难度抽取", m.span())]
    return []


# ── 共用、主菜蛋白、现有食材 ──

_SHARED = re.compile(
    r"(大部分|大多|尽量)?食材[^，。]{0,4}?共用|共用[^，。]{0,2}食材|(不想|别|不要)分开做(两套)?|一套食材"
)
_PROTEIN = re.compile(r"主菜[^，。]{0,4}?(考虑|用|选|要|来|做|是)(?P<items>[^，。]+)")
_INVENTORY = re.compile(
    r"(就剩|只剩|还剩|剩下|只有|家里有|冰箱里有)(?P<items>[^，。]+?)(了|这些|而已|$)"
)
_STRICT = re.compile(r"只能用|只用这些|别的没有")


def _shared(clause: str, data: Data) -> list[_Hit]:
    hits = []
    if m := _SHARED.search(clause):
        hits.append(_Hit("shared.prefer_shared_ingredients", True, "rule:共用抽取", m.span()))
    if (m := _PROTEIN.search(clause)) and (items := _split_items(m.group("items"))):
        hits.append(_Hit("shared.main_protein_hint", tuple(items), "rule:主菜蛋白抽取", m.span()))
    return hits


def _inventory(clause: str, data: Data) -> list[_Hit]:
    hits = []
    if (m := _INVENTORY.search(clause)) and (items := _split_items(m.group("items"))):
        names = tuple(data.ingredient_alias.get(x, x) for x in items)
        hits.append(_Hit("inventory.available", names, "rule:食材抽取", m.span()))
    if m := _STRICT.search(clause):
        hits.append(_Hit("inventory.strict", True, "rule:食材抽取", m.span()))
    return hits


# ── 功效、口感 ──

_TEXTURES = (
    ("软烂", re.compile(r"牙口不(太)?好|咬不动|嚼不动|软烂|软一点|烂一点")),
    ("清淡易消化", re.compile(r"胃口不(太)?好|没(什么)?胃口|食欲不(太)?好|好消化|易消化|容易消化")),
)


def _efficacy(clause: str, data: Data) -> list[_Hit]:
    """长词优先，命中过的位置不再给短词（「降血压」不再拆出别的词）。"""
    hits: list[_Hit] = []
    for term in sorted(data.efficacy, key=len, reverse=True):
        start = clause.find(term)
        while start >= 0:
            end = start + len(term)
            if not any(s < end and start < e for s, e in (h.span for h in hits)):
                hits.append(
                    _Hit("soft.efficacy", data.efficacy[term], "rule:功效抽取", (start, end))
                )
            start = clause.find(term, end)
    return sorted(hits, key=lambda h: h.span)


def _texture(clause: str, data: Data) -> list[_Hit]:
    return [
        _Hit("soft.texture", texture, "rule:口感抽取", m.span())
        for texture, pattern in _TEXTURES
        if (m := pattern.search(clause))
    ]


# 「热乎点」：不上凉菜。冷热比写成「冷:热」，0:1 且容差 0。
_HOT = re.compile(r"热乎|热腾腾|热热的|吃点热的|要热的")
# 「想吃面」：契约里没有「想吃的主食」字段，借 inventory.must_use 表示桌上要有面条，
# dialog/patch 会据此换上一道。只认面条，不认面包、面粉。
_NOODLE = re.compile(r"(想吃|要吃|来|吃|下)(一?碗|点|个|份)?(面条|面)(?![包粉点糊团筋饼皮])")


def _dish_wishes(clause: str, data: Data) -> list[_Hit]:
    hits = []
    if m := _HOT.search(clause):
        hits.append(_Hit("structure.cold_hot_ratio", "0:1", "rule:冷热抽取", m.span()))
    if m := _NOODLE.search(clause):
        hits.append(_Hit("inventory.must_use", ("面条",), "rule:主食抽取", m.span()))
    return hits


_EXTRACTORS = (
    _allergy,
    _forbidden,
    _taste,
    _groups,
    _people,
    _meal,
    _style,
    _dishes,
    _time,
    _difficulty,
    _shared,
    _inventory,
    _efficacy,
    _texture,
    _dish_wishes,
)

# 去掉抽到的片段、成员称呼和这些没信息量的词后还剩字，说明这个分句有没听懂的内容。
_FILLER = re.compile(
    r"帮我|给我|替我|麻烦|请|你|我们?|想|要|能不能|可以|吗|吧|呢|呀|啊|哦|嗯|了|的|得|地"
    r"|在家|家里|在|就|能|会|再|也|又|都|但是?|而且|然后|最好"
    r"|安排|推荐|设计|规划|搭配|准备|弄|做|来|配|整体|整|一下|一顿|这顿|那顿|一个|个|顿"
    r"|有点|一点|点|些|稍微|比较|大概|大约|大部分"
    r"|今天|今晚|明天|最近|周末|中午|晚上|早上|上午|下午|现在|口味"
    r"|吃啥|吃什么|吃饭|吃|饭|啥|什么|好|合适|有没有|那种|这种|还能|怎么|如何"
    r"|左右|以内|之内|内|别|不要|不|超过|总共|一共|搞定"
    r"|[，,。.！!？?、~～\s\d]"
)


def _leftover(clause: str, spans: list[tuple[int, int]]) -> str:
    chars = list(clause)
    for start, end in spans:
        chars[start:end] = "，" * (end - start)
    rest = _SOMEONE.sub("，", _ROLE.sub("，", "".join(chars)))
    return _FILLER.sub("", rest)


# ── 合并 ─────────────────────────────────────────────────────────────────


@dataclass
class _Merge:
    """一次合并的工作区。stack 是本轮的深拷贝，原地改。"""

    stack: ConstraintStack
    turn: int
    data: Data
    conflicts: list[Conflict] = field(default_factory=list)
    # 本轮写过的口味维度、本轮新加的禁用标签：区分冲突发生在同一轮还是跨轮。
    tastes_now: set[str] = field(default_factory=set)
    tags_now: set[str] = field(default_factory=set)
    # 本轮已经记过硬软冲突的口味维度，不再重复记软软冲突。
    blocked: set[str] = field(default_factory=set)

    def note(self, path: str, utterance: str | None, via: str) -> None:
        self.stack.provenance[path] = ProvenanceEntry(turn=self.turn, utterance=utterance, via=via)

    def conflict(
        self, kind: ConflictKind, parties: list[str], resolution: ConflictResolution, note: str
    ) -> None:
        number = len(self.stack.conflicts) + len(self.conflicts) + 1
        self.conflicts.append(
            Conflict(
                conflict_id=f"c{number}",
                kind=kind,
                parties=parties,
                detected_at_turn=self.turn,
                resolution=resolution,
                resolution_note=note,
                must_surface=True,
            )
        )


def initial_stack(
    profile_id: Any,
    *,
    session_id: str,
    trace_id: str,
    now: str,
    source_mode: SourceMode = "explicit",
    data: Data | None = None,
) -> ConstraintStack:
    """第 1 轮的栈，只含档案里的条件。编号无效或档案不存在时按无档案处理（契约 §3.2、§7.2）。"""
    data = data or load_data()
    meta = SessionMeta(
        session_id=session_id,
        turn=1,
        trace_id=trace_id,
        source_mode=source_mode,
        created_at=now,
        updated_at=now,
    )
    stack = ConstraintStack(meta=meta)
    # 编号只认 JSON 整数，布尔值、字符串、小数都不认（契约 §3.2）。
    valid = isinstance(profile_id, int) and not isinstance(profile_id, bool)
    profile = data.profiles.get(profile_id) if valid and 1 <= profile_id <= 50 else None
    if profile is None:
        return stack

    stack.profile_ref = ProfileRef(
        profile_id=profile_id,
        bound=True,
        fallback_used=False,
        raw_fields_seen=[k for k in profile if k != "id"],
    )
    ctx = _Merge(stack, 1, data)
    name, values = _profile_values(profile, "allergens")
    for raw in values:
        _add_allergen(ctx, raw, None, f"profile.{name}")
    name, values = _profile_values(profile, "forbidden")
    for raw in values:
        _add_forbidden(ctx, raw, None, f"profile.{name}")
    name, values = _profile_values(profile, "groups")
    for group in values:
        _add_group(ctx, group, None, f"{name}:{group}")
    name, values = _profile_values(profile, "taste")
    for raw in values:
        for hit in _taste(raw, data):
            if hit.path == "hard.forbidden_tags":
                _add_tag(ctx, hit.value, None, f"profile.{name}")
            else:
                _set_taste(
                    ctx, hit.path.removeprefix("soft.taste."), hit.value, f"profile.{name}:{raw}"
                )
                ctx.note(hit.path, None, f"profile.{name}")
    name, values = _profile_values(profile, "efficacy")
    for raw in values:
        _append_soft(ctx, "efficacy", data.efficacy.get(raw, raw), None, f"profile.{name}")
    stack.conflicts = ctx.conflicts
    return stack


def merge(
    stack: ConstraintStack,
    patch: ConstraintPatch,
    *,
    turn: int,
    now: str,
    data: Data | None = None,
) -> ConstraintStack:
    """把本轮抽到的条件合并进栈。返回新栈，不改传入的栈。

    turn 是本轮轮次。第 1 轮的话和档案一起算第 1 轮（契约 §7.1），所以允许等于 stack.meta.turn。
    """
    if turn < stack.meta.turn:
        raise ValueError(f"轮次不能倒退：栈在第 {stack.meta.turn} 轮，传入第 {turn} 轮")
    data = data or load_data()
    new = stack.model_copy(deep=True)
    new.meta.turn = turn
    new.meta.updated_at = now
    ctx = _Merge(new, turn, data)

    # 先合并硬约束，后面的软诉求才能和本轮新加的硬约束比较。
    for f in patch.found:
        if f.path.startswith("hard."):
            _merge_hard(ctx, f)
    for f in patch.found:
        if not f.path.startswith("hard."):
            _merge_other(ctx, f)
    _merge_members(ctx, patch.found)
    _estimate_people(ctx, patch)
    _drop_unsafe_items(ctx)
    _resolve_opposed_tastes(ctx)
    if patch.unresolved:
        ctx.note(f"unresolved.{turn}", "；".join(patch.unresolved), "unresolved")
    new.conflicts = [*new.conflicts, *ctx.conflicts]
    return new


def update(
    stack: ConstraintStack,
    utterance: str,
    *,
    turn: int,
    now: str,
    data: Data | None = None,
) -> ConstraintStack:
    """会话层每轮调用：抽取本句条件并合并，得到交给 dialog/patch 的 after。"""
    data = data or load_data()
    return merge(stack, extract(utterance, data), turn=turn, now=now, data=data)


# ── 硬约束 ──


def _merge_hard(ctx: _Merge, f: Found) -> None:
    if f.path == "hard.allergens":
        _add_allergen(ctx, f.value, f.clause, f.via)
    elif f.path == "hard.forbidden_ingredients":
        _add_forbidden(ctx, f.value, f.clause, f.via)
    elif f.path == "hard.forbidden_tags":
        _add_tag(ctx, f.value, f.clause, f.via)
    elif f.path == "hard.clinical":
        _add_group(ctx, f.value, f.clause, f"第{ctx.turn}轮:{f.clause}")


def _add_allergen(ctx: _Merge, raw: str, utterance: str | None, via: str) -> None:
    hard = ctx.stack.hard
    atoms = expand_allergens([raw], ctx.data)
    if raw in hard.allergen_source and set(atoms) <= set(hard.allergens):
        return
    hard.allergens = sorted({*hard.allergens, *atoms})
    if raw not in hard.allergen_source:
        hard.allergen_source = [*hard.allergen_source, raw]
    ctx.note(f"hard.allergens.{raw}", utterance, via)


def _add_forbidden(ctx: _Merge, raw: str, utterance: str | None, via: str) -> None:
    hard = ctx.stack.hard
    for name in _ingredient_names(raw, ctx.data):
        if name not in hard.forbidden_ingredients:
            hard.forbidden_ingredients = [*hard.forbidden_ingredients, name]
            ctx.note(f"hard.forbidden_ingredients.{name}", utterance, via)


def _add_tag(ctx: _Merge, tag: str, utterance: str | None, via: str) -> None:
    hard = ctx.stack.hard
    if tag not in hard.forbidden_tags:
        hard.forbidden_tags = [*hard.forbidden_tags, tag]
        ctx.tags_now.add(tag)
        ctx.note(f"hard.forbidden_tags.{tag}", utterance, via)


def _add_group(ctx: _Merge, group: str, utterance: str | None, source: str) -> None:
    rule = ctx.data.clinical_map.get(group, GroupRule())
    via = f"clinical_map:{group}"
    for dim, level in rule.clinical.items():
        _add_clinical(ctx, dim, level, source, utterance, via)
    for raw in rule.forbidden_ingredients:
        _add_forbidden(ctx, raw, utterance, via)
    for tag in rule.forbidden_tags:
        _add_tag(ctx, tag, utterance, via)


# 降低方向的强度。high 是另一个方向，和它们之间不能自动互换。
_LOWER_RANK = {"normal": 0, "low": 1, "strict_low": 2}
_CLINICAL_NAME = {
    "sodium": "钠",
    "sugar": "糖",
    "purine": "嘌呤",
    "fat": "脂肪",
    "protein": "蛋白质",
    "fiber": "膳食纤维",
}
_LEVEL_NAME = {"normal": "正常", "low": "低", "strict_low": "严格低", "high": "高"}


def _add_clinical(
    ctx: _Merge, dim: str, level: ClinicalLevel, source: str, utterance: str | None, via: str
) -> None:
    """同方向加强才接受；放宽或反向保留原要求并记 hard_hard（契约 §6.1、§3.10）。"""
    hard = ctx.stack.hard
    old = hard.clinical.get(dim)
    if old == level:
        return
    stronger = old in _LOWER_RANK and level in _LOWER_RANK and _LOWER_RANK[level] > _LOWER_RANK[old]
    if old is None or stronger:
        hard.clinical = {**hard.clinical, dim: level}
        hard.clinical_source = {**hard.clinical_source, dim: source}
        ctx.note(f"hard.clinical.{dim}", utterance, via)
        return
    name = _CLINICAL_NAME.get(dim, dim)
    ctx.conflict(
        "hard_hard",
        [f"hard.clinical.{dim}:{old}", f"{source}:{level}"],
        "explained",
        f"{name}已按「{_LEVEL_NAME[old]}{name}」控制（{hard.clinical_source.get(dim, '已有要求')}），"
        f"「{source}」要求「{_LEVEL_NAME[level]}{name}」，两者不一致；先保留原要求，需要调整请明确告诉我。",
    )


# ── 软偏好与其余字段 ──


def _merge_other(ctx: _Merge, f: Found) -> None:
    if f.path.startswith("soft.taste."):
        _merge_taste(ctx, f, f.path.removeprefix("soft.taste."))
        return
    if f.path in ("soft.efficacy", "soft.texture"):
        _append_soft(ctx, f.path.removeprefix("soft."), f.value, f.clause, f.via)
        return
    section_name, attr = f.path.split(".", 1)
    section = getattr(ctx.stack, section_name)
    value = f.value
    if f.path == "structure.people":
        value, source = value
        value = min(max(value, 1), MAX_PEOPLE)
        section.people_source = source
    elif f.path == "structure.role_plan":
        value = dict(value)
        # 契约 §6 第 4 条：dish_count 以 role_plan 为准。
        section.dish_count = sum(value.values())
        ctx.note("structure.dish_count", f.clause, f.via)
    elif f.path in ("structure.meat_veg_ratio", "structure.cold_hot_ratio"):
        # 用户点名的比例要照做，不留容差。
        value = RatioTarget(target=value, tolerance=0)
    elif isinstance(value, tuple):
        value = list(value)
    setattr(section, attr, value)
    ctx.note(f.path, f.clause, f.via)


def _estimate_people(ctx: _Merge, patch: ConstraintPatch) -> None:
    """提到家人又没说几个人：至少按「成员数 + 我」估。用户说过具体人数就不动。"""
    structure = ctx.stack.structure
    if structure.people_source != "inferred_default":
        return
    roles = {m.role for m in structure.audience_members} | set(patch.roles)
    estimate = min(len(roles) + 1, MAX_PEOPLE)
    if roles and estimate > structure.people:
        structure.people = estimate
        ctx.note("structure.people", patch.utterance, "rule:人数估计(成员数+1)")


def _append_soft(ctx: _Merge, attr: str, value: str, utterance: str | None, via: str) -> None:
    soft = ctx.stack.soft
    items = getattr(soft, attr)
    if value not in items:
        setattr(soft, attr, [*items, value])
        ctx.note(f"soft.{attr}.{value}", utterance, via)


def _merge_taste(ctx: _Merge, f: Found, dim: str) -> None:
    soft, turn = ctx.stack.soft, ctx.turn
    weight = f.value
    name = _TASTE_NAME.get(dim, dim)
    wish = f"第{turn}轮诉求:{f.clause}"

    tag = _TASTE_TAG.get(dim)
    if weight > 0 and tag in ctx.stack.hard.forbidden_tags:
        # 硬约束压制软偏好：保留 hard，这条诉求不写进 soft（§3.10 hard_soft）。
        if tag in ctx.tags_now and (f.role or f.someone):
            note = f"为兼顾不吃{name}的一方，整桌不做{name}味菜，另附辣椒蘸碟供喜{name}者添加"
        else:
            note = f"已记下「{_TAG_LABEL[tag]}」的要求，这次仍按{_TAG_LABEL[tag]}安排，没有采用「{f.clause}」。"
        ctx.conflict("hard_soft", [f"hard.forbidden_tags:{tag}", wish], "explained", note)
        ctx.blocked.add(dim)
        return

    old = soft.taste.get(dim)
    opposite = old is not None and old * weight < 0
    if opposite and min(abs(old), abs(weight)) >= STRONG_PREFERENCE and dim not in ctx.blocked:
        parties = [f"soft.taste.{dim}:{old:.1f}", wish]
        if dim in ctx.tastes_now:
            # 同一轮里两人一个要一个不要：没有「最新」可言，照顾不要的一方。
            note = f"同桌对{name}的要求相反，先按少{name}安排。"
            ctx.conflict("soft_soft", parties, "explained", note)
            if weight > old:
                return
        else:
            note = f"「{f.clause}」和之前的{name}口味偏好相反，已按最新要求调整。"
            ctx.conflict("soft_soft", parties, "auto_resolved_latest_wins", note)
    _set_taste(ctx, dim, weight, f"第{turn}轮'{f.clause}'")
    ctx.note(f.path, f.clause, f.via)


def _set_taste(ctx: _Merge, dim: str, weight: float, source: str) -> None:
    soft = ctx.stack.soft
    soft.taste = {**soft.taste, dim: weight}
    soft.taste_source = {**soft.taste_source, dim: f"{weight:.1f} ← {source}"}
    ctx.tastes_now.add(dim)


# 不能同时成立的两种口味：要辣 vs 清淡（契约 §3.10 soft_soft 的例子）。
_OPPOSED_TASTES = (("spicy", "light"),)
_TASTE_WANT = {"spicy": "吃辣", "light": "清淡"}


def _resolve_opposed_tastes(ctx: _Merge) -> None:
    soft = ctx.stack.soft
    for a, b in _OPPOSED_TASTES:
        if soft.taste.get(a, 0) < STRONG_PREFERENCE or soft.taste.get(b, 0) < STRONG_PREFERENCE:
            continue
        a_now, b_now = a in ctx.tastes_now, b in ctx.tastes_now
        parties = [f"soft.taste.{a}:{soft.taste[a]:.1f}", f"soft.taste.{b}:{soft.taste[b]:.1f}"]
        if a_now and b_now:
            note = f"同时提到{_TASTE_WANT[a]}和{_TASTE_WANT[b]}，先兼顾两者，口味不合适请告诉我。"
            ctx.conflict("soft_soft", parties, "explained", note)
            continue
        if not (a_now or b_now):
            continue
        latest, older = (a, b) if a_now else (b, a)
        note = f"按最新要求{_TASTE_WANT[latest]}，不再按{_TASTE_WANT[older]}安排。"
        ctx.conflict("soft_soft", parties, "auto_resolved_latest_wins", note)
        soft.taste = {k: v for k, v in soft.taste.items() if k != older}
        soft.taste_source = {k: v for k, v in soft.taste_source.items() if k != older}
        ctx.stack.provenance.pop(f"soft.taste.{older}", None)


def _merge_members(ctx: _Merge, found: tuple[Found, ...]) -> None:
    """成员只按对话里提到、且带条件的填（契约 §3.5）；同一成员的条件累加。"""
    roles = list(dict.fromkeys(f.role for f in found if f.role))
    for role in roles:
        mine = [(f, label) for f in found if f.role == role and (label := _member_label(f))]
        if not mine:
            continue
        labels = list(dict.fromkeys(label for _, label in mine))
        members = list(ctx.stack.structure.audience_members)
        index = next((i for i, m in enumerate(members) if m.role == role), None)
        if index is None:
            members.append(AudienceMember(role=role, constraints=labels, source_turn=ctx.turn))
        else:
            old = members[index]
            extra = [x for x in labels if x not in old.constraints]
            members[index] = old.model_copy(update={"constraints": [*old.constraints, *extra]})
        ctx.stack.structure.audience_members = members
        ctx.note(f"structure.audience_members.{role}", mine[0][0].clause, "rule:成员抽取")


def _member_label(f: Found) -> str | None:
    if f.path == "hard.forbidden_tags":
        return _TAG_LABEL.get(f.value)
    if f.path == "hard.allergens":
        return f"{f.value}过敏"
    if f.path == "hard.forbidden_ingredients":
        return f"不吃{f.value}"
    if f.path in ("hard.clinical", "soft.texture"):
        return f.value
    return None


_CHECKED_ITEMS = (
    ("shared", "main_protein_hint", "主菜"),
    ("inventory", "must_use", "必用食材"),
    ("inventory", "available", "现有食材"),
)


def _drop_unsafe_items(ctx: _Merge) -> None:
    """主菜、现有食材里有过敏或忌口的东西：去掉并记 hard_soft。过敏晚于主菜提出时同样生效。"""
    for section_name, attr, label in _CHECKED_ITEMS:
        section = getattr(ctx.stack, section_name)
        items = getattr(section, attr)
        keep = []
        for item in items:
            hit = _hard_hit(ctx, item)
            if hit is None:
                keep.append(item)
                continue
            ctx.conflict(
                "hard_soft",
                [hit, f"{section_name}.{attr}:{item}"],
                "explained",
                f"「{item}」在过敏或忌口清单里，{label}不考虑它。",
            )
        if len(keep) != len(items):
            setattr(section, attr, keep)


def _hard_hit(ctx: _Merge, item: str) -> str | None:
    hard = ctx.stack.hard
    for atom in expand_allergens([item], ctx.data):
        if atom in hard.allergens:
            return f"hard.allergens:{atom}"
    for name in _ingredient_names(item, ctx.data):
        if name in hard.forbidden_ingredients:
            return f"hard.forbidden_ingredients:{name}"
    return None
