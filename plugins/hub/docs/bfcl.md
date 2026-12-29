# BFCL V4 tracks

Requires an upstream platform with BFCL V4 scenario/report support, and an LLMBench
service that installs `bfcl_v4` and its runner/evaluator dependencies. The inference
endpoint must support native streaming tool calls and use the model's matching
tool-call parser. BFCL runs in LLMBench; the Hub image needs no BFCL Python runtime.

Available templates:

| Template | Ranking | Rules |
| --- | --- | --- |
| `bfcl-v4-tool-use-v1` | `bfcl_v4.total_tpm_card_norm` | BFCL accuracy and telemetry |
| `bfcl-v4-multi-turn-long-context-v1` | `bfcl_v4.total_tpm_card_norm` | BFCL accuracy, track Gate and uptime ≥ 99% |
| `sweep-bfcl-v1` | `perf_guidellm_sweep.total_tpm_card_norm` | Existing sweep gate plus BFCL accuracy |
| `sweep-replay-bfcl-v1` | `perf_guidellm_sweep.total_tpm_card_norm` | Existing performance workloads plus BFCL accuracy |

On a multi-turn long-context track, configure the TTFT ceiling and statistic
(`mean`, `p50`, `p90`, or `p99`) and the minimum per-request output tok/s under
**Gate**. LLMBench measures them on BFCL generation traffic. Per-request output
tok/s is the mean of each successful HTTP request's completion tokens divided by
its end-to-end latency, including time to first token. Calibrate the floor on BFCL
traffic before reusing thresholds from a sweep. Uptime is successful HTTP attempts
divided by all attempts in the generation phase, including retries. The multi-turn
long-context template enables `allow_request_failures`. The official evaluator
counts a case interrupted by a recorded request failure as incorrect, and all
selected cases remain in the accuracy denominator. TTFT and tok/s use successful
requests. The point still needs uptime ≥ 99% and must clear the other redlines.
Missing required telemetry or incomplete case records fail the point.

The standalone tool-use template uses accuracy and telemetry rules. Combined
templates apply the track's Gate to their sweeps and retain their BFCL accuracy
floor. Standalone BFCL ranks by measured total TPM × 8 ÷ the total GPUs serving
the endpoint. LLMBench also records the unscaled `total_tpm`. Existing tracks
can select `bfcl_v4.total_tpm_card_norm` as their ranking metric. Hub can compute
it for historical measurements that recorded raw TPM and a positive GPU count.

For an existing multi-turn long-context track, create a replacement benchmark
from the updated template, set the track Gate, and rerun the entries. Previous
measurements remain visible and leave the ranking.

The multi-turn long-context template defaults to `case_selection: head` and
selects the first 20 cases in dataset order. Set `case_selection: tail` in the
track's benchmark parameters to select the last 20 with a compatible LLMBench
version.

Templates use 20 cases per category at case concurrency 2, an accuracy placeholder
of 0.6, complete TTFT and input/output usage coverage, and require total TPM. Calibrate
the accuracy floor by confirming a sound baseline (default: five percentage points
below its accuracy). Scores and floors are fractions in [0, 1]. Only `accuracy` and
`accuracy_*` can be calibrated this way; throughput and coverage use their own rules.
Accuracy-only redline failures can be rejudged after calibration; execution failures
and missing required telemetry cannot. Missing telemetry is displayed as unavailable,
and a missing BFCL ranking metric never falls back to the benchmark's accuracy score.

Keep task set, sample counts, timeout, retries and telemetry policy fixed for
comparisons. Parameter edits are incomparable by default: retain this
setting for BFCL protocol changes, so old rows remain visible but stop ranking.
Confirming a baseline with only BFCL accuracy floor changes records which
benchmark hashes can be compared across that calibration. Both runs must
belong to the same track and benchmark and still pass the protocol checks.
Earlier versions kept a general ranking lineage without recording this
distinction. For those calibrations, generate a new baseline under the current
benchmark if the older comparison is refused.
Across LLMBench upgrades also check the BFCL revision and artifact `protocol_hash`;
a benchmark config hash alone does not identify a runner revision.

