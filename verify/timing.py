"""Extract explicit elapsed-time evidence from recipe steps."""

import re
from dataclasses import dataclass
from functools import lru_cache
from math import ceil

_OVERNIGHT = re.compile(r"过夜|隔夜|一整?[晚夜]|第[二2]天|次日")
_WAIT_REQUIRED = re.compile(r"冷藏|冷冻|浸泡|泡[发软好开]|腌|发酵|醒[发面]|解冻|回温|松弛|醒(?=\s*\d)")
_WAIT = re.compile(_WAIT_REQUIRED.pattern + r"|静置")
_TIME = re.compile(
    r"(?:\d+(?:\.\d+)?\s*[-—~～至]\s*)?(?P<value>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>分钟|小时|钟头|分(?=\s*(?:\d+\s*秒|[/／]))|秒)"
)
_UNKNOWN_COOK = re.compile(
    r"按屏幕提示|自动烹饪|智能(?:程序|收汁|烹饪)|开始烹饪|自然冷却|待其?冷却|放凉|晾凉|预热"
    r"|烧热|烧开|煮开|加热(?:至|融化)|煮沸|油温达到|热锅|待油热|爆香"
    r"|(?:炒|煎|炸|烤|蒸|炖|煮|焖|煲|卤|熬)(?:熟|至|到|一会[儿]?)(?!后)"
    r"|(?:炒|煎|炸|烤|蒸|炖|煮|焖|煲|卤|熬)[^，。；]{0,6}(?:金黄|焦黄|熟透|软烂|浓稠)"
)
_CLAUSES = re.compile(
    r"[，,。；;！!]|再(?=设置|放凉|冷藏|煮|蒸|烤|炒)|然后"
    r"|后(?=再|放入|加入|蒸|煮|炒|煎|烤|炖|冷却|设置|晾凉|放凉|烧热)"
    r"|(?<=分钟)(?:再|继续)(?=煮|蒸|烤|炒|煎|炖|冷却|设置)"
)
_PREP = re.compile(
    r"洗净|去皮|切[片块丝丁段圈碎末]|剁碎|去核|淘洗|划.*花刀|去骨|宰杀"
    r"|过凉水|挤干水分|挤干|挤压成型|[铺放].*锡纸|虾线|去除虾脚|开背|去壳"
)
_UNKNOWN_PROGRAM = re.compile(r"设备程序|智能(?:程序|收汁|烹饪)|屏幕|自动烹饪|开始烹饪")
_PROGRAM = re.compile(_UNKNOWN_PROGRAM.pattern + r"|设置[：:]\s*\d")
_COOLING = re.compile(r"冷却|放凉|晾凉")
_ALREADY_PREPARED = re.compile(r"处理好[了的]|腌好[了的]|煮好[了的]|预先准备好的")
_PRECUT = re.compile(r"(?:西芹|芹菜|胡萝卜|洋葱|土豆|葱白|葱绿|姜|蒜|辣椒)(?:段|片|丝|丁|粒|末)")
_CUT = re.compile(r"切|剁|擦丝|刨丝")
_BREWED = re.compile(r"espresso|茶汤|(?:乌龙|红|绿|花)茶水|浓缩咖啡", re.IGNORECASE)
_CHINESE_LONG_WAIT = re.compile(r"[一二两三四五六七八九十]+(?:个)?小时")
_FROZEN_INGREDIENT = re.compile(r"(?:冷冻|冷藏)(?:的|牛奶|酸奶|肉|虾|水果)")
_NAME_MODIFIER = re.compile(r"^(?:新鲜|冷冻|速冻|去壳|去皮|带皮|有机|特级|熟|生|鲜|净)+")
_NAME_SUFFIX = re.compile(r"(?:肉|片|块|丝|丁|段|末|碎|粒|条|圈|瓣|颗|去骨)$")
_UNFINISHED = re.compile(r"(?:放入|倒入)[^，。；]{0,10}(?:烤箱|蒸箱|蛋糕模具)[。！]?\s*$")
_REPEAT = re.compile(
    r"^(?:再|继续)?重复(?:(?:这|该|此|上述|以上)(?:个)?(?:操作|设置|步骤))?\s*"
    r"(?:\d+\s*[-—~～至]\s*)?(?P<count>\d+|[一二两三四五六七八九十])\s*(?:次|遍)"
)
_REPEAT_DIGITS = {digit: index for index, digit in enumerate("零一二三四五六七八九十")}
_REPEAT_DIGITS["两"] = 2


