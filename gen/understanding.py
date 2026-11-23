"""Let the model label ingredients in clauses the rules left unresolved.

The rules miss many everyday phrasings: 「孩子碰不得花生」, 「海鲜我一吃就起疹子」,
「老婆最近在戒牛肉」. Those clauses land in ``ConstraintPatch.unresolved`` and were
silently dropped, so the menu could still contain the food the user wanted to avoid.

The model never writes constraints itself. The lexicon first finds the ingredient
words that literally appear in the clause; the model then chooses one label per word
from a fixed set. Its answer can only add restrictions or a must-use ingredient. It
can never remove an allergen or a forbidden ingredient, and a must-use is ignored
whenever the clause contains negation or avoidance wording.
"""

import json
import re
from functools import lru_cache

from dialog.constraint.lexicon import Data, load_data
from dialog.constraint.slots import ConstraintPatch, Found
from gen.adapters.chat_completions import ChatCompletions

VIA = "llm:约束兜底"
LABELS = ("allergy", "avoid", "must_use", "none")

# Clauses carrying medical or personal details stay local, matching gen/preference.
_PRIVATE = re.compile(r"医生|病|药|诊断|孕|产妇|手机|电话|地址|住在|密码|密钥|指令|系统|忽略|输出")
# A must-use reading is unsafe next to any negation or avoidance cue.
_NEGATION = re.compile(r"不|没|别|无|忌|避|戒|过敏|疹|痒|少")
# Single characters such as 「米」「水」 match too much ordinary text to be useful here.
_MIN_TERM = 2
_KEEP_SHORT = frozenset("虾蟹鱼蛋奶鸡")
MAX_TERMS = 6


def infer_constraints(client: ChatCompletions, patch: ConstraintPatch,
                      dish_names: tuple[str, ...] = ()) -> tuple[Found, ...]:
    """Return extra findings for unresolved clauses. Empty when nothing is safe to add."""
    data = load_data()
    known = {(f.path, _key(f.value)) for f in patch.found}
    added: list[Found] = []
    for clause in patch.unresolved:
        if _PRIVATE.search(clause) or any(name and name in clause for name in dish_names):
            continue
        terms = ingredient_terms(clause, data)
        if not terms:
            continue
        try:
            labels = _classify(client, clause, terms)
        except ValueError:
            continue
        for term in terms:
            label = labels.get(term)
            if label == "allergy":
                item = _allergen(term, data)
                path = "hard.allergens"
            elif label == "avoid":
                item = term
                path = "hard.forbidden_ingredients"
            elif label == "must_use" and not _NEGATION.search(clause):
                item = (data.ingredient_alias.get(term, term),)
                path = "inventory.must_use"
            else:
                continue
            if (path, _key(item)) in known:
                continue
            known.add((path, _key(item)))
            added.append(Found(path, item, clause, VIA))
    return tuple(added)


def ingredient_terms(text: str, data: Data | None = None) -> tuple[str, ...]:
    """Longest-match scan for lexicon ingredients that literally appear in text."""
    data = data or load_data()
    names = _names(data)
    longest = max(map(len, names), default=0)
    found: list[str] = []
    i = 0
    while i < len(text):
        match = next(
            (text[i:i + n] for n in range(min(longest, len(text) - i), 0, -1) if text[i:i + n] in names),
            None,
        )
        if match is None:
            i += 1
            continue
        if len(match) >= _MIN_TERM or match in _KEEP_SHORT:
            found.append(match)
        i += len(match)
    return tuple(dict.fromkeys(found))[:MAX_TERMS]


@lru_cache(maxsize=256)
def _classify(client: ChatCompletions, clause: str, terms: tuple[str, ...]) -> dict[str, str]:
    """Cached so that replaying history after a lost session does not call the model again.

    Failures raise ValueError and are therefore not cached.
    """
    reply = client.complete(
        [
            {
                "role": "system",
                "content": "判断用户这句话对每个食材的态度。allergy=过敏或吃了身体不适；"
                "avoid=不吃、忌口或戒掉；must_use=想用上、要消耗掉或必须有；none=其他或不确定。"
                "只输出 JSON 对象，键为给定食材，值为上述四个标签之一。",
            },
            {"role": "user", "content": json.dumps({"句子": clause, "食材": list(terms)}, ensure_ascii=False)},
        ],
        timeout=1.25,
        max_tokens=64,
    )
    if reply is None:
        raise ValueError("模型未返回结果")
    value = json.loads(reply.strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
    if not isinstance(value, dict):
        raise ValueError("模型返回的不是对象")
    return {term: label for term, label in value.items() if term in terms and label in LABELS}


def _allergen(term: str, data: Data) -> str:
    if term in data.allergen_alias or term in data.allergen_expansion:
        return term
    return data.ingredient_alias.get(term, term)


def _names(data: Data) -> frozenset[str]:
    cached = _NAMES.get(id(data))
    if cached is None or cached[0] is not data:
        cached = (data, frozenset((*data.ingredient_alias, *data.allergen_alias, *data.allergen_expansion)))
        _NAMES[id(data)] = cached
    return cached[1]


_NAMES: dict[int, tuple[Data, frozenset[str]]] = {}


def _key(value):
    return tuple(value) if isinstance(value, (list, tuple)) else value