Both standalone and combined tracks support automatic bilingual reports. Standalone
reports lead with BFCL results and the evaluation protocol. Combined reports include
a separate BFCL section alongside the performance results. The report shows measured
total TPM, the configured ranking value, and the recorded BFCL requirements. For
long-context workloads, those include the configured TTFT statistic, per-request
output speed and request uptime. In the report dialog, select explicit runs and
enable the diagnostic option to show incomparable measurements side by side.
Reports show configured Hub board columns with their recorded values and thresholds.
After a gate rewrite, old measurements retain their frozen thresholds. A diagnostic
report labels the current Hub gate separately and shows neither comparative gains
nor a recommended configuration.

The Gate uses the existing BFCL result fields and requires no additional Hub
database migration.

## Submission-time concurrency scans

On a standalone BFCL track, enable **Scan BFCL concurrency** in the entry dialog.
An entry can also send:

```json
{"name":"A","engine_args":{"tp":4},"bfcl_sweep":{"mode":"linear","min":1,"max":8,"points":5}}
```

The server freezes `[1, 3, 5, 6, 8]` using endpoint-inclusive linear sampling and
round-half-up integer rounding (sampling version 1). A range of 4–18 resolves to
`[4, 8, 11, 15, 18]`. There must be enough distinct integers; concurrency is 1–128,
with 2–16 points. Each model can use a different range without modifying its track.

On a first submission, omitting `bfcl_sweep` uses the published benchmark's
concurrency settings. When resubmitting, omitting it inherits the previous
entry's override. Pass `"bfcl_sweep": null` to remove that override. An empty
`bfcl_sweep: {}` in the receipt means there is no entry-level override. A
benchmark with a preset `concurrency_grid` will still scan those points. Only
a benchmark without a grid will run at its fixed `concurrency`. Check the
effective parameters and actual measurement points before comparing runs.

One deployment, one platform run and one LLMBench module execution measure every
point in ascending order. The shared endpoint cache is not reset between points;
there is no synthetic warmup. Each point has separate official BFCL generation,
scoring, telemetry and artifacts. The benchmark's `max_seconds` applies per point;
allow enough entry time for all points plus deployment. The module's total bound
is `max_total_seconds`, or number of points × `max_seconds` when omitted.

Every point is retained under `c<N>`; reports render the full TPM/accuracy curves
and point tables. For multi-turn long-context, each eligible point must clear
the TTFT, per-request tok/s, uptime and accuracy redlines on its own. Ranking uses
the eligible point with the highest total TPM. Confirmed accuracy floors can change
that selection while the performance redlines still apply. Partial scans can rank
when at least one valid point clears all requirements. Point
failures, point timeouts and total budget expiry do not disqualify those points.
User cancellation always prevents ranking, even if earlier points qualified.
Reports mark partial/canceled scans and retain valid/planned counts and point
failure reasons. Scans with no qualifying point retain only a diagnostic
representative and cannot rank.

Submit BFCL scans through the Hub track and generate the automatic report from
that track. For scans eligible under the track's current benchmark rules, the
leaderboard and automatic report apply the effective accuracy floor and
benchmark redlines before choosing the eligible point with the highest
measured total TPM.

For a standalone AutoTune job, attach a matching Target to have Core
evaluate its rules and select a qualifying point. A measurement-only job
without a Target can finish without a qualification decision. See the
[BFCL job and track examples](../../../docs/guide/bfcl.md).

The queued entry carries the expected benchmark hash. A changed benchmark or an
old LLMBench worker silently ignoring the grid fails the entry, rather than
measuring a different protocol. Standalone BFCL reports can compare two scans with
different grids, or two fixed runs at different concurrency, when the remaining
protocol settings match. **Comparing a fixed-concurrency run with a
`concurrency_grid` scan is currently unsupported**, even if the scan includes
that fixed concurrency. If the track's automatically selected candidate uses a
different mode from the baseline, the standard report job stops at the
comparability check. Select a candidate that ran in the same mode to generate
the report.

If recorded legacy protocol fingerprints differ, the report flags the mismatch
because those fingerprints can cover more than concurrency. Scan reports show
the qualified operating point for each run and its total TPM normalized to eight
GPUs. Combined reports require matching BFCL concurrency settings.

Deploy compatible versions of all three projects: LLMBench first, then upstream
and Hub. Apply Hub migration `hub_004` (the frozen `bfcl_sweep` JSON fields on
submissions and measurements) if the deployment has yet to enable BFCL scans.