@dataclass(frozen=True)
class Timing:
    cooking_min: int
    waiting_min: int
    prep_ahead_required: bool
    unknown: bool
    missing_stages: tuple[str, ...] = ()
    preparation_min: int = 0
    program_min: int = 0
    elapsed_seconds: float = 0

    @property
    def duration_min(self) -> int | None:
        return None if self.unknown or not self.elapsed_seconds else ceil(self.elapsed_seconds / 60)


def _main_ingredient_mentioned(name: str, text: str) -> bool:
    core = _NAME_SUFFIX.sub("", _NAME_MODIFIER.sub("", name))
    return bool(name and (name in text or (len(core) >= 2 and core in text)))


def missing_main_steps(steps: tuple[str, ...], ingredients) -> bool:
    text = " ".join(
        re.split(r"烹饪(?:结束|完成)|出锅即可|装盘享用", step, maxsplit=1)[0] for step in steps
    )
    return any(
        item.segment == "主料"
        and not any(_main_ingredient_mentioned(name, text) for name in (item.name, item.normalized))
        for item in ingredients
    )


@lru_cache(maxsize=4096)
def analyze_steps(steps: tuple[str, ...]) -> Timing:
    seconds = {"cooking": 0.0, "waiting": 0.0, "prep": 0.0, "program": 0.0}
    prep_ahead = False
    missing = set()
    if any(_PRECUT.search(step) for step in steps) and not any(_CUT.search(step) for step in steps):
        missing.add("切配")
    if any(_BREWED.search(step) for step in steps) and not any(
        re.search(r"萃取|冲泡|泡茶", step) for step in steps
    ):
        missing.add("冲泡")
    if steps and _UNFINISHED.search(steps[-1]):
        missing.add("后续烹饪")
    for step in steps:
        previous: tuple[str, float] | None = None
        for clause in _CLAUSES.split(step):
            if not clause.strip():
                continue
            repeat = _REPEAT.match(clause.strip())
            if "重复" in clause:
                if repeat and previous is not None:
                    stage, duration = previous
                    count = repeat["count"]
                    seconds[stage] += duration * (
                        int(count) if count.isdigit() else _REPEAT_DIGITS[count]
                    )
                else:
                    missing.add("重复操作")
                previous = None
                if repeat and not (clause := clause.strip()[repeat.end():].strip()):
                    continue
            if _ALREADY_PREPARED.search(clause):
                prep_ahead = True
                missing.add("提前处理")
            if _OVERNIGHT.search(clause):
                prep_ahead = True
                missing.add("隔夜等待")
                previous = None
                continue
            times = sum(
                float(match["value"])
                * (1 if match["unit"] == "秒" else 60 if match["unit"] in ("分", "分钟") else 3600)
                for match in _TIME.finditer(clause)
            )
            actions = _FROZEN_INGREDIENT.sub("", clause)
            if _CHINESE_LONG_WAIT.search(actions):
                prep_ahead = True
                missing.add("等待")
            if _WAIT.search(actions) or _COOLING.search(actions):
                stage = "waiting"
                if _WAIT_REQUIRED.search(actions) and (not times or times >= 30 * 60):
                    prep_ahead = True
                if not times:
                    missing.add("冷却" if _COOLING.search(actions) else "等待")
            else:
                if _PROGRAM.search(clause):
                    stage = "program"
                elif _PREP.search(clause) or "预热" in clause:
                    stage = "prep"
                else:
                    stage = "cooking"
                if not times:
                    if _PREP.search(clause):
                        missing.add("准备")
                    if _UNKNOWN_PROGRAM.search(clause):
                        missing.add("设备程序")
                    elif _UNKNOWN_COOK.search(clause):
                        missing.add("加热或预热")
            seconds[stage] += times
            previous = (stage, times) if times else None
    total = sum(seconds.values())
    # Ordinary prep can be untimed. Missing cooking, equipment and waiting stages
    # still prevent the recorded subtotal from being used as an elapsed estimate.
    main_seconds = seconds["cooking"] + seconds["program"]
    unknown = (
        bool(missing - {"准备", "切配"})
        or not main_seconds
        or (len(steps) >= 5 and main_seconds < 180)
    )
    return Timing(ceil(seconds["cooking"] / 60), ceil(seconds["waiting"] / 60),
                  prep_ahead, unknown, tuple(sorted(missing)),
                  ceil(seconds["prep"] / 60), ceil(seconds["program"] / 60), total)
