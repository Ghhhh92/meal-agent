"""意图路由：判断用户最新一句话属于六类交互中的哪一类。

六类及其 patch 语义见 contracts/constraint_stack.md §5，本模块只给出类别，
不改约束栈；「约束栈怎么变」等 C 冻结 solver/schema.py 后在 dialog/patch 里做。

判断顺序（先命中先返回）：

    已有方案时：回溯 → 方案否定 → 局部替换 → 需求矛盾 → 约束追加
    还没方案时：需求矛盾 → 模糊追问 → 约束追加

没有方案时不可能「回溯 / 否定 / 替换」，所以这三类只在已有方案时判断。

两个刻意的取舍：

    1. 判断不出来一律归「约束追加」（架构文档 §3.2.1 L1 会话的降级口径）。
       约束追加即使没抽到约束，也只是按默认值出方案，不会丢信息。
    2. 「模糊追问」反过来判：把寒暄、餐次这类没信息量的词删掉，删完什么都不剩才算。
       这样遇到没见过的说法会落到约束追加，而不是被当成模糊追问、把用户说的条件扔掉。

需求矛盾只认「同一句话里两个人对同一样东西一个要一个不要」这种明确说法。
跨轮次、跨字段的矛盾要在约束层比较才能发现，归 C 的求解器写 conflicts。
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from dialog.constraint.slots import replacement_ingredients

try:  # Python 3.11+
    from enum import StrEnum
except ImportError:  # Python 3.10：StrEnum 是 3.11 新增，服务器运行环境就是 3.10
    from enum import Enum

    class StrEnum(str, Enum):  # noqa: UP042 - 3.10 兼容垫片，实现照抄 3.11 的 enum.StrEnum
        __str__ = str.__str__


class Intent(StrEnum):
    CONSTRAINT_APPEND = "constraint_append"
    PARTIAL_REPLACE = "partial_replace"
    PLAN_REJECT = "plan_reject"
    CLARIFY = "clarify"
    CHECK = "check"
    CONFLICT_RESOLVE = "conflict_resolve"
    ROLLBACK = "rollback"


@dataclass(frozen=True)
class Route:
    intent: Intent
    # 命中的规则名，写日志和排查误判用；走默认分支时为 "default"。
    rule: str
    # 局部替换时，用户想换掉的对象：方案里的菜名，或「那个汤」这类指代。其他意图为 None。
    target: str | None = None
    # 局部替换时，用户点名要换成的菜（「把汤换成冬瓜汤」里的冬瓜汤）。没说或说的是条件时为 None。
    replacement: str | None = None
    ingredients: tuple[str, ...] = ()


def route(utterance: str, plan_dishes: Sequence[str] = ()) -> Route:
    """plan_dishes 是当前方案里的菜名；为空表示这段对话还没出过方案。"""
    text = _normalize(utterance)
    if _RESTORE.search(text):
        return Route(Intent.ROLLBACK, "rollback")
    if _CHECK.search(text):
        return Route(Intent.CHECK, "check_requirements")

    if plan_dishes:
        if _ROLLBACK.search(text):
            return Route(Intent.ROLLBACK, "rollback")
        if _REJECT_WHOLE.search(text) or _REJECT_REDO.search(text):
            return Route(Intent.PLAN_REJECT, "reject_whole")
        target = _replace_target(text, plan_dishes)
        if target is not None:
            replacement = _replacement(text)
            ingredients = replacement_ingredients(replacement) if replacement else ()
            return Route(Intent.PARTIAL_REPLACE, "replace", target, None if ingredients else replacement, ingredients)

    if _is_conflict(text):
        return Route(Intent.CONFLICT_RESOLVE, "opposite_preferences")

    if not plan_dishes and not _FILLER.sub("", text):
        return Route(Intent.CLARIFY, "no_information")

    return Route(Intent.CONSTRAINT_APPEND, "default")


# ── 回溯 ─────────────────────────────────────────────────────────────────

_EARLIER = r"(之前|刚才|刚刚|原来|上一个|上一版|上个|上次|第一个|第一版|最开始|一开始)"
_RESTORE = re.compile(
    rf"^(?:请|帮我)?(?:(?:恢复|还原)(?:到|成)?(?:{_EARLIER}|最初那版)"
    r"|撤销(?:刚才|刚刚|上一次|上次|这次)?(?:的)?(?:换菜|修改|调整)?)(?:方案|那样)?(?:吧|。|！|!)?$"
)
_CHECK = re.compile(
    r"(?:^|[，,。？！?!])\s*(?:请|帮我|再)?(?:检查|核对|复查)(?:一下)?"
    r"|^(?:是不是|是否)(?:都)?满足|^为什么推荐|请给出[^。？！]*时间安排"
)
_ROLLBACK = re.compile(
    rf"(还是|就)想?(按|用|要|选|回到)?{_EARLIER}"
    rf"|回到{_EARLIER}"
    r"|(换|改|退)回(去|来|到|之前|原来)"
    # 「算了按刚才那样」。后面跟「说」的不算：「按刚才说的，不要辣」是重申条件，不是回到旧方案。
    rf"|(按|照|用)着?{_EARLIER}(?!说|讲|提|(?:那|这)?些食材|(?:的)?食材)"
    rf"|{_EARLIER}(那个|那套|那桌|那版|的)?(方案)?(挺好|更好|比较好|不错|好点)"
)

# ── 方案否定（整桌）─────────────────────────────────────────────────────

# 否定词后面必须是句子结尾或语气词：「这桌不要了」是否定，「这些不要太辣」是约束追加。
_CLAUSE_END = r"(?=$|[，,。.！!？?~～]|吧|啊|了|呀)"
_REJECT_WHOLE = re.compile(
    r"(这|整|全)(一)?(桌|套|些|个方案|份方案)(菜)?(都|全)?"
    rf"(不行|不好|不太行|不满意|不喜欢|不要|不合适|不对|算了|太差|一般){_CLAUSE_END}"
    rf"|(全都|全部|统统)(不行|不喜欢|不满意|不要|不想吃){_CLAUSE_END}"
)
_REJECT_REDO = re.compile(
    r"重新(来|推荐|安排|设计|搭配|想|出|做|排)"
    r"|(整桌|整套|整份方案)(重新|重)?(做|排|出|来)"
    r"|(换|再来)(一|个)?(桌|套|批|组)"
    r"|重(做|排|出|来)(一|个)?(桌|套|批|组)"
    r"|(全|都|全部)换"
)

# ── 局部替换 ─────────────────────────────────────────────────────────────

_REMOVE_VERB = r"(换掉|换成|换一|换个|换了|换下|去掉|删掉|拿掉|撤掉|不要了|别要了)"
_REPLACE_BA = re.compile(rf"把(.{{1,10}}?){_REMOVE_VERB}")
# 菜的类别词：「换个汤」算局部替换，「换个清淡的」不算（那是约束追加）。
_DISH_KIND = r"(汤|主食|主菜|凉菜|冷菜|素菜|荤菜|甜品|甜点|饮品|饮料|粥|面|米饭|小菜|菜)"
_THIS_VERB = r"(不要|换|不想吃|去掉|删|不喜欢)"
# 「那道」「这盘」本身就指菜；「这个」必须紧跟菜的类别词，否则「我这个人不喜欢辣」会被误判。
_REPLACE_THIS = re.compile(
    rf"(?P<target>(这|那)(道|份|盘|碗)[^，,。]{{0,4}}?){_THIS_VERB}"
    rf"|(?P<target2>(这|那)个{_DISH_KIND}[^，,。]{{0,4}}?){_THIS_VERB}"
)
_REPLACE_KIND = re.compile(rf"(换|改)(一|个|一个)?(道|份|碗|盘)?{_DISH_KIND}")
# 动词在前：「不要这道」「不想吃那盘」。
_REPLACE_THIS_AFTER = re.compile(rf"{_THIS_VERB}(?P<target>(这|那)一?(道|份|盘|碗)(菜)?)")
# 「换一道」「再换一个」：只要求换，没说换哪道，交给 dialog/patch 决定。
# 必须到句尾：「换一道清淡的」带了条件，归约束追加，和「换个清淡的」一致。
ANY_ONE = "一道"
_REPLACE_ANY = re.compile(rf"换(一|个|一个)(道|份|盘|碗)?菜?{_CLAUSE_END}")
# 「那道菜也不要」：指代后面跟的副词不是菜名的一部分，留着会定位不到。
_TARGET_TAIL = re.compile(r"(也|还|都|就|又|可|倒是)+$")
# 「第二道」「第3个菜」：按方案里的顺序指菜。
_ORDINAL_TARGET = re.compile(r"第(?P<n>[一二两三四五六七八九十\d]+)(道|个|盘|份|碗)(菜)?")
_ORDINAL_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7}
_ORDINAL_DIGITS |= {"八": 8, "九": 9, "十": 10}


def ordinal(target: str | None) -> int | None:
    """「第二道」→ 2。不是序数说法返回 None。dialog/patch 据此定位槽位。"""
    m = _ORDINAL_TARGET.fullmatch((target or "").strip())
    if m is None:
        return None
    n = m.group("n")
    return int(n) if n.isdigit() else _ORDINAL_DIGITS.get(n)


# 不收单独的「别」：「特别」「区别」里也有它。
_DISH_NEGATIVE = re.compile(r"换|不要|不想吃|不吃|去掉|删|别要|别做|别放|不喜欢|撤")


def _replace_target(text: str, plan_dishes: Sequence[str]) -> str | None:
    # 点名了方案里的某道菜，并且带否定或替换的词。
    if _DISH_NEGATIVE.search(text):
        for dish in plan_dishes:
            if dish and dish in text:
                return dish
        # 「第二道不想吃」：要在「换一个」之前认，否则会被当成随便换一道。
        if m := _ORDINAL_TARGET.search(text):
            return m.group()
    m = _REPLACE_BA.search(text)
    if m:
        return m.group(1)
    m = _REPLACE_THIS.search(text)
    if m:
        return _TARGET_TAIL.sub("", m.group("target") or m.group("target2"))
    m = _REPLACE_THIS_AFTER.search(text)
    if m:
        return m.group("target")
    m = _REPLACE_KIND.search(text)
    if m:
        return m.group(4)
    if _REPLACE_ANY.search(text):
        return ANY_ONE
    return None


_REPLACE_WITH = re.compile(
    r"换成(一个|一道|一份|一碗|一盘|个)?(?P<dish>[^，,。.！!？?；;~～]{1,12}?)"
    r"(吧|呗|啊|呀|好了|了)*(?=$|[，,。.！!？?；;~～])"
)
# 「换成清淡点的」「换成不辣的」说的是条件不是菜名，交给约束层，这里不收。
_NOT_A_DISH = re.compile(r"(的|点|些)$")


def _replacement(text: str) -> str | None:
    m = _REPLACE_WITH.search(text)
    if m is None or _NOT_A_DISH.search(m.group("dish")):
        return None
    return m.group("dish")


# ── 需求矛盾 ─────────────────────────────────────────────────────────────

_PERSON = re.compile(
    r"一个人|另一个|有人|一人|一位|我|他|她|老公|老婆|孩子|小孩|老人|爸爸?|妈妈?"
    r"|爷爷|奶奶|儿子|女儿|朋友|同事"
)
# 口味和常见忌口对象。只有两个人对同一个词一个要一个不要，才算矛盾。
_ATTRIBUTE = r"(辣|甜|咸|酸|油|肉|鱼|海鲜|虾|葱|香菜|蒜|姜|素|荤|凉)"
_LIKE = re.compile(rf"(想吃|爱吃|喜欢吃?|要吃|能吃|吃得了)[^，,；;。]{{0,3}}?{_ATTRIBUTE}")
_DISLIKE = re.compile(
    rf"(不吃|不想吃|不能吃|不爱吃|不喜欢|不碰|不想碰|不要|吃不了|忌)[^，,；;。]{{0,3}}?{_ATTRIBUTE}"
    rf"|{_ATTRIBUTE}[^，,；;。]{{0,2}}?都?(不吃|不想吃|不能吃|不碰|不想碰|吃不了)"
)


_SAME_WORD_TWO_PEOPLE = ("一个人", "有人", "一人", "一位")


def _is_conflict(text: str) -> bool:
    persons = _PERSON.findall(text)
    two_people = len(set(persons)) >= 2 or any(persons.count(p) >= 2 for p in _SAME_WORD_TWO_PEOPLE)
    if not two_people:
        return False
    liked = {m.group(2) for m in _LIKE.finditer(text)}
    disliked = {m.group(2) or m.group(3) for m in _DISLIKE.finditer(text)}
    return bool(liked & disliked)


# ── 模糊追问 ─────────────────────────────────────────────────────────────

# 删掉这些词后什么都不剩，说明用户只说了「要一顿饭」，没给任何条件。
# 只收没有信息量的词。人数、口味、时长、场景都不能放进来，否则会被当成模糊追问丢掉。
_FILLER = re.compile(
    r"帮我|给我|替我|麻烦|请|你|我们?|想|要|能不能|可以|吗|吧|呢|呀|啊|哦|嗯"
    r"|安排|推荐|设计|规划|搭配|准备|想想|想个|想一|弄|做|来"
    r"|一下|一顿|这顿|那顿|一个|个|顿|点|些"
    r"|今天|今晚|明天|中午|晚上|早上|上午|下午"
    r"|早餐|早饭|午餐|午饭|中饭|晚餐|晚饭|饭菜|饭|餐"
    r"|吃啥|吃什么|吃点啥|吃点什么|吃|啥|什么|好|比较|合适|的"
    r"|[，,。.！!？?、~～\s]"
)


def _normalize(text: str) -> str:
    return text.strip() if isinstance(text, str) else ""
