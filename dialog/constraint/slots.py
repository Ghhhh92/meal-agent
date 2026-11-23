"""槽位：从一句话里抽条件，得到 ConstraintPatch。不碰约束栈。

一条抽取规则只管一类字段（过敏、忌口、口味、人群、人数、餐次……），全部登记在 _EXTRACTORS。
判断不出来的分句原样放进 ConstraintPatch.unresolved，由合并时记进 provenance（契约 §5.1 不阻塞）。
"""

import json
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from dialog.constraint.lexicon import Data, load_data
from verify.diet import load_diet_classes

# 「几个人」没说具体数：先按 4 人出方案，people_source 记为 inferred_default，生成层照常说明。
SEVERAL_PEOPLE = 4
# 「别太难做」「太麻烦的不行」→ max_difficulty 3（契约 §7.1 第 4 轮）；「简单点」→ 偏好 2。
NOT_TOO_HARD = 3
EASY_PREFERENCE = 2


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
    allergy_unconfirmed: bool = False
    unknown_must_use: tuple[str, ...] = ()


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
    allergy_unconfirmed = False
    unknown_must_use: list[str] = []
    for clause in _clauses(text):
        roles += _ROLE.findall(clause)
        hits = [h for extractor in _EXTRACTORS for h in extractor(clause, data)]
        role = m.group() if (m := _ROLE.search(clause)) else None
        someone = bool(_SOMEONE.search(clause))
        for h in hits:
            if h.path == "allergy_unconfirmed":
                allergy_unconfirmed = True
                continue
            if h.path == "unknown_must_use":
                unknown_must_use.extend(h.value)
                continue
            item = Found(h.path, h.value, clause, h.via, role, someone)
            (meals if h.path == "structure.meal_slot" else found).append(item)
        if _leftover(clause, [h.span for h in hits]):
            unresolved.append(clause)
    if meals:
        found.append(min(meals, key=lambda f: _MEAL_RANK[f.value]))
    return ConstraintPatch(
        text, tuple(found), tuple(unresolved), tuple(dict.fromkeys(roles)),
        allergy_unconfirmed, tuple(dict.fromkeys(unknown_must_use)),
    )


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


@cache
def _compound_items() -> dict[str, tuple[str, ...]]:
    """连写忌口词表（葱蒜 → 葱+蒜）。词表在 data/lexicons/，代码里不写词。"""
    path = Path(__file__).resolve().parents[2] / "data/lexicons/item_compounds.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {key: tuple(value) for key, value in raw.items() if isinstance(value, list)}


def _split_items(text: str) -> list[str]:
    parts = [s for s in (_TRAILING.sub("", p.strip()) for p in _LIST_SEP.split(text)) if s]
    expanded: list[str] = []
    for part in parts:
        # 「不要葱蒜」会被整体抽成一个词，词典里查不到就整句失效。
        # 切不出已知食材时保持原样，不硬猜。
        compound = _compound_items().get(part)
        expanded.extend(compound) if compound else expanded.append(part)
    return expanded


# 成员与不具名的一方。成员只用来记 audience_members，不改变条件本身。
_ROLES = (
    r"小孩|孩子|宝宝|儿子|女儿|老人|爷爷|奶奶|外公|外婆|爸爸|妈妈|老公|老婆|爱人|对象"
    r"|朋友|客人|同事|室友"
)
_ROLE = re.compile(_ROLES)
_SOMEONE = re.compile(r"另一?个人|一个人|有人|另一位|一位|其中一?个")

# ── 硬约束：过敏、忌口、禁用标签、人群 ──

_ALLERGY = re.compile(r"(?P<x>[^：:]*?)过敏")
_ALLERGY_LABEL = re.compile(r"过敏(?:食材|原|的食材)\s*(?:是|为)?\s*[：:]?\s*(?P<x>.*)")
_NOT_ALLERGIC = re.compile(r"(?:不|不会|(?:没有?|无)(?:任何)?(?:食物|饮食)?)$")
_NO_ALLERGIES = {"无", "没有", "暂无", "无过敏"}
# 过敏原前面的主语和口头语：「对了我」「还有我老婆对」「哦我对」。没去干净会把整串当成过敏原，
# 过滤时匹配不上任何菜，等于过敏原丢了。
_SUBJECT = re.compile(
    r"^(?:对了|还有|另外|此外|而且|并且|然后|顺便说?一?下?|补充一?下|忘了说|刚想起来"
    r"|其实|就是|那个|但是?|不过|只是|又|也"
    rf"|哦|噢|喔|啊|嗯|呃|哎|诶|我家|我们?|他们?|她们?|家里人?|{_ROLES}|的)*(?:对|吃)?"
)


