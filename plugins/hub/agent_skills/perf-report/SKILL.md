---
name: perf-report
description: Write a performance report (baseline vs optimized launch configs) from finished LLM AutoTune runs, using the platform's agent API. Use when asked to write, generate or update a perf report for a model/track, or to compare Baseline Hub submissions.
---

# perf-report

You write a performance-lab style report: one **baseline** launch config against
one or more **optimized attempts**, for one model on one GPU type, in English and
in Chinese. The platform has already run and benchmarked everything, done the
arithmetic, and draws every chart, table and serving command itself. Your job is
the prose and the order of things.

Choose the report structure after reading the scenario kinds. Use the BFCL
structure in `TEMPLATE.md` for a standalone BFCL comparison. For a mixed
benchmark, include BFCL as its own results section and use the configured
ranking metric in the conclusion.

## Setup

Environment variables, set by whoever runs you:

```
AUTOTUNE_URL       the platform API, e.g. http://autotune.example:28100
AUTOTUNE_API_KEY   an API key minted on the platform (sent as X-API-Key)
AUTOTUNE_UI_URL    optional: the web UI, e.g. http://autotune.example:28080, for full links
```

Everything goes through `scripts/autotune_report.py` (Python 3.10+, standard
library only). Run it with `python3`.

## The whole job, in order

1. **Find the runs.** The person names a track and says which submissions are
   the baseline and which are the attempts (for example "A is the baseline, C
   and D are the attempts"). Anything they did not name does not exist for
   this report.

   ```
   python3 scripts/autotune_report.py tracks
   python3 scripts/autotune_report.py track <slug>
   ```

   The track listing gives each submission's `run_id`, `submission_id`, name,
   notes and headline. Use `s<submission_id>` or the run id as selectors.

2. **Fetch the comparison.** Attempts go in the order the report should tell
   them (the ablation order).

   ```
   python3 scripts/autotune_report.py compare --baseline s1 --attempts s3,s4 --out work/
   ```

   It starts `work/` empty — anything an earlier report left there is moved
   to `work/.previous/`, which you never open — then writes
   `work/comparison.json` (the facts, for your prose) and `work/blocks.md` (every chart/table/command block these runs can draw, ready
   to paste). If the platform says the runs are not comparable it prints the
   reasons and stops. Do not pass `--force` unless the person tells you to, and
   then say so in the report. If it prints a `DATA GAP` line, a sweep has a
   verdict but no levels: keep that scenario's section and chart, say in one
   sentence of its paragraph that no levels were measured, and tell the
   person — do not read numbers into it.

3. **Name the scenarios.** Write `work/scenarios.en.json` and
   `work/scenarios.zh.json`: per scenario key, the `name` the report calls it
   and a one-sentence `description` of what that workload stands for
   (`TEMPLATE.md` → "Naming the scenarios"). They go with the save, so every
   chart, table and heading uses the same name.

4. **Write `work/report.en.md` and `work/report.zh.md`** following `TEMPLATE.md`
   (next to this file) exactly — its structure, its style rules and its
   glossary. Charts, tables and commands are blocks pasted from
   `work/blocks.md`; the numbers in your prose come from
   `work/comparison.json`.

5. **Check both.** Every block must resolve, and there must be no caption you
   wrote yourself (the platform draws them); fix what it names and check again.

   ```
   python3 scripts/autotune_report.py check --markdown work/report.en.md \
       --comparison work/comparison.json --lang en --scenarios work/scenarios.en.json
   python3 scripts/autotune_report.py check --markdown work/report.zh.md \
       --comparison work/comparison.json --lang zh --scenarios work/scenarios.zh.json
   ```

6. **Save both** — English first, then Chinese as its translation, using the id
   the first save printed. Pass `--labels` on both if the person named the
   configs (baseline first).

   ```
   python3 scripts/autotune_report.py save --title "<English title>" \
       --markdown work/report.en.md --comparison work/comparison.json --lang en \
       --scenarios work/scenarios.en.json
   python3 scripts/autotune_report.py save --title "<Chinese title>" \
       --markdown work/report.zh.md --comparison work/comparison.json --lang zh \
       --scenarios work/scenarios.zh.json --translation-of <id printed above>
   ```

   Each prints the report link and its self-contained HTML export. Give both
   reports' links to the person.

## Where each fact lives in `comparison.json`

For prose only — never tabulate these; the blocks do that.

| You need | Read |
|---|---|
| model, precision, GPU type | `group` (the track the runs belong to) |
| cards per server | `baseline.launch.cards` |
| what changed vs baseline | `attempts[].diff_vs_baseline` (spell a knob as `launch.rendered.engine_flags` does) |
| the person's intent for an attempt | `attempts[].launch.origin.extensions.notes` |
| recorded selection | `*.results.scenarios[].metrics.reported_concurrency` for that module, when present |
| per scenario, at the chart concurrency | `*.results.scenarios[].best_level` (`concurrency`, `total_tps_per_machine`, `request_output_tps`, `ttft_ms`, …), change in `attempts[].deltas.scenarios[].best_level` — each change is `{baseline, attempt, pct, better, improved}` |
| normalized throughput | `best_level.total_tps_per_machine`, its change in `deltas…best_level.total_tps_per_machine.pct` — the numbers `compare` prints. Never a `*_per_gpu` field |
| individual sweep measurements, when available | `*.results.scenarios[].levels[]` — `concurrency`, `metrics.meets_slo` and the metric that failed (`ttft_<pct>_ms`, `request_output_tps`); quote latency and per-request speed from here, never a `levels[]` throughput (it is unnormalized) |
| GPUs per instance | `*.launch.cards` — for the 1.2 sentence only, never to scale a number |
| the Agentic dataset (`scenarios[].kind == "replay"`) | `*.results.scenarios[].metrics`, changes in `attempts[].deltas.scenarios[].metrics` |
| BFCL (`scenarios[].kind == "bfcl"`) | Scenario `metrics`, `summary` and `best_level` for accuracy, measured TPM, passed cases/hour and selected case concurrency. Read actual limits from `results.verdicts` and board ranking from `launch.origin.extensions.bfcl_report_ranking` when supplied. |
| quality scores | `*.results.headline.quality`, changes in `attempts[].deltas.quality` |
| the SLO | `benchmark.platform.slo` |
| qualified winner | Use `best.overall` when `comparable` and `best.overall.passed_only` are both true. If the baseline wins or there is no qualified winner, omit any recommendation to deploy an attempt. |
| a failed attempt | `attempts[].results.status == "failed"`, `results.failure` |

## Rules

- BFCL uses its own `chart` / `table` blocks with `type: bfcl`. Quote measured total TPM and passed cases/hour from its metrics, and label the configured board ranking value separately. Use `levels` for scan curves and the reported `best_level.case_concurrency`. For an incomparable report, show only the measurements and the reason for the mismatch. See TEMPLATE.md for the BFCL section.

- Only the baseline and the named attempts appear in the report.
- Every percentage in prose comes from a `pct` field and every value from the
  document; you never do arithmetic on them (the percentage points of a quality
  change are the one exception). If a number is not there, it is not in the
  report.
- Read only files you wrote in this session and the ones `compare` wrote.
- `improved` tells you whether a change is better; do not reason about whether
  lower TTFT is good, read it.
- A failed attempt is a section, not an omission.
- `TEMPLATE.md`'s rules win over anything you think a reader might like to see.
