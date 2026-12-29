"""What the model's answer must satisfy before a report is saved.

These stand in for the person who used to read a report before it went out.
Each problem is one line the model can act on; the job sends them back and
asks again (`fix_rounds` times), then fails with them.

- **Shape**: every slot and every scenario name present, nothing else.
- **Numbers**: every number in the prose is one the facts give (or a figure,
  table or section number, or a number in a name). A number from nowhere is
  the one mistake a reader cannot catch.
- **Form**: running prose, no headings, lists, tables, code or captions — the
  platform draws those.
- **Wording**: no internal words (ids, machines, field names), no "per GPU",
  and a fixed level is never called a best concurrency or a capacity.
- **Language**: the Chinese report is in Chinese, the English one in English.

The platform's own check (the agent API's dry run: every block resolves, the
scenario names fit) runs after these, on the assembled report.
"""

from __future__ import annotations

import json
import re
from typing import Any

from autotune_autoreport.outline import Outline

# A number as prose writes it: 65,000 · 93.7 · −3.03 · 44.2% — not the digits
# inside a name (H800, Qwen3.5, p99, A3B) or a flag (--tp-size).
_NUMBER = re.compile(r"(?<![A-Za-z_\d.\-/])[+\-−±]?\d[\d,]*(?:\.\d+)?(?![A-Za-z_\d])")
_CJK = re.compile(r"[一-鿿]")
_CAPTION = re.compile(r"^\s*(?:\*\*|__)?\s*(?:Figure|Fig\.|Table|图|表)\s*\d+\s*[.:·、::]", re.M)

_FORBIDDEN_FORM = [
    (re.compile(r"^\s{0,3}#", re.M), "has a heading; headings are the outline's"),
    (re.compile(r"```"), "has a code block; blocks are the outline's"),
    (re.compile(r"^\s*\|.*\|\s*$", re.M), "has a table; tables are drawn by the platform"),
    (re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+", re.M), "has a list; write running prose"),
    (_CAPTION, "has a caption; the platform captions every figure and table"),
]

_FORBIDDEN_WORDS = [
    (re.compile(r"\bper[- ]GPU\b|单卡吞吐|每卡", re.I),
     "says per GPU; every throughput is normalized throughput (8 GPUs)"),
    (re.compile(r"\b(?:run|submission|campaign|track)s?\s*(?:id\b|#?\d+)", re.I),
     "names a run, submission, campaign or track"),
    (re.compile(r"\b(?:pod|pods|kubernetes|k8s|docker|port \d+|hash)\b", re.I),
     "mentions infrastructure (pods, Kubernetes, docker, ports, hashes)"),
]
# A field name from the facts (words_with_underscores) — unless the facts
# themselves carry it as a value, e.g. a flag's value or an environment name.
_FIELD = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")

# Half-width punctuation in Chinese prose. Numbers (13,600), flags
# (--tp-size), paths, key=value pairs and `code` keep theirs, so they are
# taken out before looking.
_KEEPS_ASCII = re.compile(r"`[^`]*`|\S*[=/]\S*|--\S+|\d[\d,]*(?:\.\d+)?")
_HALF_WIDTH = re.compile(r"[,:;()]")
_CURLY = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})
# The facts' own symbols, where a model wrote ASCII stand-ins for them.
_ASCII_SYMBOLS = [
    (re.compile(r"(?<=[\d%*\s])->(?=[\s*\d])"), "→"),
    (re.compile(r"(?<=\s)<=(?=\s*\d)"), "≤"),
    (re.compile(r"(?<=\s)>=(?=\s*\d)"), "≥"),
    (re.compile(r"(?<=\()-(?=\d)"), "−"),
]

_FIXED_LEVEL_WORDS = re.compile(
    r"best concurrency|capacity|最佳并发|服务容量", re.I)

LIMITS = {"en": 1600, "zh": 900}


def numbers_in(value: Any) -> set[str]:
    """Every number a piece of facts carries, normalized for comparison."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    out = set()
    for m in _NUMBER.finditer(text):
        n = _norm(m.group(0))
        if n:
            out.add(n)
    # Numbers inside names count when the prose writes them on their own
    # (the 8 of "8 GPUs", the 3.5 of a model name).
    for m in re.finditer(r"\d+(?:\.\d+)?", text):
        out.add(_norm(m.group(0)))
    return out


def _norm(token: str) -> str:
    t = token.replace(",", "").lstrip("+−-±")
    if "." in t:
        t = t.rstrip("0").rstrip(".")
    return t.lstrip("0") or "0"


def allowed_numbers(outline: Outline, facts: dict[str, Any]) -> set[str]:
    allowed = numbers_in(facts) | numbers_in(outline.skeleton()) | numbers_in(outline.figures)
    allowed |= {str(i) for i in range(0, 11)}  # "two configurations", "1.2", ordinals
    return allowed


def parse_answer(raw: str) -> tuple[dict[str, Any] | None, str]:
    """The JSON object in the model's answer, tolerating a fence around it."""
    text = raw.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1)
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end < start:
            return None, "the answer is not a JSON object"
        text = text[start:end + 1]
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"the answer is not valid JSON ({exc.msg} at line {exc.lineno})"
    if not isinstance(value, dict):
        return None, "the answer is not a JSON object"
    return value, ""