def _allergy(clause: str, data: Data) -> list[_Hit]:
    hits = []
    label = _ALLERGY_LABEL.search(clause)
    for match in _ALLERGY.finditer(clause, 0, label.start() if label else len(clause)):
        phrase = match["x"].strip()
        if not _NOT_ALLERGIC.search(phrase):
            items = _SUBJECT.sub("", phrase).removesuffix("也").removesuffix("都")
            hits.extend(_allergy_items(items, match.span(), data))
    if label and label["x"].strip() not in _NO_ALLERGIES:
        hits.extend(_allergy_items(label["x"], label.span(), data))
    return hits


def _allergy_items(phrase: str, span: tuple[int, int], data: Data) -> list[_Hit]:
    items = _food_items(phrase, data)
    known = []
    for item in items:
        if not _known_ingredient(item, data) and "对" in item:
            item = item.rsplit("对", 1)[-1].strip()
        if _known_ingredient(item, data):
            if item not in data.allergen_alias and item not in data.allergen_expansion:
                item = data.ingredient_alias.get(item, item)
            known.append(item)
    hits = [_Hit("hard.allergens", item, "rule:过敏抽取", span) for item in known]
    if not items or len(known) < len(items):
        hits.append(_Hit("allergy_unconfirmed", True, "rule:过敏抽取", span))
    return hits


