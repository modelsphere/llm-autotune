"""A report's outline, planned by the platform from what the runs measured.

The outline is the whole report except its prose: numbered headings in the
report's language, every chart/table/command block in place, and a slot
wherever a paragraph goes. The model fills slots and names scenarios; it never
decides the structure, so a report can only have the sections its data
supports (no "concurrency scaling" for a single fixed level, no quality
section without scores), and its numbering is always right.

Sections by shape (`n` counts on from 2.1):

    Conclusion                 slot · chart summary (when anything has a best level)
    Optimized configuration    command of the best attempt
    1.1 Environment            table setup · table slo
    1.2 Optimization variables table diff per attempt · slot
    1.3 Scenario definitions   table scenarios
    2.n Serving capacity       (sweeps) table summary · slot
    2.n Concurrency scaling    (sweeps, replays) per scenario: chart · slot
    2.n <scenario> at conc. N  (each point) chart · slot
    2.n Agentic dataset        (replays, when there is no sweep) chart · slot
    2.n Answer quality         (quality scores) table quality · slot
    2.n <config>: not finished (each failed attempt) slot
    Appendix                   command of the baseline and of the other attempts
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from autotune_autoreport import bfcl, bfcl_chart
from autotune_autoreport.shape import Shape


@dataclass
class Item:
    kind: str  # heading | block | table | slot
    text: str = ""  # heading text, or a block's markdown
    level: int = 0
    slot: str = ""  # slot id
    guidance: str = ""  # slot guidance key (prompts' `slots`)


@dataclass
class Outline:
    lang: str
    title: str
    items: list[Item] = field(default_factory=list)
    figures: dict[str, str] = field(default_factory=dict)  # what → "Figure 2"
    recommended_config: str | None = None
    assets: list[dict[str, str]] = field(default_factory=list)

    @property
    def slots(self) -> list[Item]:
        return [i for i in self.items if i.kind == "slot"]

    def section_of(self, slot: str) -> str:
        """The heading a slot's paragraph sits under, as the report reads it."""
        heading = ""
        for i in self.items:
            if i.kind == "heading":
                heading = i.text
            elif i.kind == "slot" and i.slot == slot:
                return heading.split("{scenario:")[0].strip() or heading
        return slot

    def skeleton(self, *, include_tables: bool = True) -> str:
        """The outline as the model sees it: markdown with each slot marked."""
        out = [f"# {self.title}", ""]
        for i in self.items:
            if i.kind == "heading":
                out += ["#" * i.level + " " + i.text, ""]
            elif i.kind == "block":
                out += [i.text, ""]
            elif i.kind == "table":
                if include_tables:
                    out += [i.text, ""]
            else:
                out += [f"[[slot {i.slot}]]", ""]
        return "\n".join(out).rstrip() + "\n"

    def assemble(self, prose: dict[str, str], scenario_names: dict[str, str],
                 descriptions: dict[str, str] | None = None) -> str:
        """The report's markdown: the outline with every slot filled and every
        scenario heading named."""
        out = [f"# {self.title}", ""]
        for i in self.items:
            if i.kind == "heading":
                text = i.text
                for key, name in scenario_names.items():
                    text = text.replace(f"{{scenario:{key}}}", name)
                out += ["#" * i.level + " " + text, ""]
            elif i.kind == "table":
                text = i.text
                for key, name in scenario_names.items():
                    text = text.replace(bfcl.markdown_cell(f"{{scenario:{key}}}"),
                                        bfcl.markdown_cell(name)).replace(
                        bfcl.markdown_cell(f"{{description:{key}}}"),
                        bfcl.markdown_cell((descriptions or {}).get(key)),
                    )
                if text:
                    out += [text, ""]
            elif i.kind == "block":
                out += [i.text, ""]
            else:
                out += [prose.get(i.slot, "").strip(), ""]
        return "\n".join(out).rstrip() + "\n"


def _block(kind: str, **params: Any) -> Item:
    body = "\n".join(f"{k}: {v}" for k, v in params.items())
    return Item("block", f"```{kind}\n{body}\n```")


def best_position(doc: dict[str, Any]) -> int:
    """The attempt the conclusion leads with: the platform's best overall,
    else the first that finished, else the first."""
    attempts = doc.get("attempts", [])
    overall = (doc.get("best") or {}).get("overall") or {}
    for a in attempts:
        if overall.get("run_id") == a["run_id"]:
            return a["position"]
    for a in attempts:
        if a["results"].get("status") == "measured":
            return a["position"]
    return attempts[0]["position"] if attempts else 1


