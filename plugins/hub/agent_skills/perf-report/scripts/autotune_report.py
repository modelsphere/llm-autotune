#!/usr/bin/env python3
"""The perf-report skill's one tool: talk to the LLM AutoTune agent API.

    autotune_report.py tracks
    autotune_report.py track <slug>
    autotune_report.py compare --baseline s1 --attempts s3,s4 --out work/ [--force]
    autotune_report.py check --markdown work/report.en.md --comparison work/comparison.json
    autotune_report.py save --title T --markdown work/report.en.md
        --comparison work/comparison.json [--lang en] [--translation-of ID] [--labels A,B]
        [--scenarios work/scenarios.en.json]

`compare` writes work/comparison.json (the facts) and work/blocks.md (every
chart/table/command block these runs can draw, ready to paste). `check` runs
every save-time check without saving. `save` prints the report id — pass it
as --translation-of when saving the other language.

`--scenarios` takes a JSON file naming the scenarios in this report's
language, so every chart and table calls them what the prose does:

    {"perf_guidellm_sweep": {"name": "Agent long-context",
                             "description": "One agent call carrying a long task context."}}

Environment: AUTOTUNE_URL (the platform API), AUTOTUNE_API_KEY, and optionally
AUTOTUNE_UI_URL (the web UI, for full report links). Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from bfcl_comparison import add_protocol_reasons, apply_report_winner, bfcl_keys


# -- http ------------------------------------------------------------------------


def _base() -> str:
    url = os.environ.get("AUTOTUNE_URL", "").rstrip("/")
    if not url:
        sys.exit("AUTOTUNE_URL is not set (e.g. http://autotune.example:28100)")
    return url


def _headers() -> dict[str, str]:
    key = os.environ.get("AUTOTUNE_API_KEY", "")
    if not key:
        sys.exit("AUTOTUNE_API_KEY is not set")
    return {"X-API-Key": key, "Accept": "application/json"}


def _request(method: str, path: str, *, params: dict[str, Any] | None = None,
             body: dict[str, Any] | None = None) -> Any:
    url = _base() + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    data = json.dumps(body).encode() if body is not None else None
    headers = _headers()
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode(errors="replace")
        try:
            detail = json.loads(payload).get("detail", payload)
        except json.JSONDecodeError:
            detail = payload
        raise SystemExit(f"{method} {path} -> {exc.code}\n{json.dumps(detail, indent=2, ensure_ascii=False)}")
    return json.loads(raw) if raw else None


def _get(path: str, **params: Any) -> Any:
    return _request("GET", path, params=params)


# -- commands -------------------------------------------------------------------------


def cmd_tracks(_: argparse.Namespace) -> None:
    rows = _get("/api/agent/v1/tracks")
    if not rows:
        print("no tracks")
        return
    print(f"{'slug':28} {'model':28} {'gpu':8} {'runs':>4} {'measured':>8}  ranking metric")
    for t in rows:
        print(f"{t['slug']:28} {t['model_name'][:28]:28} {t['gpu_type']:8} "
              f"{t['run_count']:>4} {t['measured_count']:>8}  {t['ranking_metric']}")


def cmd_track(args: argparse.Namespace) -> None:
    doc = _get(f"/api/agent/v1/tracks/{args.slug}")
    print(f"{doc['name']}  ({doc['model_name']} · {doc['gpu_type']}, {doc['status']})")
    platform = doc["benchmark"]["platform"]
    if platform.get("gate_text"):
        print(f"gate: {platform['gate_text']}   ranking: {platform.get('ranking_metric', '')}")
    print()
    print(f"{'sel':6} {'run':>5} {'name':30} {'status':9} {'engine':18} {'cards':>5} "
          f"{'headline':>12}  notes")
    for r in doc["runs"]:
        engine = f"{r['engine']} {r['engine_version']}".strip()
        head = r["headline"].get("ranking_value")
        ref = " (reference)" if r.get("is_reference") else ""
        print(f"s{r['submission_id']:<5} {r['run_id']:>5} {r['name'][:30]:30} {r['status']:9} "
              f"{engine[:18]:18} {r['cards']:>5} {('—' if head is None else f'{head:,.0f}'):>12}  "
              f"{r['notes'][:50]}{ref}")
    if args.json:
        print(json.dumps(doc, indent=2, ensure_ascii=False))


def _fresh(out: Path) -> None:
    """Start the work dir empty. Whatever an earlier report left there (its
    markdown, scenario names, comparison) is moved to .previous/<time>/, not
    deleted — and not read: a report is written from this comparison only."""
    out.mkdir(parents=True, exist_ok=True)
    old = [p for p in out.iterdir() if p.name != ".previous"]
    if not old:
        return
    import time
    dest = out / ".previous" / time.strftime("%Y%m%dT%H%M%S")
    dest.mkdir(parents=True, exist_ok=True)
    for p in old:
        p.rename(dest / p.name)
    print(f"moved {len(old)} earlier file(s) out of {out} to {dest} — do not read them")


def cmd_compare(args: argparse.Namespace) -> None:
    out = Path(args.out)
    _fresh(out)
    doc = _get(
        "/api/agent/v1/comparison",
        baseline=args.baseline, attempts=args.attempts,
        force="true" if args.force else None,
        series_metrics=args.series_metrics or None,
    )
    keys = bfcl_keys(doc)
    finalized = (doc.get("extensions") or {}).get("autoreport") or {}
    if keys and not finalized:
        benchmarks = {doc["baseline"]["run_id"]: doc["benchmark"]}
        for attempt in doc["attempts"]:
            rid = attempt["run_id"]
            benchmarks[rid] = _get(f"/api/agent/v1/runs/{rid}/benchmark")
        add_protocol_reasons(doc, benchmarks, keys)
        apply_report_winner(doc, keys)
    if keys:
        if not doc["comparable"]:
            missing_module = any(r["code"] == "bfcl_module_differs" for r in doc["reasons"])
            if not args.force or missing_module:
                raise SystemExit("NOT COMPARABLE\n" + json.dumps(doc["reasons"], indent=2))
    if (keys and not finalized) or args.series_metrics:
        # A locally amended comparison or a custom series differs from the
        # server snapshot that the report endpoint rebuilds.
        doc.pop("snapshot_digest", None)
    doc.pop("rendered", None)
    doc.pop("_bfcl_benchmarks", None)
    print(f"baseline: {doc['baseline']['label']} (run {doc['baseline']['run_id']})")
    for a in doc["attempts"]:
        print(f"attempt {a['position']}: {a['label']} (run {a['run_id']}) "
              f"status={a['results']['status']}")
    # The numbers a report leads with: normalized throughput (8 GPUs) at each
    # config's best concurrency within SLO, and its change.
    print("\noperating points (performance: normalized tok/s; BFCL: total TPM):")
    runs = [doc["baseline"], *doc["attempts"]]
    for s0 in doc["baseline"]["results"]["scenarios"]:
        parts = []
        for r in runs:
            s = next((x for x in r["results"]["scenarios"] if x["key"] == s0["key"]), None)
            best = (s or {}).get("best_level") or {}
            bfcl = s0["kind"] == "bfcl"
            if bfcl:
                v = ((s or {}).get("metrics") or {}).get("total_tpm")
                concurrency = best.get("case_concurrency")
                text = (f"{v:,.0f} TPM @ case concurrency {concurrency:g}"
                        if v is not None and concurrency is not None else "—")
            else:
                v = best.get("total_tps_per_machine")
                text = f"{v:,.0f} tok/s @ c{best.get('concurrency'):g}" if v is not None else "—"
            if doc["comparable"] and r is not doc["baseline"]:
                d = next((x for x in r["deltas"]["scenarios"] if x["key"] == s0["key"]), {})
                metric = "total_tpm" if bfcl else "total_tps_per_machine"
                section = "metrics" if bfcl else "best_level"
                pct = ((d.get(section) or {}).get(metric) or {}).get("pct")
                text += f" ({pct:+.2f}%)" if pct is not None else ""
            parts.append(text)
        print(f"  {s0['key']} ({s0['label']}): " + "  →  ".join(parts))
    if not doc["comparable"]:
        print("\nNOT COMPARABLE — the report must say so. Reasons:")
        for r in doc["reasons"]:
            print("  -", json.dumps(r, ensure_ascii=False))
        # Keep measured data for diagnostics and remove derived comparisons from the brief.
        doc["best"] = {}
        doc["series"] = []
        for attempt in doc["attempts"]:
            attempt.pop("deltas", None)
            attempt.pop("deltas_vs_previous", None)
    (out / "comparison.json").write_text(
        json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8",
    )
    print(f"wrote {out / 'comparison.json'}")
    best = doc["best"].get("overall")
    if best and doc["comparable"]:
        print(f"best overall: {best['label']} (run {best['run_id']}) by {best['by']}")
    # A sweep that is marked measured but has no concurrency levels cannot be read or
    # drawn: the platform has the verdict without the data behind it. Say so here so the
    # report names the gap instead of writing bullets around an empty chart.
    for r in [doc["baseline"], *doc["attempts"]]:
        for s in r["results"]["scenarios"]:
            if s["kind"] == "sweep" and not s.get("levels"):
                print(f"DATA GAP: {r['label']} (run {r['run_id']}) scenario {s['key']} "
                      f"({s.get('label')}) has no concurrency levels — report it as missing data, "
                      "do not read numbers into it")
    blocks = _get(
        "/api/agent/v1/report-blocks",
        baseline=args.baseline, attempts=args.attempts,
        force="true" if args.force else None,
    )
    if keys and not doc["comparable"]:
        # Results blocks draw shared curves or baseline deltas from the server snapshot.
        blocks = [b for b in blocks if b["block"] == "command" or (
            b["block"] == "table" and b["type"] in ("setup", "scenarios", "diff")
        )]
    lines = ["# Blocks these runs can draw\n",
             "Paste a block where it belongs in the report. The platform draws it from the",
             "frozen comparison, in the report's language. Do not change the lines inside.\n"]
    for b in blocks:
        lines += [f"## {b['block']}: {b['type']}"
                  + (f" ({', '.join(f'{k}={v}' for k, v in b['params'].items())})" if b["params"] else ""),
                  "", b["description"], "", b["markdown"], ""]
    (out / "blocks.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {out / 'blocks.md'} ({len(blocks)} blocks)")


def _report_body(args: argparse.Namespace) -> dict[str, Any]:
    doc = json.loads(Path(args.comparison).read_text(encoding="utf-8"))
    generator = {"agent": "claude-code", "skill": "perf-report"}
    for kv in getattr(args, "generator", None) or []:
        k, _, v = kv.partition("=")
        generator[k] = v
    body: dict[str, Any] = {
        "title": getattr(args, "title", None) or "check",
        "baseline_run_id": doc["baseline"]["run_id"],
        "attempt_run_ids": [a["run_id"] for a in doc["attempts"]],
        "comparable": bool(doc.get("comparable", True)),
        "markdown": Path(args.markdown).read_text(encoding="utf-8"),
        "generator": generator,
        "lang": args.lang,
    }
    if doc.get("snapshot_digest"):
        body["comparison_digest"] = doc["snapshot_digest"]
    elif not body["comparable"]:
        body["comparison_reasons"] = doc.get("reasons", [])
    if getattr(args, "translation_of", None):
        body["translation_of"] = int(args.translation_of)
    if args.labels:
        body["labels"] = [x.strip() for x in args.labels.split(",")]
    if getattr(args, "scenarios", ""):
        body["scenario_labels"] = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
    return body


def cmd_check(args: argparse.Namespace) -> None:
    body = _report_body(args)
    path = "/api/agent/v1/reports?" + urllib.parse.urlencode({"dry_run": "true"})
    result = _request("POST", path, body=body)
    print(f"ok: {result['blocks']} blocks resolve, comparable={result['comparable']}")


def cmd_save(args: argparse.Namespace) -> None:
    saved = _request("POST", "/api/agent/v1/reports", body=_report_body(args))
    ui = os.environ.get("AUTOTUNE_UI_URL", "").rstrip("/")
    link = f"{ui}{saved['url']}" if ui else f"{saved['url']} (set AUTOTUNE_UI_URL for a full link)"
    print(f"saved report {saved['id']} ({saved['lang']}): {link}")
    print(f"html export: {_base()}/api/agent/v1/reports/{saved['id']}/export.html")
    print(f"source zip: {_base()}/api/agent/v1/reports/{saved['id']}/bundle.zip")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tracks").set_defaults(fn=cmd_tracks)
    t = sub.add_parser("track")
    t.add_argument("slug")
    t.add_argument("--json", action="store_true", help="also dump the full document")
    t.set_defaults(fn=cmd_track)
    c = sub.add_parser("compare")
    c.add_argument("--baseline", required=True, help="run id or s<submission id>")
    c.add_argument("--attempts", required=True, help="comma-separated, in ablation order")
    c.add_argument("--out", default="work")
    c.add_argument("--force", action="store_true", help="accept a not-comparable set (say so in the report)")
    c.add_argument("--series-metrics", default="", help="override the per-level series")
    c.set_defaults(fn=cmd_compare)
    for name, fn in (("check", cmd_check), ("save", cmd_save)):
        x = sub.add_parser(name)
        if name == "save":
            x.add_argument("--title", required=True)
            x.add_argument("--translation-of", default="", help="id of the report this translates")
            x.add_argument("--generator", nargs="*", help="k=v provenance, e.g. model=claude-opus-5")
        x.add_argument("--markdown", required=True)
        x.add_argument("--comparison", required=True)
        x.add_argument("--lang", default="en", choices=("en", "zh"))
        x.add_argument("--labels", default="", help="public config names, baseline first "
                       "(default: Baseline, Optimized)")
        x.add_argument("--scenarios", default="", help="JSON file: scenario key -> "
                       "{name, description}, in this report's language")
        x.set_defaults(fn=fn)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