# 「避开海鲜」和「不吃海鲜」是同一件事，此前只有后者能抽到，前者被整句忽略
# （分句落进 unresolved，方案里照出海鲜）。这里把一批"回避类"说法收进同一通道。
# 「忌 / 忌口」放在最后：正则择前优先，「忌口」要能被自己的分支先匹配到。
_FORBID = re.compile(
    r"(?:避开|不吃|不能吃|不要吃|吃不了|别吃|不碰|不能碰|不要放|别放|不放|忌口|忌)"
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


def _diet(clause: str, data: Data) -> list[_Hit]:
    hits = []
    for tag, diet in load_diet_classes().items():
        for phrase in diet.phrases:
            start = clause.find(phrase)
            if start >= 0 and not re.search(r"(?:不需要|不用|不要|(?:不是|不必|非))$", clause[:start]):
                hits.append(_Hit("hard.forbidden_tags", tag, "rule:饮食类别", (start, start + len(phrase))))
                break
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
TASTE_TAG = {"spicy": "spicy"}
TAG_LABEL = {"spicy": "不辣", "alcohol": "不喝酒", "raw": "不吃生食"}
TASTE_NAME = {
    "spicy": "辣",
    "light": "清淡",
    "sweet": "甜",
    "sodium": "咸",
    "oil": "油",
    "sour": "酸",
    "umami": "鲜",
}


def taste_hits(clause: str, data: Data) -> list[_Hit]:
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
# 「把第二道菜换掉」里的「二道菜」是指代，不是菜数；后接换/改时同理。
_DISH_COUNT = re.compile(rf"(?<!第)(?P<n>{_NUM})(个|道)菜")
_SWAP_AFTER = re.compile(r"(?:换成|换掉|换个|换一|换|改|替|不要|不喜欢)")
# 「再加一道菜」「加个汤」「少一个菜」说的是增减，不是总数：按总数理解会把 3 道菜砍成 1 道。
# 值是 (角色, 增减数)，角色为 None 表示没说类别；合并时按当前方案的菜数换算。
_KINDS = r"(?P<kind>菜|汤|羹|凉菜|冷菜|主食|米饭|甜点|甜品)"
_ADD_DISH = re.compile(
    rf"(?:再|多)?(?:加|添|补|再来|多来|再做|多做)(?P<n>{_NUM})?(?:个|道|份|碗|盘)?{_KINDS}"
)
_LESS_DISH = re.compile(
    rf"(?:少|减|减少|去掉|删掉|撤掉|拿掉)(?P<n>{_NUM})(?:个|道|份|碗|盘){_KINDS}"
)
KIND_ROLE = {
    "汤": "汤羹",
    "羹": "汤羹",
    "凉菜": "凉菜",
    "冷菜": "凉菜",
    "主食": "主食",
    "米饭": "主食",
}
KIND_ROLE |= {"甜点": "甜点", "甜品": "甜点"}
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
    for pattern, sign in ((_ADD_DISH, 1), (_LESS_DISH, -1)):
        if m := pattern.search(clause):
            n = _to_int(m.group("n")) if m.group("n") else 1
            if n:
                role = KIND_ROLE.get(m.group("kind"))
                return [_Hit("structure.dish_delta", (role, sign * n), "rule:菜数增减", m.span())]
    # 序数指代（第二道菜）与换菜语境（两道菜换掉）都不是在说总数。
    if (
        (m := _DISH_COUNT.search(clause))
        and (n := _to_int(m.group("n")))
        and not _SWAP_AFTER.match(clause[m.end() :])
    ):
        return [_Hit("structure.dish_count", n, "rule:菜数抽取", m.span())]
    return []


# ── 时间与难度 ──

_MINUTES = re.compile(rf"(?P<n>{_NUM})?(个)?(?P<half>半)?(个)?(?P<unit>分钟|小时|钟头)")
_PER_DISH = re.compile(r"每(道|个)菜?|单(道|个)菜|一道菜")
_NO_PREP = re.compile(r"(?:没有|没|未)提前(?:备料|准备)|来不及(?:腌制?|备料)|现在就要做|马上做")
_HARD_TO_MAKE = re.compile(
    r"(别|不要|不想|不能|不用|不愿意?)[^，。]{0,4}?太(难|复杂|麻烦|费事|费劲|折腾)"
    r"|太(难|复杂|麻烦|费事|费劲|折腾)[^，。]{0,3}?(不行|不要|算了|搞不定|做不来)"
)
_EASY = re.compile(r"简单|省事|方便|快手|好做|容易做")


def _time(clause: str, data: Data) -> list[_Hit]:
    hits = []
    if prep := _NO_PREP.search(clause):
        hits.append(_Hit("time_budget.prep_ahead_ok", False, "rule:备料抽取", prep.span()))
    for m in _MINUTES.finditer(clause):
        n = _to_int(m.group("n")) if m.group("n") else 0
        if n is None or (not m.group("n") and not m.group("half")):
            continue
        hours = m.group("unit") != "分钟"
        minutes = n * 60 + (30 if m.group("half") else 0) if hours else n
        if minutes >= 1:
            path = "per_dish_max_minutes" if _PER_DISH.search(clause) else "max_minutes"
            hits.append(_Hit(f"time_budget.{path}", minutes, "rule:时长抽取", m.span()))
            break
    return hits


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
# 「就剩」「只有」本身就是说别的没有了；「还剩」「家里有」不排除别的食材。
_ONLY = ("就剩", "只剩", "只有")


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
        if m.group(1) in _ONLY:
            hits.append(_Hit("inventory.strict", True, "rule:食材抽取", m.span()))
    if (m := _STRICT.search(clause)) and not any(h.path == "inventory.strict" for h in hits):
        hits.append(_Hit("inventory.strict", True, "rule:食材抽取", m.span()))
    return hits


_MUST = re.compile(
    r"(?:必须(?:要)?(?:用|做|放|加|有)|一定(?:得|要)(?:用|有|放|加|做)|得有|要放)"
    r"(?:上)?(?:一[道份盘])?(?P<items>[一-鿿、/\w \t]+)"
)
_INGREDIENT_REPLACEMENT = re.compile(r"^(?:含有?|带有?|放了?|用|加了?|有)(?P<items>[一-鿿、]+?)的(?:一道)?菜$")


def _food_items(text: str, data: Data) -> list[str]:
    text = text.strip()
    return [text] if _known_ingredient(text, data) else _split_items(text)


def _recognized_ingredients(text: str, data: Data) -> tuple[str, ...]:
    return tuple(
        data.ingredient_alias.get(item, item)
        for item in _food_items(text, data)
        if _known_ingredient(item, data)
    )


def replacement_ingredients(text: str) -> tuple[str, ...]:
    match = _INGREDIENT_REPLACEMENT.fullmatch(text)
    return _recognized_ingredients(match["items"], load_data()) if match else ()


def _must_use(clause: str, data: Data) -> list[_Hit]:
    hits = []
    for match in _MUST.finditer(clause):
        if re.search(r"(?:不|没|无需)$", clause[:match.start()]):
            continue
        phrase = match["items"].strip().removesuffix("做菜").removesuffix("做")
        items = _food_items(phrase, data)
        known = tuple(data.ingredient_alias.get(item, item) for item in items if _known_ingredient(item, data))
        unknown = tuple(item for item in items if not _known_ingredient(item, data))
        if known:
            hits.append(_Hit("inventory.must_use", known, "rule:必用食材", match.span()))
        if unknown:
            hits.append(_Hit("unknown_must_use", unknown, "rule:必用食材", match.span()))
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
    _diet,
    taste_hits,
    _groups,
    _people,
    _meal,
    _style,
    _dishes,
    _time,
    _difficulty,
    _shared,
    _inventory,
    _must_use,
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
    # 「改成四个人」：人数抽到了，「改成」不该让整句进未解析。「要能当正餐」就是默认的整顿饭。
    r"|改成|改为|变成|能当正餐|当正餐|正餐"
    r"|[，,。.！!？?、~～\s\d]"
)


def _leftover(clause: str, spans: list[tuple[int, int]]) -> str:
    chars = list(clause)
    for start, end in spans:
        chars[start:end] = "，" * (end - start)
    rest = _SOMEONE.sub("，", _ROLE.sub("，", "".join(chars)))
    return _FILLER.sub("", rest)
