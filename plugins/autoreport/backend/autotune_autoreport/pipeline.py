"""Writing one report, from runs to saved, with no agent in the loop.

    pick the runs     a track's confirmed baseline and its best entry, or the
                      runs the person named
    comparison        the agent API's, as any report writer reads it
    shape             each scenario's kind; refuse a module no outline covers
    per language      outline → facts → one prompt → answer → checks
    (en, then zh)     → back to the model with the problems, up to fix_rounds
                      → assemble → the platform's dry-run check → save
                      (the Chinese report is linked to the English one, but
                      written in its own pass from the same facts)

Every prompt and answer goes into the job's log as it happens.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from autotune_autoreport import bfcl, checks, facts, llm, outline
from autotune_autoreport.platform import Platform, PlatformError
from autotune_autoreport.schemas import validate_attempt_run_ids, validate_label_count
from autotune_autoreport.shape import Shape, shape_of

PROMPTS = Path(__file__).parent / "prompts"
LANGS = ("en", "zh")
LANG_NAMES = {"en": "English", "zh": "Chinese"}


def readable(problem: str, o: outline.Outline) -> str:
    """A check's problem as a person reads it: under which heading, not which
    slot id (the slot id is what the model is told)."""
    if problem.startswith("slot ") and ": " in problem:
        slot, what = problem[5:].split(": ", 1)
        return f'In "{o.section_of(slot)}": {what}.'
    return problem[:1].upper() + problem[1:] + "."


class JobFailed(RuntimeError):
    pass


@lru_cache
def _texts(lang: str, mtime: float) -> dict[str, Any]:
    return yaml.safe_load((PROMPTS / f"{lang}.yaml").read_text(encoding="utf-8"))


def texts(lang: str) -> dict[str, Any]:
    path = PROMPTS / f"{lang}.yaml"
    return _texts(lang, path.stat().st_mtime)


Log = Callable[..., Awaitable[None]]


# -- choosing the runs ---------------------------------------------------------------


def _named_baseline(row: dict[str, Any]) -> bool:
    name = str(row.get("name") or "")
    return "baseline" in name.lower() or "基线" in name


def pick_from_track(track: dict[str, Any]) -> tuple[int, list[int], str]:
    """A track's baseline against its best measured entry that passed:
    (baseline run, [attempt run], why).

    The Hub names the pair itself (`baseline_run_id` / `optimized_run_id`),
    by the rule its catalog export uses too, so the export finds this report.
    A Hub that does not is read the old way: the confirmed baseline, else the
    newest measured entry named as the baseline."""
    if "baseline_run_id" in track:
        why = track.get("pair_why") or ""
        if not track.get("baseline_run_id"):
            raise JobFailed(f"the track has no baseline to compare against ({why})")
        if not track.get("optimized_run_id"):
            raise JobFailed(f"the track has no entry to compare with its baseline ({why})")
        return int(track["baseline_run_id"]), [int(track["optimized_run_id"])], why
    measured = [r for r in track.get("runs", []) if r.get("status") == "measured"]
    base = track.get("reference_run_id")
    base_why = "the track's confirmed baseline"
    if not base:
        named = [r for r in measured if _named_baseline(r)]
        if not named:
            raise JobFailed("the track has no confirmed baseline and no measured entry "
                            "named as the baseline")
        base = max(named, key=lambda r: r["run_id"])["run_id"]
        base_why = "the newest measured entry named as the baseline"
    rows = [r for r in measured if r.get("passed") is not False
            and r["run_id"] != base and not _named_baseline(r)]
    scored = [r for r in rows if (r.get("headline") or {}).get("ranking_value") is not None]
    if not scored:
        raise JobFailed("the track has no measured entry besides its baseline")
    metric = (scored[0].get("headline") or {}).get("ranking_metric") or ""
    lower = any(metric.startswith(p) for p in ("ttft", "tpot", "itl", "e2e", "latency"))
    best = sorted(scored, key=lambda r: r["headline"]["ranking_value"], reverse=not lower)[0]
    return base, [best["run_id"]], (
        f"baseline: {base_why} (run {base}); attempt: the best measured entry by "
        f"{metric or 'its ranking metric'} (run {best['run_id']}, {best.get('name')!r})"
    )


# -- one language -----------------------------------------------------------------------


def request_for(doc: dict[str, Any], shape: Shape, lang: str, labels: list[str]
                ) -> tuple[outline.Outline, dict[str, Any], list[dict[str, str]], dict[str, Any]]:
    """The outline, facts and messages for one language, and what the mock
    answers from."""
    t = texts(lang)
    words = t["words"]
    if shape.bfcl_only:
        words = {**words, "optimized": words["candidate"], "optimized_n": words["candidate_n"]}
    names = facts.config_names(doc, words, labels)
    f = facts.build(doc, shape, names, t["words"], lang, t["bfcl_labels"])
    if shape.bfcl_only and len(labels) < 2 and len(doc["attempts"]) == 1:
        scenarios = [f["slots"][f"bfcl:{s.key}"] for s in shape.of("bfcl")]
        if bfcl.recommended_attempt(doc, scenarios) is not None:
            names = facts.config_names(doc, t["words"], labels)
            f = facts.build(doc, shape, names, t["words"], lang, t["bfcl_labels"])
    o = outline.build(doc, shape, lang, t, names, f["slots"])
    f["common"]["figure_and_table_numbers"] = o.figures
    if shape.of("bfcl"):
        f["slots"]["conclusion"]["recommended_configuration"] = o.recommended_config
    # The outline has rendered the BFCL plots and gate notes at full precision.
    # Keep only display values in the facts used for prose and its validation.
    for scenario in shape.of("bfcl"):
        scenario_facts = f["slots"][f"bfcl:{scenario.key}"]
        del scenario_facts["protocols"]
        for config in scenario_facts["configs"]:
            for level in config["levels"]:
                del level["normalized_tpm_value"], level["uptime_value"]
            for verdict in config["verdicts"]:
                del verdict["min_value"]
    slot_facts = {i.slot: f["slots"].get(i.slot, {}) for i in o.slots}
    guidance = "\n".join(
        f"- `{i.slot}`: {t['slots'][i.guidance].strip()}" for i in o.slots
    )
    scenario_keys = [s.key for s in shape.scenarios]
    user = "\n\n".join([
        "## The report's outline\n\nThe platform writes everything here except the "
        "`[[slot …]]` paragraphs and the scenario names (`{scenario:<key>}`).\n\n"
        "```markdown\n" + o.skeleton(include_tables=False) + "```",
        "## The slots to write\n\n" + guidance,
        "## The scenarios to name\n\n" + t["scenario_names"].strip() + "\n\nKeys: "
        + ", ".join(f"`{k}`" for k in scenario_keys),
        "## Facts for the whole report\n\n```json\n"
        + json.dumps(f["common"], ensure_ascii=False, indent=1) + "\n```",
        "## Facts for each slot\n\n```json\n"
        + json.dumps(slot_facts, ensure_ascii=False, indent=1) + "\n```",
        "## Answer\n\n" + t["answer"].strip(),
    ])
    system = t["system"].strip()
    if shape.bfcl_only:
        system = t["bfcl_system"].strip()
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": user}]
    mock = {"lang": lang, "slots": slot_facts, "scenario_keys": scenario_keys}
    return o, {"common": f["common"], "slots": slot_facts}, messages, mock


def _point_slots(o: outline.Outline, shape: Shape) -> set[str]:
    """Slots that read only fixed levels: a point's own, and the conclusion
    when nothing in the report is a sweep."""
    out = {i.slot for i in o.slots if i.slot.startswith("point:")}
    if shape.of("point") and not shape.of("sweep"):
        out.add("conclusion")
    return out


def _distinct_scenario_names(names: dict[str, str], lang: str) -> dict[str, str]:
    normalized = {key: " ".join(name.split()).casefold() for key, name in names.items()}
    counts = Counter(normalized.values())
    used = set(counts)
    distinct = {}
    for key, name in names.items():
        if counts[normalized[key]] > 1:
            stem = name.strip().removesuffix("场景") if lang == "zh" else name.strip()
            index = 1
            while True:
                candidate = f"{stem}（{index}）场景" if lang == "zh" else f"{stem} ({index})"
                normalized_candidate = " ".join(candidate.split()).casefold()
                if normalized_candidate not in used:
                    used.add(normalized_candidate)
                    name = candidate
                    break
                index += 1
        distinct[key] = name
    return distinct


async def write_language(
    doc: dict[str, Any], shape: Shape, lang: str, labels: list[str],
    cfg: llm.LLMConfig, platform: Platform, log: Log, base_body: dict[str, Any],
    usage: dict[str, int],
) -> dict[str, Any]:
    """One language's report body, checked by us and by the platform."""
    o, f, messages, mock = request_for(doc, shape, lang, labels)
    await log("outline", lang=lang, outline=o.skeleton(), facts=f)
    scenario_keys = [s.key for s in shape.scenarios]
    points = _point_slots(o, shape)
    for round_ in range(cfg.fix_rounds + 1):
        await log("prompt", lang=lang, round=round_, messages=messages[-1:] if round_ else messages)
        started = time.monotonic()
        try:
            reply = await llm.chat(cfg, messages, mock)
        except llm.LLMError as exc:
            raise JobFailed(str(exc)) from exc
        for k, v in reply.usage.items():
            usage[k] = usage.get(k, 0) + v
        answer, parse_problem = checks.parse_answer(reply.text)
        if answer is not None:
            checks.normalize(answer, lang)
        problems = [parse_problem] if parse_problem else checks.check_answer(
            answer or {}, o, f, scenario_keys, points)
        body = None
        if not problems:
            assert answer is not None
            names = {key: answer["scenarios"][key]["name"] for key in scenario_keys}
            if len(shape.of("bfcl")) > 1:
                names = _distinct_scenario_names(names, lang)
            descriptions = {k: v.get("description", "") for k, v in answer["scenarios"].items()}
            body = {
                **base_body,
                "labels": f["common"]["configs"] if labels or shape.bfcl_only else [],
                "lang": lang,
                "title": o.title,
                "markdown": o.assemble(answer["slots"], names, descriptions),
                **({"assets": o.assets} if o.assets else {}),
                "scenario_labels": {
                    k: {"name": name[:64], "description": descriptions[k][:400]}
                    for k, name in names.items()
                },
            }
            try:
                await platform.check(body)
            except PlatformError as exc:
                if isinstance(exc.detail, dict) and exc.detail.get(
                    "error"
                ) == "comparison_snapshot_changed":
                    raise JobFailed(exc.text) from exc
                problems = [f"the platform refused the assembled report: {exc.text}"]
        await log("answer", lang=lang, round=round_, text=reply.text, usage=reply.usage,
                  seconds=round(time.monotonic() - started, 1), problems=problems)
        if not problems and body is not None:
            return body
        if round_ == cfg.fix_rounds or cfg.is_mock:
            tries = ("the mock writes the facts as they are and cannot fix them"
                     if cfg.is_mock else
                     f"the model was asked to fix it {round_} time(s)")
            raise JobFailed(
                f"The {LANG_NAMES[lang]} report was not saved: its text breaks the report's "
                f"rules, and {tries}. " + " ".join(readable(p, o) for p in problems[:6]))
        messages = [*messages, {"role": "assistant", "content": reply.text},
                    {"role": "user", "content": texts(lang)["fix"].format(
                        problems="\n".join(f"- {p}" for p in problems))}]
    raise JobFailed("unreachable")


