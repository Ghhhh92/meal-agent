"""Extract explicit elapsed-time evidence from recipe steps."""

import re
from dataclasses import dataclass
from functools import lru_cache
from math import ceil

_OVERNIGHT = re.compile(r"过夜|隔夜|一整?[晚夜]|第[二2]天|次日")
_WAIT = re.compile(r"冷藏|冷冻|浸泡|泡发|腌|发酵|醒发|静置|解冻")
_WAIT_REQUIRED = re.compile(r"冷藏|冷冻|浸泡|泡发|腌|发酵|醒发|解冻")
_TIME = re.compile(
    r"(?:\d+(?:\.\d+)?\s*[-—~～至]\s*)?(?P<value>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>分钟|小时|钟头|分(?=\s*\d+\s*秒)|秒)"
)
_UNKNOWN_COOK = re.compile(
    r"按屏幕提示|自动烹饪|智能(?:程序|收汁|烹饪)|开始烹饪|自然冷却|待其?冷却|放凉|晾凉|预热"
    r"|烧热|烧开|加热至|煮沸|炸至|油温达到"
    r"|(?:炒|煎|炸|烤|蒸|炖|煮)(?:熟|至|一会[儿]?)(?!后)"
)
_CLAUSES = re.compile(
    r"[，,。；;！!]|再(?=设置|放凉|冷藏|煮|蒸|烤|炒)|然后"
    r"|后(?=再|放入|加入|蒸|煮|炒|煎|烤|炖|冷却|设置|晾凉|放凉|烧热)"
)
_PREP = re.compile(
    r"洗净|去皮|切[片块丝丁段圈碎末]|剁碎|去核|淘洗|划.*花刀|去骨|宰杀"
    r"|过凉水|挤干水分|挤干|挤压成型|[铺放].*锡纸|虾线|去除虾脚|开背|去壳"
)
_PROGRAM = re.compile(r"设备程序|智能(?:程序|收汁|烹饪)|屏幕|自动烹饪|开始烹饪")
_COOLING = re.compile(r"冷却|放凉|晾凉")
_ALREADY_PREPARED = re.compile(r"处理好[了的]|腌好[了的]|煮好[了的]|预先准备好的")
_PRECUT = re.compile(r"(?:西芹|芹菜|胡萝卜|洋葱|土豆|葱白|葱绿|姜|蒜|辣椒)(?:段|片|丝|丁|粒|末)")
_CUT = re.compile(r"切|剁|擦丝|刨丝")
_BREWED = re.compile(r"espresso|茶汤|浓缩咖啡", re.IGNORECASE)
_CHINESE_LONG_WAIT = re.compile(r"[一二两三四五六七八九十]+(?:个)?小时")
_FROZEN_INGREDIENT = re.compile(r"(?:冷冻|冷藏)(?:的|牛奶|酸奶|肉|虾|水果)")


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


def missing_main_steps(steps: tuple[str, ...], ingredients) -> bool:
    text = " ".join(re.split(r"烹饪结束|出锅即可|装盘享用", step, maxsplit=1)[0] for step in steps)
    return any(
        item.segment == "主料" and not any(name and name in text for name in (item.name, item.normalized))
        for item in ingredients
    )


@lru_cache(maxsize=4096)
def analyze_steps(steps: tuple[str, ...]) -> Timing:
    cooking_seconds = waiting_seconds = prep_seconds = program_seconds = 0.0
    prep_ahead = unknown = False
    missing = set()
    if any(_PRECUT.search(step) for step in steps) and not any(_CUT.search(step) for step in steps):
        unknown = True
        missing.add("切配")
    if any(_BREWED.search(step) for step in steps) and not any(
        re.search(r"萃取|冲泡|泡茶", step) for step in steps
    ):
        unknown = True
        missing.add("冲泡")
    for step in steps:
        for clause in _CLAUSES.split(step):
            if _ALREADY_PREPARED.search(clause):
                prep_ahead = unknown = True
                missing.add("提前处理")
            if _OVERNIGHT.search(clause):
                prep_ahead = unknown = True
                missing.add("隔夜等待")
                continue
            times = sum(
                float(match["value"])
                * (1 if match["unit"] == "秒" else 60 if match["unit"] in ("分", "分钟") else 3600)
                for match in _TIME.finditer(clause)
            )
            actions = _FROZEN_INGREDIENT.sub("", clause)
            if _WAIT.search(actions) or _COOLING.search(actions):
                waiting_seconds += times
                if _WAIT_REQUIRED.search(actions) and (not times or times >= 30 * 60 or _CHINESE_LONG_WAIT.search(actions)):
                    prep_ahead = True
                if not times:
                    unknown = True
                    missing.add("冷却" if _COOLING.search(actions) else "等待")
            else:
                if _PROGRAM.search(clause):
                    program_seconds += times
                elif _PREP.search(clause) or "预热" in clause:
                    prep_seconds += times
                else:
                    cooking_seconds += times
                if not times and (_UNKNOWN_COOK.search(clause) or _PREP.search(clause)):
                    unknown = True
                    if _PREP.search(clause):
                        missing.add("准备")
                    if _PROGRAM.search(clause):
                        missing.add("设备程序")
                    elif _UNKNOWN_COOK.search(clause):
                        missing.add("加热或预热")
    total = cooking_seconds + waiting_seconds + prep_seconds + program_seconds
    if len(steps) >= 5 and total < 180:
        unknown = True
    return Timing(ceil(cooking_seconds / 60), ceil(waiting_seconds / 60),
                  prep_ahead, unknown, tuple(sorted(missing)),
                  ceil(prep_seconds / 60), ceil(program_seconds / 60), total)
