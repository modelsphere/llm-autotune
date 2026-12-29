"""Static BFCL figures for Markdown, the report page, and offline exports."""

from __future__ import annotations

import base64
import math
import re
from xml.etree import ElementTree as ET

from autotune_autoreport.bfcl import accuracy_score
from autotune_autoreport.bfcl_comparison import flag

_COLORS = ("#8c9bb0", "#ee7b30", "#2f9e77", "#7a5cc2", "#d1495b", "#3a7bd5")
_WIDTH = 900
_PLOT_HEIGHT = 172
_PANEL_HEIGHT = 253


def _element(parent: ET.Element, tag: str, text: str = "", **attrs: object) -> ET.Element:
    node = ET.SubElement(parent, tag, {k.replace("_", "-"): str(v) for k, v in attrs.items()})
    if text:
        node.text = re.sub(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]",
                           "", text)
    return node


def _short_legend_label(label: str, width: int = 24) -> str:
    if len(label) <= width:
        return label
    head = width // 2
    tail = width - head - 1
    return f"{label[:head]}…{label[-tail:]}"


def _series_stroke(index: int) -> dict[str, str]:
    cycle, color_index = divmod(index, len(_COLORS))
    stroke = {"stroke": _COLORS[color_index], "stroke_width": "2"}
    if cycle:
        stroke["stroke_dasharray"] = f"5 3 {2 * cycle} 3"
    return stroke


def _value(metrics: dict, metric: str) -> float | None:
    raw = metrics.get(metric)
    if (isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw)
            and raw >= 0 and (metric != "accuracy" or raw <= 1)):
        return float(raw)
    return None


def _panel(svg: ET.Element, metric: str, label: str, series: list[dict], top: int,
           concurrency: list[int], concurrency_label: str, left: int, right: int,
           states: list[dict[int, str]]) -> None:
    scan = bool(concurrency)
    bottom = top + 30 + _PLOT_HEIGHT
    values = [v for data in series for v in data.values() if v is not None]
    maximum = 1 if metric == "accuracy" else max(1, math.ceil(max(values) / 4) * 4)
    start = concurrency[0] if scan else 0
    span = max(concurrency[-1] - start, 1) if scan else 1

    def x(point: int) -> float:
        if len(concurrency) == 1:
            return (left + right) / 2
        return left + (right - left) * (point - start) / span

    def y(value: float) -> float:
        return bottom - _PLOT_HEIGHT * value / maximum

    _element(svg, "text", label, x=left, y=top + 16, font_weight=600)
    for tick in range(5):
        value = maximum * tick / 4
        row = y(value)
        _element(svg, "line", x1=left, x2=right, y1=row, y2=row, stroke="#cbd5e1")
        tick_label = f"{value:.0%}" if metric == "accuracy" else f"{value:,.0f}"
        _element(svg, "text", tick_label, x=left - 9, y=row + 4, text_anchor="end",
                 font_size=11)
    if scan:
        last_point = concurrency[-1]
        min_spacing = 38
        previous_x = -math.inf
        for point in concurrency:
            px = x(point)
            if point != last_point and min(px - previous_x, x(last_point) - px) < min_spacing:
                continue
            _element(svg, "text", str(point), x=px, y=bottom + 17,
                     text_anchor="middle", font_size=11)
            previous_x = px
        _element(svg, "text", concurrency_label, x=(left + right) / 2, y=bottom + 35,
                 text_anchor="middle", font_size=12)

    markers = _element(svg, "g", pointer_events="none") if scan and states else None
    label_boxes: list[tuple[float, float, float, float]] = []
    for index, data in enumerate(series):
        stroke = _series_stroke(index)
        color = stroke["stroke"]
        if scan:
            segment = []
            for point in [*concurrency, None]:
                value = data.get(point)
                if value is None:
                    if len(segment) > 1:
                        _element(svg, "polyline", points=" ".join(segment), fill="none",
                                 **stroke)
                    segment.clear()
                    continue
                px, py = x(point), y(value)
                segment.append(f"{px:.2f},{py:.2f}")
                if "stroke_dasharray" in stroke:
                    dot = _element(svg, "circle", cx=px, cy=py, r=3.8, fill="white", stroke=color)
                else:
                    dot = _element(svg, "circle", cx=px, cy=py, r=3.8, fill=color)
                number = accuracy_score(value) if metric == "accuracy" else f"{value:,.2f}"
                _element(dot, "title", f"{point} · {number}")
                state = states[index].get(point) if states else None
                if state == "selected":
                    _element(markers, "circle", cx=px, cy=py, r=7, fill="none", stroke=color,
                             stroke_width=2)
                    anchor = "start" if px < (left + right) / 2 else "end"
                    offset = 10 if anchor == "start" else -10
                    shown = number if metric == "accuracy" else number.rstrip("0").rstrip(".")
                    label_x = px + offset
                    width = 9 * len(shown) + 4
                    start_x = label_x if anchor == "start" else label_x - width
                    end_x = start_x + width
                    offsets = (-10, 16) if index % 2 else (16, -10)
                    for dy in offsets:
                        label_y = py + dy
                        start_y, end_y = label_y - 13, label_y + 3
                        if any(start_x < x2 and x1 < end_x and start_y < y2 and y1 < end_y
                               for x1, y1, x2, y2 in label_boxes):
                            continue
                        label_boxes.append((start_x, start_y, end_x, end_y))
                        _element(markers, "text", shown, x=label_x, y=label_y,
                                 text_anchor=anchor, font_size=13, font_weight=600, fill="#334155")
                        break
                elif state == "ineligible":
                    for delta in (-4, 4):
                        _element(markers, "line", x1=px - 4, x2=px + 4,
                                 y1=py - delta, y2=py + delta, stroke="#994c12", stroke_width=2)
        elif (value := data.get(None)) is not None:
            step = (right - left) / len(series)
            width = min(64, step * 0.7)
            px = left + step * (index + 0.5) - width / 2
            height = max(1, bottom - y(value))
            bar = _element(svg, "rect", x=px, y=bottom - height, width=width, height=height,
                           rx=2, fill=color)
            number = accuracy_score(value) if metric == "accuracy" else f"{value:,.2f}"
            _element(bar, "title", number or "")
            shown = number if metric == "accuracy" else f"{value:,.2f}".rstrip("0").rstrip(".")
            _element(svg, "text", shown or "",
                     x=px + width / 2, y=bottom - height - 5,
                     text_anchor="middle", font_size=11)

    if markers is not None:
        svg.remove(markers)
        svg.append(markers)