# -- the whole job ------------------------------------------------------------------------


async def run(
    *, platform: Platform, cfg: llm.LLMConfig, source: dict[str, Any],
    baseline: int | None, attempts: list[int], labels: list[str], langs: list[str],
    log: Log, progress: Callable[..., Awaitable[None]], requested_by: str,
) -> dict[str, Any]:
    """Write and save the report; returns {report_ids, shape, baseline, attempts, usage}."""
    if source.get("kind") == "track":
        await progress(step="reading the track")
        try:
            track = await platform.track(source["slug"])
        except PlatformError as exc:
            raise JobFailed(f"could not read track {source['slug']}: {exc.text}") from exc
        baseline, attempts, why = pick_from_track(track)
        await log("picked", baseline=baseline, attempts=attempts, why=why)
    if not baseline or not attempts:
        raise JobFailed("a report needs a baseline run and at least one attempt")
    try:
        validate_attempt_run_ids(attempts)
        validate_label_count(labels, len(attempts))
    except ValueError as exc:
        raise JobFailed(str(exc)) from exc
    await progress(step="reading the comparison", baseline_run_id=baseline,
                   attempt_run_ids=attempts)
    try:
        doc = await platform.comparison(baseline, attempts, force=bool(source.get("force")))
    except PlatformError as exc:
        raise JobFailed(f"the platform would not compare these runs: {exc.text}") from exc
    shape = shape_of(doc)
    await progress(shape=shape.as_dict())
    if shape.unsupported:
        raise JobFailed("no report outline covers this benchmark: " + "; ".join(shape.unsupported))

    diagnostic = {}
    if not doc.get("comparable", True):
        diagnostic = {
            "comparison_mode": "diagnostic",
            "comparison_reasons": doc.get("reasons", []),
        }
    base_body = {
        "baseline_run_id": baseline,
        "attempt_run_ids": attempts,
        "comparable": bool(doc.get("comparable", True)),
        "comparison_digest": doc["snapshot_digest"],
        "generator": {
            "kind": "autoreport",
            "model": cfg.model if not cfg.is_mock else "mock",
            "base_url": cfg.base_url,
            "requested_by": requested_by,
            **diagnostic,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
        },
    }
    usage: dict[str, int] = {}
    report_ids: dict[str, int] = {}
    for lang in langs:
        await progress(step=f"writing the {lang} report")
        body = await write_language(doc, shape, lang, labels, cfg, platform, log, base_body, usage)
        if cfg.is_mock:
            body["title"] = ("[模拟] " if lang == "zh" else "[mock] ") + body["title"]
        if report_ids:
            body["translation_of"] = report_ids[langs[0]]
        await progress(step=f"saving the {lang} report")
        try:
            saved = await platform.save(body)
        except PlatformError as exc:
            raise JobFailed(
                f"the platform refused to save the {lang} report: {exc.text}") from exc
        report_ids[lang] = saved["id"]
        await log("saved", lang=lang, report_id=saved["id"])
    return {"report_ids": report_ids, "usage": usage}