def check_answer(answer: dict[str, Any], outline: Outline, facts: dict[str, Any],
                 scenario_keys: list[str], point_slots: set[str]) -> list[str]:
    problems: list[str] = []
    lang = outline.lang
    slots = answer.get("slots")
    names = answer.get("scenarios")
    if not isinstance(slots, dict):
        return ["`slots` is missing or not an object"]
    if not isinstance(names, dict):
        return ["`scenarios` is missing or not an object"]

    wanted = [i.slot for i in outline.slots]
    for s in wanted:
        if not isinstance(slots.get(s), str) or not slots[s].strip():
            problems.append(f"slot {s}: missing or empty")
    for s in slots:
        if s not in wanted:
            problems.append(f"slot {s}: not in the outline; remove it")
    for key in scenario_keys:
        entry = names.get(key)
        if not isinstance(entry, dict):
            problems.append(f"scenario {key}: missing its name")
            continue
        name, desc = entry.get("name", ""), entry.get("description", "")
        if not isinstance(name, str):
            problems.append(f"scenario {key}: name must be a string")
        if not isinstance(desc, str):
            problems.append(f"scenario {key}: description must be a string")
        if not isinstance(name, str) or not isinstance(desc, str):
            continue
        if not name.strip():
            problems.append(f"scenario {key}: missing its name")
            continue
        if name.splitlines() != [name]:
            problems.append(f"scenario {key}: name must be a single line")
        if len(name) > (20 if lang == "zh" else 40):
            problems.append(f"scenario {key}: the name is too long")
        if lang == "zh" and not name.endswith("场景"):
            problems.append(f"scenario {key}: a Chinese scenario name ends with 场景")
        if not desc.strip():
            problems.append(f"scenario {key}: missing its description")
        elif len(desc) > (100 if lang == "zh" else 200):
            problems.append(f"scenario {key}: the description is too long")
        if re.search(r"\d", desc):
            problems.append(f"scenario {key}: the description must not carry numbers")
        if lang == "zh" and half_width(name + desc):
            problems.append(f"scenario {key}: use full-width punctuation ，：；（）")
    for key in names:
        if key not in scenario_keys:
            problems.append(f"scenario {key}: no such scenario; remove it")

    allowed = allowed_numbers(outline, facts)
    words = set(_FIELD.findall(json.dumps(facts, ensure_ascii=False)))
    for key in scenario_keys:
        entry = names.get(key)
        if isinstance(entry, dict):
            allowed |= numbers_in(str(entry.get("name") or ""))
    for s in wanted:
        text = slots.get(s)
        if not isinstance(text, str) or not text.strip():
            continue
        problems += [f"slot {s}: {p}"
                     for p in check_prose(text, lang, allowed, s in point_slots, words)]
    return problems


def _symbols(text: str) -> str:
    for pattern, symbol in _ASCII_SYMBOLS:
        text = pattern.sub(symbol, text)
    return text


def normalize(answer: dict[str, Any], lang: str) -> None:
    """English takes straight quotes and apostrophes, whatever the model sent;
    both languages take the facts' arrow, ≤/≥ and minus sign back where a
    model wrote -> <= >= or a hyphen for them."""
    slots = answer.get("slots")
    if isinstance(slots, dict):
        for k, v in slots.items():
            if isinstance(v, str):
                slots[k] = _symbols(v.translate(_CURLY) if lang == "en" else v)
    scenarios = answer.get("scenarios")
    if lang != "en" or not isinstance(scenarios, dict):
        return
    for entry in scenarios.values():
        if isinstance(entry, dict):
            for k in ("name", "description"):
                if isinstance(entry.get(k), str):
                    entry[k] = entry[k].translate(_CURLY)


_NOT_ASCII_PUNCT = re.compile(r"[–—…]")


def half_width(text: str) -> list[str]:
    """The half-width marks a Chinese sentence uses where it wants ，：；（）."""
    return sorted(set(_HALF_WIDTH.findall(_KEEPS_ASCII.sub(" ", text))))


def check_prose(text: str, lang: str, allowed: set[str], fixed_level: bool,
                words: set[str] | frozenset[str] = frozenset()) -> list[str]:
    problems = []
    for pattern, why in _FORBIDDEN_FORM:
        if pattern.search(text):
            problems.append(why)
    for pattern, why in _FORBIDDEN_WORDS:
        m = pattern.search(text)
        if m:
            problems.append(f"{why} (\"{m.group(0)}\")")
    field = next((m.group(0) for m in _FIELD.finditer(text) if m.group(0) not in words), None)
    if field:
        problems.append(
            f'uses a field name ("{field}"); write it in plain words')
    if lang == "zh":
        marks = half_width(text)
        if marks:
            problems.append(
                "uses half-width punctuation (" + " ".join(marks) + "); Chinese sentences use "
                "full-width ，：；（） (numbers, units and flags keep theirs)")
    if lang == "en":
        marks = sorted(set(_NOT_ASCII_PUNCT.findall(text)))
        if marks:
            problems.append(
                "uses non-ASCII punctuation (" + " ".join(marks) + "); English punctuation is "
                "ASCII: a comma, colon or parentheses instead of a dash, ... instead of …")
    if fixed_level:
        m = _FIXED_LEVEL_WORDS.search(text)
        if m:
            problems.append(
                f"calls a fixed level a best concurrency or a capacity (\"{m.group(0)}\")")
    stray = sorted({m.group(0) for m in _NUMBER.finditer(text) if _norm(m.group(0)) not in allowed})
    if stray:
        problems.append(
            "has numbers that are not in the facts: " + ", ".join(stray)
            + "; copy every number exactly as the facts give it")
    has_cjk = bool(_CJK.search(text))
    if lang == "zh" and not has_cjk:
        problems.append("is not in Chinese")
    if lang == "en" and has_cjk:
        problems.append("has Chinese characters in the English report")
    if len(text) > LIMITS[lang]:
        problems.append(f"is too long ({len(text)} characters; keep it under {LIMITS[lang]})")
    return problems