def asset(doc: dict, key: str, names: dict[int, str], labels: dict, *, scan: bool,
          filename: str, title: str, facts: dict | None = None) -> dict[str, str] | None:
    """Draw only recorded values, with gaps at failed or unmeasured scan points."""
    runs = [doc["baseline"], *doc["attempts"]]
    scenarios = [
        next((s for s in run["results"]["scenarios"] if s["key"] == key), {})
        for run in runs
    ]
    measurements = [
        {level["concurrency"]: level["metrics"] for level in s.get("levels", [])}
        if scan else {None: s.get("metrics", {})}
        for s in scenarios
    ]
    concurrency = []
    if scan:
        measured = {point for row in measurements for point in row}
        planned = {point for s in scenarios
                   for point in ((s.get("summary") or {}).get("concurrency_grid") or [])
                   if type(point) is int and point > 0}
        concurrency = sorted(measured | planned)
    states = [{point["case_concurrency"]: "selected" if point["selected"] else "ineligible"
               for point in row["levels"] if point["valid"] is not False
               and (point["selected"] or (not row["scan_canceled"] and point["eligible"] is False))}
              for row in facts["configs"]] if scan and facts else []
    panels = []
    metrics = ("total_tpm", "accuracy", "ttft_p50_ms") if scan else (
        "accuracy", "passed_cases_per_hour")
    for metric in metrics:
        series = [
            {point: None if flag(m.get("valid")) is False else _value(m, metric)
             for point, m in row.items()}
            for row in measurements
        ]
        if any(value is not None for data in series for value in data.values()):
            panels.append((metric, series))
    if not panels:
        return None

    top = 60 + 23 * math.ceil(len(runs) / 2)
    height = top + _PANEL_HEIGHT * (len(panels) if scan else 1) + (24 if any(states) else 0)
    svg = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg", "viewBox": f"0 0 {_WIDTH} {height}",
        "width": str(_WIDTH), "height": str(height), "role": "img", "aria-labelledby": "title",
        "font-family": "system-ui,sans-serif", "font-size": "14", "fill": "#1e293b",
    })
    _element(svg, "title", title, id="title")
    _element(svg, "rect", width=_WIDTH, height=height, rx=8, fill="#fff")
    _element(svg, "text", title, x=_WIDTH / 2, y=25,
             font_weight=600, font_size=17, text_anchor="middle")
    params = next((module.get("params") or {} for module in
                   doc.get("benchmark", {}).get("modules", []) if module["key"] == key), {})
    if task_set := params.get("task_set"):
        _element(svg, "text", str(task_set), x=_WIDTH / 2, y=43,
                 text_anchor="middle", font_size=12, fill="#64748b")
    legend_labels = [" ".join(names[run["run_id"]].split()) for run in runs]
    visible_labels = [_short_legend_label(label) for label in legend_labels]
    if len(set(visible_labels)) < len(visible_labels):
        # Prefix the report's configuration order when shortened names still collide.
        for index, label in enumerate(legend_labels, 1):
            prefix = f"{index}. "
            visible_labels[index - 1] = prefix + _short_legend_label(label, 24 - len(prefix))
    legend_margin = 48
    legend_column_width = (_WIDTH - 2 * legend_margin) // 2
    for index, (label, shown) in enumerate(zip(legend_labels, visible_labels, strict=True)):
        x = legend_margin + (index % 2) * legend_column_width
        y = 66 + (index // 2) * 23
        if scan:
            swatch = _element(svg, "g")
            _element(swatch, "line", x1=x - 14, x2=x + 12, y1=y - 4, y2=y - 4,
                     **_series_stroke(index))
        else:
            _element(svg, "rect", x=x, y=y - 10, width=12, height=12, rx=2,
                     fill=_COLORS[index % len(_COLORS)])
        node = _element(svg, "text", shown, x=x + 19, y=y, font_size=13)
        _element(node, "title", label)
    panel_width = _WIDTH if scan else _WIDTH // len(panels)
    titles = {"total_tpm": labels["total_tpm"],
              "ttft_p50_ms": labels.get("answer_ttft", "Answer TTFT") + " p50 (ms)"}
    for index, (metric, series) in enumerate(panels):
        column = 0 if scan else index
        left = column * panel_width + 68
        right = (column + 1) * panel_width - 32
        label = titles[metric] if metric in titles else labels[metric]
        panel_top = top + index * _PANEL_HEIGHT if scan else top
        _panel(svg, metric, label, series, panel_top, concurrency, labels["case_concurrency"],
               left, right, states)
    if any(states):
        _element(svg, "text", f"◎ {labels['selected']}     × {labels['ineligible']}",
                 x=68, y=height - 13, font_size=12, fill="#64748b")
    return {"name": filename, "content_type": "image/svg+xml",
            "data_base64": base64.b64encode(ET.tostring(svg, encoding="utf-8")).decode("ascii")}


def normalized_tpm_asset(scenario: dict, labels: dict, filename: str) -> dict[str, str] | None:
    """Compare normalized total TPM at each configuration's qualified scan point."""
    bars = []
    for index, row in enumerate(scenario["configs"]):
        point = next((point for point in row["levels"] if point["selected"]), None)
        value = point["normalized_tpm_value"] if point else None
        if value is not None and value >= 0:
            bars.append((index, row["config"], value))
        elif not bars:
            return None
    if len(bars) < 2 or not bars[0][2]:
        return None

    height = 260
    svg = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg", "viewBox": f"0 0 {_WIDTH} {height}",
        "width": str(_WIDTH), "height": str(height), "role": "img", "aria-labelledby": "title",
        "font-family": "system-ui,sans-serif", "font-size": "14", "fill": "#1e293b",
    })
    title = labels["normalized_tpm_chart"]
    _element(svg, "title", title, id="title")
    _element(svg, "rect", width=_WIDTH, height=height, rx=8, fill="#fff")
    _element(svg, "text", title, x=_WIDTH / 2, y=25, text_anchor="middle",
             font_size=17, font_weight=600)
    target_step = max(1, max(value for _, _, value in bars) / 4)
    magnitude = 10 ** math.floor(math.log10(target_step))
    step = next(tick * magnitude for tick in (1, 2, 5, 10) if tick * magnitude >= target_step)
    maximum = 4 * step
    bottom = 215
    for tick in range(5):
        y = bottom - 150 * tick / 4
        _element(svg, "line", x1=82, x2=_WIDTH - 32, y1=y, y2=y, stroke="#cbd5e1")
        _element(svg, "text", f"{tick * step:,}", x=73, y=y + 4,
                 text_anchor="end", font_size=11)
    baseline = bars[0][2]
    column = (_WIDTH - 114) / len(bars)
    for i, (config_index, name, value) in enumerate(bars):
        x = 82 + (i + 0.5) * column
        bar_height = 150 * value / maximum
        y = bottom - bar_height
        color = _COLORS[config_index % len(_COLORS)]
        width = min(64, column * 0.65)
        _element(svg, "rect", x=x - width / 2, y=y, width=width, height=bar_height,
                 rx=2, fill=color)
        change = f" ({value / baseline - 1:+.1%})" if i else ""
        _element(svg, "text", f"{value:,.0f}{change}", x=x, y=y - 9,
                 text_anchor="middle", font_weight=600)
        name_node = _element(svg, "text", _short_legend_label(name), x=x, y=239,
                             text_anchor="middle", font_size=13)
        _element(name_node, "title", name)
    return {"name": filename, "content_type": "image/svg+xml",
            "data_base64": base64.b64encode(ET.tostring(svg, encoding="utf-8")).decode("ascii")}