def build(doc: dict[str, Any], shape: Shape, lang: str, text: dict[str, Any],
          names: dict[int, str], facts: dict[str, Any]) -> Outline:
    h = text["headings"]
    bfcl_labels = text["bfcl_labels"]
    group = doc.get("group") or {}
    env = doc["baseline"].get("environment") or {}
    model = group.get("model_name") or doc["baseline"]["launch"]["config"].get(
        "served_model_name") or "the model"
    card = group.get("gpu_type") or env.get("card_type") or env.get("gpu_name") or "GPU"
    bfcl_scenarios = [facts[f"bfcl:{s.key}"] for s in shape.of("bfcl")]
    diagnostic = bool(bfcl_scenarios) and not doc.get("comparable", True)
    standalone = shape.bfcl_only and not diagnostic
    title = h["diagnostic_title" if diagnostic else "title"]
    o = Outline(lang=lang, title=title.format(model=model, card=card))
    figure = table = 0
    fig_word, table_word = ("图", "表") if lang == "zh" else ("Figure", "Table")

    def chart(what: str, **params: Any) -> None:
        nonlocal figure
        figure += 1
        o.figures[what] = f"{fig_word} {figure}"
        o.items.append(_block("chart", **params))

    def numbered_table(what: str, **params: Any) -> None:
        nonlocal table
        table += 1
        o.figures[what] = f"{table_word} {table}"
        o.items.append(_block("table", **params))

    def heading(level: int, words: str) -> None:
        o.items.append(Item("heading", words, level=level))

    def slot(slot_id: str, guidance: str) -> None:
        o.items.append(Item("slot", slot=slot_id, guidance=guidance))

    attempts = doc.get("attempts", [])
    best = (bfcl.recommended_attempt(doc, bfcl_scenarios) if bfcl_scenarios
            else best_position(doc))
    sweeps, points, replays = shape.of("sweep"), shape.of("point"), shape.of("replay")

    heading(2, h["conclusion"])
    if diagnostic:
        o.items.append(Item("table", bfcl_labels["diagnostic"]))
    guidance = ("diagnostic" if diagnostic else "bfcl_conclusion" if shape.bfcl_only else
                "mixed_conclusion" if bfcl_scenarios else "conclusion")
    slot("conclusion", guidance)
    if standalone:
        for index, scenario in enumerate(bfcl_scenarios, 1):
            filename = f"bfcl-normalized-tpm-{index}-{lang}.svg"
            asset = bfcl_chart.normalized_tpm_asset(scenario, bfcl_labels, filename)
            if asset:
                if len(bfcl_scenarios) > 1:
                    name = bfcl.markdown_cell(f"{{scenario:{scenario['scenario']}}}")
                    o.items.append(Item("table", f"**{name}**"))
                title = bfcl_labels["normalized_tpm_chart"]
                o.items.append(Item("block", f"![{title}]({filename})"))
                o.assets.append(asset)
    if shape.bfcl_only and diagnostic:
        o.items.append(Item("table", bfcl.summary_table(bfcl_scenarios, bfcl_labels)))
    if (sweeps or any(s.schedule != "timed" for s in replays)) and not diagnostic:
        chart("summary chart", type="summary")
    if best is not None:
        if bfcl_scenarios:
            o.recommended_config = next(names[a["run_id"]] for a in attempts
                                        if a["position"] == best)
        heading(3, h["optimized_config"])
        o.items.append(_block("command", config=best))

    heading(2, h["setup"])
    heading(3, h["environment"])
    o.items.append(_block("table", type="setup"))
    if not diagnostic and (not bfcl_scenarios or sweeps or points or replays):
        o.items.append(_block("table", type="slo"))
    if diagnostic:
        o.items.append(Item("table", bfcl.current_gate_table(doc, bfcl_labels)))
    heading(3, h["variables"])
    for a in attempts:
        o.items.append(_block("table", type="diff", attempt=a["position"]))
    slot("variables", "variables")
    heading(3, h["bfcl_protocol"] if shape.bfcl_only and diagnostic else h["scenario_defs"])
    if standalone:
        o.items.append(Item("table", bfcl.scenarios_table(bfcl_scenarios, bfcl_labels)))
    else:
        if not shape.bfcl_only:
            o.items.append(_block("table", type="scenarios"))
        for scenario in bfcl_scenarios:
            o.items.append(Item("table", bfcl.protocol_table(
                scenario, bfcl_labels,
                multiple=len(bfcl_scenarios) > 1 or not shape.bfcl_only, diagnostic=diagnostic,
            )))

    heading(2, h["results"])
    n = 0

    def number() -> str:
        nonlocal n
        n += 1
        return f"2.{n}"

    if sweeps:
        heading(3, h["capacity"].format(n=number()))
        if bfcl_scenarios:
            o.items.append(Item("table", bfcl.performance_capacity_table(
                facts["capacity"], bfcl_labels,
            )))
        else:
            numbered_table("summary table", type="summary")
        slot("capacity", "diagnostic" if diagnostic else
             "mixed_capacity" if bfcl_scenarios else "capacity")
        sub = number()
        heading(3, h["scaling"].format(n=sub))
        k = 0
        for s in sweeps:
            k += 1
            heading(4, f"{sub}.{k} {{scenario:{s.key}}}")
            if not diagnostic:
                chart(f"{s.key} chart", type="sweep", scenario=s.key)
            slot(f"sweep:{s.key}", "diagnostic" if diagnostic else "sweep")
        for s in replays:
            k += 1
            heading(4, f"{sub}.{k} " + h["timed" if s.schedule == "timed" else "agentic"].format(
                n="", scenario=f"{{scenario:{s.key}}}", concurrency=s.concurrency or "?").strip())
            if not diagnostic:
                chart(f"{s.key} chart", type="agentic", scenario=s.key)
            slot(f"replay:{s.key}", "diagnostic" if diagnostic else
                 "timed" if s.schedule == "timed" else "replay")
    for s in points:
        heading(3, h["point"].format(
            n=number(), scenario=f"{{scenario:{s.key}}}", concurrency=s.concurrency or "?"))
        if not diagnostic:
            chart(f"{s.key} chart", type="sweep", scenario=s.key)
        slot(f"point:{s.key}", "diagnostic" if diagnostic else "point")
    if not sweeps:
        for s in replays:
            heading(3, h["timed" if s.schedule == "timed" else "agentic"].format(
                n=number(), scenario=f"{{scenario:{s.key}}}", concurrency=s.concurrency or "?"))
            if not diagnostic:
                chart(f"{s.key} chart", type="agentic", scenario=s.key)
            slot(f"replay:{s.key}", "diagnostic" if diagnostic else
                 "timed" if s.schedule == "timed" else "replay")
    for s in shape.of("bfcl"):
        heading(3, h["bfcl"].format(n=number(), scenario=f"{{scenario:{s.key}}}"))
        scenario = facts[f"bfcl:{s.key}"]
        scan = any(row["scan_mode"] for row in scenario["configs"])
        if not diagnostic:
            caption = f"{fig_word} {figure + 1}"
            title = f"{caption} · BFCL V4"
            filename = f"bfcl-{figure + 1}-{lang}.svg"
            asset = bfcl_chart.asset(doc, s.key, names, bfcl_labels, scan=scan,
                                     filename=filename, title=title, facts=scenario)
            if asset:
                figure += 1
                o.figures[f"{s.key} chart"] = caption
                o.items.append(Item("block", f"![{title}]({filename})"))
                o.assets.append(asset)
                if standalone:
                    o.items.append(Item("table", bfcl_labels["chart_note"]))
                    if scan:
                        o.items.append(Item("table", bfcl.scan_uptime_note(scenario, bfcl_labels)))
        if standalone:
            slot(f"bfcl:{s.key}", "bfcl")
            if scan:
                o.items.append(Item("table", bfcl.selected_table(scenario, bfcl_labels)))
            o.items.append(Item("table", bfcl.results_table(scenario, bfcl_labels)))
            o.items.append(Item("table", bfcl.thresholds_note(scenario, bfcl_labels)))
            if scan:
                o.items.append(Item("table", bfcl.scan_table(scenario, bfcl_labels)))
            continue
        o.items.append(Item("table", bfcl.verdict_table(scenario, bfcl_labels)))
        if scan:
            o.items.append(Item("table", bfcl.scan_table(scenario, bfcl_labels)))
            o.items.append(Item("table", bfcl.points_table(scenario, bfcl_labels)))
        o.items.append(Item("table", bfcl.fixed_telemetry_table(scenario, bfcl_labels)))
        if not shape.bfcl_only:
            o.items.append(Item("table", bfcl.summary_table([scenario], bfcl_labels)))
        slot(f"bfcl:{s.key}", "diagnostic" if diagnostic else "bfcl")
    if bfcl_scenarios:
        o.items.append(Item("table", bfcl.board_columns_table(doc, names, bfcl_labels)))
    if shape.quality and not diagnostic:
        heading(3, h["quality"].format(n=number()))
        if standalone:
            table += 1
            caption = f"{table_word} {table}"
            o.figures["quality table"] = caption
            rows = bfcl.quality_table(doc, shape.quality, names, bfcl_labels,
                                      text["words"]["points"], bfcl_scenarios)
            title = f"**{caption} {bfcl_labels['quality_caption']}**"
            o.items.append(Item("table", f"{title}\n\n{rows}"))
        else:
            numbered_table("quality table", type="quality")
        slot("quality", "quality")
    for a in attempts:
        if a["results"].get("status") != "measured":
            heading(3, h["failed"].format(n=number(), config=names[a["run_id"]]))
            slot(f"failed:{a['position']}", "failed")

    heading(2, h["appendix"])
    heading(3, names[doc["baseline"]["run_id"]])
    o.items.append(_block("command", config="baseline"))
    for a in attempts:
        if a["position"] != best:
            heading(3, names[a["run_id"]])
            o.items.append(_block("command", config=a["position"]))
    return o
