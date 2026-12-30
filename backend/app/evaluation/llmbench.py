"""LLMBench adapter — routes all expensive benchmarking to the external
platform.

Contract with LLMBench (revision 011 for keyed writes):

  auth     a personal API key ("llmb_…") is a bearer credential in its own
           right — no login round-trip. resolve_user_from_token() treats keys
           and JWTs identically, so a key confers the same permissions.
           Username/password login remains as a fallback.
  submit   PUT /submissions/benchmarks/{slug}/submit  -> 202 {id, status, …}
           with Idempotency-Key after GET /submissions/idempotency. An
           explicit legacy deployment uses POST without a key instead.
           body: endpoint_url, model, api_key (of the *target* endpoint, ""
           for keyless), optional description_summary/_detail, optional
           hardware (cards_per_machine, machine_count, card_type), optional
           extra_params {concurrency_override | module_concurrency_overrides},
           optional contributor (a display name the submission is listed
           under), optional source_url (the run's page here, stored verbatim
           so a row there can link back to what produced it)
  poll     GET /submissions/{id} -> {status, score_total, runs[{module_name,
           metrics_json, …}], error}
           status: queued | running | done | failed | canceled
  cancel   POST /submissions/{id}/cancel

Two rejections are *not* run failures — the platform is momentarily unwilling,
not the config bad: 429 (per-user active-submission quota, default 8) and 503
(operator cordon). Both raise EvaluatorBusy so the supervisor retries later.

The submission id is the external_ref stored on our run row — after a worker
restart we resume polling by id instead of re-benchmarking.
"""

import logging
import time
from collections.abc import Callable, Iterable
from typing import Any

import httpx

from app.core.config import get_settings
from app.evaluation.base import (
    EvalOutcome,
    EvalStatus,
    Evaluator,
    EvaluatorBusy,
    EvaluatorRejected,
    SubmissionUnconfirmed,
)
from app.evaluation.scenarios import is_replay

logger = logging.getLogger(__name__)

_TERMINAL_FAIL = {"failed", "canceled"}
API_KEY_PREFIX = "llmb_"
_LOST_ACK = (
    "LLMBench submission status is unknown. Check the submission list before retrying "
    "this job. Automatic replay was stopped to avoid a duplicate measurement."
)

# Gateway hiccups worth waiting out inline: a proxy in front of LLMBench
# answering 502/504 while the service catches its breath. Retried in `_send`.
_RETRYABLE_STATUS = {502, 504}
# Reads and keyed writes may safely wait for the next supervisor tick.
# An unkeyed write needs an explicit refusal before it is safe to defer.
_UNAVAILABLE_STATUS = {429, 502, 503, 504}


def _explicit_refusal(response: httpx.Response) -> bool:
    if response.status_code not in (429, 503):
        return False
    try:
        data = response.json()
    except ValueError:
        return False
    detail = data.get("detail") if isinstance(data, dict) else None
    return isinstance(detail, str) and bool(detail.strip())


class LLMBenchClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        email: str | None = None,
        password: str | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
        max_attempts: int | None = None,
        timeout: float = 60,
    ):
        settings = get_settings()
        self.base_url = (base_url or settings.llmbench_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.llmbench_api_key
        self.email = email if email is not None else settings.llmbench_email
        self.password = password if password is not None else settings.llmbench_password
        self._token: str | None = self.api_key or None
        self._keyed_submissions = False
        # One catalog read serves every question asked of it within a
        # short window (see list_benchmarks).
        self._benchmarks: tuple[float, list[dict]] | None = None
        # Injection points for tests: a MockTransport that fails N times, and a
        # sleep that does not actually wait.
        self._transport = transport
        self._timeout = timeout
        self._sleep = sleep or time.sleep
        self._max_attempts = max(1, max_attempts or settings.llmbench_max_attempts)
        self._backoff = settings.llmbench_retry_backoff_seconds
        self._backoff_cap = settings.llmbench_retry_backoff_cap_seconds

    # -- auth ---------------------------------------------------------------

    def login(self) -> None:
        """Only needed without an API key."""
        if self.api_key:
            self._token = self.api_key
            return
        response = self._send(
            "POST", "/auth/login", auth=False,
            json={"email": self.email, "password": self.password},
        )
        response.raise_for_status()
        self._token = response.json()["access_token"]

    def _open(self, *, auth: bool) -> httpx.Client:
        headers: dict[str, str] = {}
        if auth:
            if self._token is None:
                self.login()
            headers["Authorization"] = f"Bearer {self._token}"
        return httpx.Client(
            base_url=self.base_url, headers=headers, timeout=self._timeout,
            transport=self._transport,
        )

    def _retry_after_reauth(self, response: httpx.Response) -> bool:
        """A JWT can expire mid-campaign; an API key never does."""
        if response.status_code != 401 or self.api_key:
            return False
        self.login()
        return True

    def _send(
        self, method: str, path: str, *, auth: bool = True,
        replay_safe: bool = True, **kwargs,
    ) -> httpx.Response:
        """One LLMBench call, retried through transient faults.

        A flaky intranet produces connect/read timeouts, resets and DNS
        failures, and a gateway in front of LLMBench answers 502/504 while it
        recovers. None of those is a verdict on the run, so ride them out with a
        bounded, generous backoff rather than let one bubble up and fail an
        otherwise-good config. Deliberate backpressure (429/503) and every other
        status are returned whole for the caller to interpret; a re-auth on an
        expired JWT is done once, out of band of the transient-retry budget.
        """
        def send_once() -> httpx.Response:
            # Login and token refresh happen outside the ambiguous-write
            # guard. A lost login response cannot create a measurement.
            with self._open(auth=auth) as client:
                try:
                    result = client.request(method, path, **kwargs)
                except httpx.RequestError as exc:
                    if not replay_safe and not isinstance(
                        exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
                    ):
                        raise SubmissionUnconfirmed(_LOST_ACK) from exc
                    raise
            if not replay_safe and (
                result.status_code >= 500 or result.status_code in (408, 429)
            ) and not _explicit_refusal(result):
                raise SubmissionUnconfirmed(_LOST_ACK)
            return result

        last_error: httpx.TransportError | None = None
        for attempt in range(self._max_attempts):
            try:
                response = send_once()
                if auth and self._retry_after_reauth(response):
                    response = send_once()
            except httpx.TransportError as exc:
                last_error = exc
                if attempt == self._max_attempts - 1:
                    raise
                self._wait(attempt, path, repr(exc))
                continue
            if response.status_code in _RETRYABLE_STATUS and attempt < self._max_attempts - 1:
                self._wait(attempt, path, f"HTTP {response.status_code}")
                continue
            return response
        raise last_error  # pragma: no cover - loop returns or raises above

    def _wait(self, attempt: int, path: str, reason: str) -> None:
        delay = min(self._backoff * (2**attempt), self._backoff_cap)
        logger.warning(
            "LLMBench %s transient failure (%s); retrying in %.0fs (attempt %d/%d)",
            path, reason, delay, attempt + 1, self._max_attempts,
        )
        self._sleep(delay)

    @staticmethod
    def _raise_if_busy(response: httpx.Response) -> None:
        if response.status_code in _UNAVAILABLE_STATUS:
            detail = response.text[:300]
            raise EvaluatorBusy(
                f"LLMBench temporarily unavailable ({response.status_code}): {detail}"
            )

    # -- API ----------------------------------------------------------------

    def _require_keyed_submit(self) -> None:
        # An old server would silently ignore an Idempotency-Key on POST. Use
        # a distinct method once support is known, including on every retry.
        if self._keyed_submissions:
            return
        res = self._send("GET", "/submissions/idempotency")
        if res.status_code in (404, 405, 422):
            # Older routers parse "idempotency" as an integer submission id.
            # This may also be the first request after a restart that lost
            # a valid PUT receipt. Never downgrade a keyed caller to POST.
            raise EvaluatorRejected(
                "LLMBench does not advertise idempotent submissions. Check existing "
                "submissions and upgrade every replica before retrying."
            )
        self._raise_if_busy(res)
        res.raise_for_status()
        try:
            capabilities = res.json()
        except ValueError as exc:
            raise EvaluatorRejected("Invalid LLMBench submission capability response") from exc
        if not isinstance(capabilities, dict) or capabilities.get("supported") is not True:
            raise EvaluatorRejected("LLMBench sent an unknown submission capability response")
        self._keyed_submissions = True

    def submit(
        self,
        benchmark_slug: str,
        endpoint_url: str,
        model_name: str,
        endpoint_api_key: str = "",
        description_summary: str | None = None,
        description_detail: str | None = None,
        hardware: dict[str, Any] | None = None,
        extra_params: dict[str, Any] | None = None,
        contributor: str | None = None,
        source_url: str | None = None,
        extra_body: dict[str, Any] | None = None,
        receipt: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        body: dict[str, Any] = {
            "endpoint_url": endpoint_url,
            "model": model_name,
            "api_key": endpoint_api_key,
        }
        # A display name: the benchmark platform lists every submission under
        # it, so it is worth sending whenever we have one.
        if contributor:
            body["contributor"] = contributor
        # Where this submission came from, so a row on the benchmark platform's
        # own list can link back to the run that produced it. Sent only when we
        # have one, so a platform that cannot address itself sends nothing
        # rather than something unfollowable.
        if source_url:
            body["source_url"] = source_url[:500]
        if description_summary:
            body["description_summary"] = description_summary[:100]
        if description_detail:
            body["description_detail"] = description_detail[:5000]
        if extra_params:
            body["extra_params"] = extra_params
        if hardware:
            body.update({k: v for k, v in hardware.items() if v is not None})
        # Fields a plugin adds to the submission (Plugin.submission_extras);
        # never the endpoint under test itself.
        for key, value in (extra_body or {}).items():
            if key not in ("endpoint_url", "model", "api_key") and value is not None:
                body[key] = value

        try:
            keyed = idempotency_key is not None
            if keyed:
                self._require_keyed_submit()
            response = self._send(
                "PUT" if keyed else "POST",
                f"/submissions/benchmarks/{benchmark_slug}/submit",
                json=body,
                headers={"Idempotency-Key": idempotency_key} if keyed else {},
                replay_safe=keyed,
            )
        except httpx.TransportError as exc:
            # Could not reach LLMBench at all after generous retries — the
            # platform is momentarily unavailable, not the config bad. Defer
            # (the supervisor keeps the run in HEALTH_CHECK) rather than fail it.
            raise EvaluatorBusy(f"LLMBench unreachable after retries: {exc}") from exc
        self._raise_if_busy(response)
        if response.status_code == 409:
            raise EvaluatorRejected(
                "LLMBench refused the queued benchmark version, dataset or submission identity"
            )
        if keyed and response.status_code in (404, 405):
            raise EvaluatorRejected(
                "LLMBench could not accept the keyed request. Check the benchmark and "
                "that all backend instances support idempotent submissions."
            )
        response.raise_for_status()  # 202 on success
        try:
            result = response.json()
            ref = str(result.get("id", "")) if isinstance(result, dict) else ""
            if not (ref.isascii() and ref.isdigit() and not ref.startswith("0") and len(ref) <= 64):
                raise ValueError("invalid submission id")
        except ValueError as exc:
            raise SubmissionUnconfirmed(_LOST_ACK) from exc
        if receipt is not None:
            from app.evaluation.benchmark_pin import verify_response

            params = extra_params or {}
            verify_response(result, params)
            if (not result.get("execution_digest") or not result.get("benchmark_digest")
                    or (result.get("extra_params") or {}) != params):
                raise EvaluatorRejected("LLMBench did not confirm the requested execution snapshot")
            if result.get("measurement_only") is True:
                if not result.get("measurement_digest"):
                    raise EvaluatorRejected("LLMBench did not confirm the measurement manifest")
                receipt["measurement_only"] = True
            if result.get("measurement_digest") is not None:
                receipt["measurement_digest"] = result["measurement_digest"]
            receipt.update({k: result.get(k) for k in (
                "execution_digest", "benchmark_digest", "extra_params",
            )})
        return str(result["id"])

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """One authenticated call, retried through transient faults and
        re-authenticated once if the token expired.

        The response is handed back whole, status and all: callers on other
        LLMBench resources care about *which* refusal they got (a 409 from the
        dataset builder is not an error), and raise_for_status flattens them.
        """
        return self._send(method, path, **kwargs)

    def get_submission(self, submission_id: str) -> dict[str, Any]:
        response = self._send("GET", f"/submissions/{submission_id}")
        response.raise_for_status()
        return response.json()

    def whoami(self) -> dict[str, Any]:
        """The LLMBench account this platform acts as (`id`, `role`, …)."""
        response = self._send("GET", "/auth/me")
        response.raise_for_status()
        return response.json()

    def get_benchmark(self, slug: str) -> dict[str, Any] | None:
        """One benchmark, whatever its status — None when there is no such slug."""
        response = self._send("GET", f"/benchmarks/{slug}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def import_benchmark(self, document: str) -> dict[str, Any]:
        """Create a benchmark from LLMBench's own export YAML. A service account
        becomes its creator, and so the one account allowed to change it."""
        response = self._send(
            "POST", "/benchmarks/admin/benchmarks/import",
            files={"file": ("benchmark.yaml", document.encode(), "application/x-yaml")},
        )
        response.raise_for_status()
        self._benchmarks = None          # the catalog just changed
        return response.json()

    def preview_metrics(self, modules: list[dict], *, measurement_only=False) -> dict[str, Any]:
        body = {"modules": modules}
        if measurement_only:
            body["measurement_only"] = True
        response = self._send("POST", "/benchmarks/admin/benchmarks/metric-preview", json=body)
        response.raise_for_status()
        preview = response.json()
        if preview.get("measurement_only", False) is not measurement_only:
            raise EvaluatorRejected("LLMBench did not confirm the requested measurement mode")
        return preview

    def seal_benchmark(
        self, benchmark_id: int, config_hash: str, *, preview_digest: str | None = None,
    ) -> dict[str, Any]:
        params = {"expected_config_hash": config_hash}
        if preview_digest is not None:
            params["expected_preview_digest"] = preview_digest
        response = self._send(
            "PUT", f"/benchmarks/admin/benchmarks/{benchmark_id}/seal",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    def lock_benchmark(self, benchmark_id: int) -> dict[str, Any]:
        """Toggle a benchmark's lock (LLMBench's route toggles; call it only
        when the benchmark is unlocked)."""
        response = self._send("PUT", f"/benchmarks/admin/benchmarks/{benchmark_id}/lock")
        response.raise_for_status()
        return response.json()

    def set_group_tags(self, benchmark_id: int, tags: list[str]) -> dict[str, Any]:
        """File a benchmark under LLMBench's group tags (presentation only, so
        allowed while it is locked)."""
        response = self._send(
            "PUT", f"/benchmarks/admin/benchmarks/{benchmark_id}", json={"group_tags": tags},
        )
        response.raise_for_status()
        self._benchmarks = None
        return response.json()

    def module_defaults(self, module_name: str) -> dict[str, Any]:
        """A module's descriptor: its default params and metric configs."""
        response = self._send("GET", f"/modules/{module_name}")
        response.raise_for_status()
        return response.json()

    CATALOG_TTL_SECONDS = 30.0

    def list_benchmarks(self) -> list[dict]:
        """The active benchmarks this account can submit to, as LLMBench lists
        them (slug, name, modules with their params). Read once per client per
        CATALOG_TTL_SECONDS: a preflight asks several questions of the same
        catalog, and the campaign picker asks again moments later."""
        now = time.monotonic()
        if self._benchmarks is not None and now - self._benchmarks[0] < self.CATALOG_TTL_SECONDS:
            return self._benchmarks[1]
        response = self._send("GET", "/benchmarks")
        response.raise_for_status()
        payload = response.json()
        benchmarks = payload.get("benchmarks", []) if isinstance(payload, dict) else payload
        benchmarks = [b for b in benchmarks or [] if isinstance(b, dict) and b.get("slug")]
        self._benchmarks = (now, benchmarks)
        return benchmarks

    def modules_by_benchmark(self) -> dict[str, list[str]]:
        """Every benchmark this account can submit to, and what each one runs.

        Used to answer two questions before a night is committed to them: does
        this slug exist, and does the objective name metrics the benchmark's
        modules could possibly report. Both are typos, and both otherwise
        surface as a completed run that scored nothing.

        Module names are the instance keys the harvest will namespace metrics
        under (see `instance_keys`): a benchmark that runs one module twice
        lists `perf_guidellm_sweep` and `perf_guidellm_sweep#2`, so an
        objective on the second run validates the same way it is reported.
        """
        def in_order(modules: list[dict]) -> list[dict]:
            return sorted(modules or [], key=lambda m: m.get("order_index") or 0)

        return {
            b["slug"]: instance_keys(m.get("module_name", "") for m in in_order(b.get("modules")))
            for b in self.list_benchmarks()
        }

    def dataset_profiles_by_benchmark(self) -> dict[str, str]:
        """Which collection profile each benchmark's replay module resolves.

        Empty string where a benchmark has no replay module, or has one that
        does not resolve a profile. A module resolves one only when its
        `dataset_source` is "auto": a fixed-file module can still carry a stale
        `dataset_profile` param from before it was switched, and LLMBench
        ignores it — so must this, or a pinned campaign would pass preflight
        while every run replays the fixed file.
        """
        wired: dict[str, str] = {}
        for benchmark in self.list_benchmarks():
            profile = ""
            for module in benchmark.get("modules") or []:
                params = module.get("params_json") or {}
                if params.get("dataset_source") == "auto" and params.get("dataset_profile"):
                    profile = str(params["dataset_profile"])
                    break
            wired[benchmark["slug"]] = profile
        return wired

    def cancel(self, submission_id: str) -> None:
        try:
            self._send("POST", f"/submissions/{submission_id}/cancel")
        except httpx.HTTPError as exc:
            logger.warning("LLMBench cancel(%s) failed: %s", submission_id, exc)

    def preflight(self, endpoint_url: str, model_name: str, api_key: str = "") -> dict[str, Any]:
        """LLMBench's own pre-submit endpoint probe, run from LLMBench's network
        position. Open to a login session and to a service account's API key;
        a personal API key gets 403."""
        response = self._send(
            "POST", "/submissions/preflight",
            json={"endpoint_url": endpoint_url, "model": model_name, "api_key": api_key},
        )
        response.raise_for_status()
        return response.json()


def _failed_modules(submission: dict[str, Any]) -> str:
    """Name the modules that actually failed, and why, so the verdict is
    actionable rather than a bare "did not pass"."""
    parts: list[str] = []
    for name, module_run in _keyed_runs(submission):
        if module_run.get("passed") is False or module_run.get("status") == "failed":
            detail = _describe_module_failure(module_run)
            parts.append(f"{name}{f' ({detail})' if detail else ''}")
    return "; ".join(parts)


def _describe_module_failure(module_run: dict[str, Any]) -> str:
    """Why one module did not pass, in the most specific terms available.

    An explicit error is the platform's own words and wins. Otherwise the
    breached redlines are the reason `passed` is False — recover them so the
    verdict reads "uptime 0.06 < 0.99" rather than nothing. Failing both, the
    raw score is at least something to go on.
    """
    text = _first_line(module_run.get("error"), 200)
    if text:
        return text
    breaches = _redline_breaches(module_run)
    if breaches:
        shown = breaches[:_MAX_BREACHES_SHOWN]
        more = len(breaches) - len(shown)
        return "; ".join(shown) + (f"; +{more} more" if more else "")
    if module_run.get("score") is not None:
        return f"score {module_run['score']}"
    return ""


# A broadly-unhealthy run breaches many redlines at once — a benchmark can
# define a per-input-length TTFT ceiling for every bucket. Spell out the first
# few and count the rest, so the verdict stays a sentence, not a wall.
_MAX_BREACHES_SHOWN = 6


def _redline_breaches(module_run: dict[str, Any]) -> list[str]:
    """The redlines LLMBench failed this module on, as "metric actual op limit".

    LLMBench reports `passed: False` with no text saying which threshold broke:
    the verdict is implicit in metric_configs_json — entries with role
    "redline" carrying a min_val/max_val bound — checked against the values in
    metrics_json. Only a `redline` gates the run; a `display` bound (an overall
    ttft_p99 ceiling, say) is shown on the platform but does not fail it, so
    reporting it here would name a reason that was not one. A redline whose
    metric came back absent (a judge rate on a run that never reached judging)
    is skipped rather than guessed at.
    """
    metrics = module_run.get("metrics_json") or {}
    breaches: list[str] = []
    for cfg in module_run.get("metric_configs_json") or []:
        if cfg.get("role") != "redline":
            continue
        actual = _as_number(metrics.get(cfg.get("key")))
        if actual is None:
            continue
        low, high = cfg.get("min_val"), cfg.get("max_val")
        if low is not None and actual < low:
            breaches.append(f"{cfg['key']} {_fmt_num(actual)} < {_fmt_num(low)}")
        elif high is not None and actual > high:
            breaches.append(f"{cfg['key']} {_fmt_num(actual)} > {_fmt_num(high)}")
    return breaches


def module_reports(submission: dict[str, Any]) -> list[dict[str, Any]]:
    """Each module's verdict and thresholds, lifted whole from the submission
    payload — the redlines live on the BENCHMARK, not on anything we declare,
    so this is the only honest source for "which limits applied and did they
    hold". One entry per module run:

        {module, status, passed, score, error,
         bounds: [{metric, role, min, max, actual, ok}]}

    `role` is LLMBench's own: "redline" gates the run, "display" is a shown
    threshold that does not. `ok` is None when the metric never came back —
    unmeasured, not certified either way. Tolerates payloads with no
    metric_configs_json (the mock, older benchmarks): the module row still
    lands, with no bounds.

    `module` is the run's instance key — the prefix its metrics are filed
    under (`instance_keys`) — and `module_name` the LLMBench module it ran.
    `params` are that run's locked params (input_tokens, output_tokens, the
    concurrency grid…): the only thing telling two runs of one module apart,
    and the frozen record must say what was measured because the benchmark
    they came from can be edited afterwards.
    """
    reports: list[dict[str, Any]] = []
    if submission.get("measurement_only"):
        from app.measures.measurements import read_measurements

        evidence = read_measurements(submission)
        runs = {run["instance"]: run for run in submission["runs"]}
        for name, measured in evidence.items():
            run = runs[name]
            reports.append(
                {
                    "module": name,
                    "module_name": run["module_name"],
                    "status": run["status"],
                    "params": _frozen_params(run.get("params_json")),
                    "measurement": measured.model_dump(mode="json"),
                    "point_diagnostics": run.get("point_diagnostics") or {},
                    "run_id": run["id"],
                    "bounds": [],
                    "passed": None,
                    "error": "",
                }
            )
        return reports
    for key, module_run in _keyed_runs(submission):
        metrics = module_run.get("metrics_json") or {}
        bounds: list[dict[str, Any]] = []
        for cfg in module_run.get("metric_configs_json") or []:
            role, low, high = cfg.get("role"), cfg.get("min_val"), cfg.get("max_val")
            if role not in ("redline", "display") or (low is None and high is None):
                continue
            actual = _as_number(metrics.get(cfg.get("key")))
            ok = None
            if actual is not None:
                ok = (low is None or actual >= low) and (high is None or actual <= high)
            bounds.append(
                {"metric": cfg.get("key"), "role": role, "min": low, "max": high,
                 "actual": actual, "ok": ok}
            )
        reports.append(
            {
                "module": key,
                "module_name": module_run.get("module_name", "module"),
                "params": _frozen_params(module_run.get("params_json")),
                "status": module_run.get("status", ""),
                "passed": module_run.get("passed"),
                "score": _as_number(module_run.get("score")),
                "error": _first_line(module_run.get("error"), 200),
                "bounds": bounds,
            }
        )
        # The submission-level dataset pin describes only the first Replay.
        # Keep each other instance's own build and digest in its frozen report.
        if key != "replay" and is_replay(reports[-1]):
            for field in ("dataset_id", "dataset_sha256"):
                if isinstance(metrics.get(field), str) and metrics[field]:
                    reports[-1][field] = metrics[field]
    return reports


def _frozen_params(params: Any) -> dict[str, Any]:
    """Preserve scalar parameters and the lists that define the workload.

    LLMBench redacts credentials from params_json. Most nulls mean unset,
    but BFCL distinguishes two explicit nulls from the schema defaults.
    """
    if not isinstance(params, dict):
        return {}
    frozen = {
        str(key): value
        for key, value in params.items()
        if value is not None and isinstance(value, str | int | float | bool)
    }
    for key in ("stream_idle_timeout_seconds", "max_infra_failure_rate"):
        if key in params and params[key] is None:
            frozen[key] = None
    for key in ("concurrency_grid", "concurrencies", "required_metrics",
                "datasets", "selected_benchmarks"):
        value = params.get(key)
        if isinstance(value, list) and all(isinstance(v, str | int) for v in value):
            frozen[key] = list(value)
    return frozen


def _fmt_num(value: float) -> str:
    """A threshold number short enough to sit in a one-line verdict."""
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.4g}"


def _first_line(text: str | None, limit: int) -> str:
    """First line of a message, tolerating None/empty/whitespace-only input.

    `"".splitlines()` is [] — indexing it raised IndexError and turned a
    correctly-detected benchmark failure into an unexplained supervisor crash.
    """
    lines = (text or "").strip().splitlines()
    return lines[0][:limit] if lines else ""


# LLMBench lets one benchmark run the same module more than once with
# different params — sweep-test runs perf_guidellm_sweep at 50k+1.5k AND at
# 40k+300 — and reports every run under the module's name. Namespacing by that
# name alone let the second run silently overwrite the first's every metric.
_INSTANCE_SEP = "#"


def instance_keys(module_names: Iterable[str]) -> list[str]:
    """One key per module run, distinct even when runs share a module.

    The first run of a module keeps the bare name — every existing objective
    (`perf_guidellm_sweep.output_tpm_card_norm`) and the metrics catalog
    address it unchanged — and each further run of the same module takes an
    ordinal suffix: `perf_guidellm_sweep#2`. The ordinal is the module's
    position in the benchmark: LLMBench creates a submission's runs in module
    order, so run ids ascend in that order, and `_keyed_runs` sorts by run id
    rather than trusting the list order of a response. (Runs also carry
    `benchmark_module_id`, which names the module outright; the key stays
    positional so the same name addresses the same module in the benchmark
    catalog, where there is no run.) `#` because a metric key
    is split on `.` to find its module, and the suffix must never read as a
    real module name.
    """
    seen: dict[str, int] = {}
    keys: list[str] = []
    for name in module_names:
        nth = seen.get(name, 0) + 1
        seen[name] = nth
        keys.append(name if nth == 1 else f"{name}{_INSTANCE_SEP}{nth}")
    return keys


def _keyed_runs(submission: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    runs = list(submission.get("runs", []))
    if runs and all(isinstance(run.get("id"), int) for run in runs):
        runs.sort(key=lambda run: run["id"])
    keys = instance_keys(run.get("module_name", "module") for run in runs)
    return list(zip(keys, runs, strict=True))


# How deep to flatten nested metric groups. guidellm reports one group per
# concurrency level ("c1", "c2", "c4"), each a dict of the full metric set at
# that level; two is enough for `<module>.<level>.<metric>`. Bounded so a
# benchmark that returns something deeply nested cannot produce thousands of
# keys, and so the flattening cannot recurse without end.
_MAX_METRIC_DEPTH = 2


def _flatten_into(
    target: dict[str, Any], prefix: str, value: Any, depth: int = 0
) -> None:
    """Namespace one metric, descending into nested groups.

    Written generically rather than against known key names: the benchmark
    platform is external and its modules change. A new test with different
    fields must land as data, not as a code change here.
    """
    if isinstance(value, dict) and depth < _MAX_METRIC_DEPTH:
        for key, nested in value.items():
            _flatten_into(target, f"{prefix}.{key}", nested, depth + 1)
        return
    if isinstance(value, dict | list):
        # A group deeper than we flatten, or a series. Not a metric anyone can
        # write a redline against; `results.raw` keeps the original anyway.
        return
    target[prefix] = value


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _card_norm_scale(raw: dict[str, Any]) -> float | None:
    """The factor this module used to express its rates per card.

    LLMBench publishes several metrics twice — `output_tpm` alongside
    `output_tpm_card_norm` — where the second is the first rescaled as if the
    endpoint ran on a fixed number of cards. Recovering the factor from a pair
    it actually returned, rather than dividing by the constant 8, keeps this
    correct on the day that baseline changes, and yields nothing at all on a
    module that reports no normalized metrics (which is the honest answer).

    Sorted so the factor is derived from the same pair every time: two metrics
    could in principle disagree, and a number that silently depends on dict
    ordering is not one to rank a night's work by.
    """
    for key in sorted(raw):
        base, norm = _as_number(raw.get(key)), _as_number(raw.get(f"{key}_card_norm"))
        if base and norm is not None:
            return norm / base
    return None


def _module_score(module_run: dict[str, Any]) -> dict[str, Any]:
    """A module's own score, and the same score per card.

    The benchmark's score is a weighted sum of absolute token rates, so it
    rewards a config for occupying more GPUs — eight cards beat four at nearly
    anything. Dividing by the cards the config held asks the question worth
    answering, and because the divisor is LLMBench's own normalization factor
    the result is exactly what its weights would give applied to its own
    per-card metrics. Derived here rather than configured on the benchmark
    because there is no per-card counterpart for every term of the sum.
    """
    score = _as_number(module_run.get("score"))
    if score is None:
        return {}
    out: dict[str, Any] = {"score": module_run["score"]}
    scale = _card_norm_scale(module_run.get("metrics_json") or {})
    if scale is not None:
        out["score_card_norm"] = score * scale
    return out


def progress_of(submission: dict[str, Any]) -> dict[str, Any]:
    """What a submission still running has measured so far: every module run
    with its state, and the metrics of the ones that are done, keyed as the
    final result will key them. LLMBench stores a module's metrics the moment
    it finishes and lists every run of a submission from the start, so the
    first workload of a long benchmark can be read while the next one runs."""
    modules: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    for key, run in _keyed_runs(submission):
        state = str(run.get("status") or "")
        modules.append({"key": key, "module": run.get("module_name", ""), "status": state})
        if state != "done":
            continue
        for suffix, value in _module_score(run).items():
            metrics[f"{key}.{suffix}"] = value
        for name, value in (run.get("metrics_json") or {}).items():
            _flatten_into(metrics, f"{key}.{name}", value)
    return {"modules": modules, "metrics": metrics} if modules else {}


def _flatten_metrics(submission: dict[str, Any]) -> dict[str, Any]:
    """Flatten per-module metrics_json into one namespaced dict of scalars.

    Nested groups are flattened too, which is what makes per-concurrency
    numbers addressable: guidellm's `c1` group is the single-stream case, so
    `perf_guidellm_sweep.c1.request_output_tps` is a minimum-single-stream-OTPS
    redline. Left nested, that data was present in the database and impossible
    to write an objective against.
    """
    metrics: dict[str, Any] = {}
    if submission.get("score_total") is not None:
        metrics["score_total"] = submission["score_total"]
    for module, module_run in _keyed_runs(submission):
        for suffix, value in _module_score(module_run).items():
            metrics[f"{module}.{suffix}"] = value
        for key, value in (module_run.get("metrics_json") or {}).items():
            _flatten_into(metrics, f"{module}.{key}", value)
    return metrics


class LLMBenchEvaluator(Evaluator):
    name = "llmbench"

    def __init__(self, client: LLMBenchClient | None = None, benchmark_slug: str | None = None):
        settings = get_settings()
        self.client = client or LLMBenchClient()
        self.benchmark_slug = benchmark_slug or settings.llmbench_benchmark_slug

    def start(self, endpoint_url: str, served_model_name: str, context: dict[str, Any]) -> str:
        """context: campaign/run metadata — config, hardware, overrides.

        Runs LLMBench's own preflight first (near-free, and it checks
        connectivity *from the benchmark platform's network position*, which
        our in-platform health check cannot).
        """
        endpoint_api_key = context.get("endpoint_api_key", "")
        if get_settings().llmbench_preflight:
            self._preflight_or_reject(endpoint_url, served_model_name, endpoint_api_key)
        return self.client.submit(
            benchmark_slug=context.get("benchmark_slug") or self.benchmark_slug,
            endpoint_url=endpoint_url,
            model_name=served_model_name,
            endpoint_api_key=endpoint_api_key,
            description_summary=context.get("description_summary"),
            description_detail=context.get("description_detail"),
            hardware=context.get("hardware"),
            extra_params=context.get("extra_params"),
            contributor=context.get("contributor"),
            source_url=context.get("source_url"),
            extra_body=context.get("extra_body"),
            **({"receipt": context["receipt"]} if "receipt" in context else {}),
            idempotency_key=(
                None if get_settings().llmbench_legacy_submit else context.get("submission_key")
            ),
        )

    def _preflight_or_reject(self, endpoint_url: str, model_name: str, api_key: str) -> None:
        try:
            result = self.client.preflight(endpoint_url, model_name, api_key)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 403:
                # A service account's key may preflight; a person's key may not
                # (nor may any key on an LLMBench older than the service role).
                # Our own health gate covers the same ground — carry on.
                logger.info("LLMBench preflight refused for this credential; submitting anyway")
                return
            logger.warning("LLMBench preflight unavailable (%s); submitting anyway", exc)
            return
        except (httpx.HTTPError, KeyError) as exc:
            # Preflight itself is unavailable — don't block the benchmark on it.
            logger.warning("LLMBench preflight unavailable (%s); submitting anyway", exc)
            return
        if result.get("ok"):
            return
        failed = [
            f"{check.get('name')}: {check.get('detail')}"
            for check in result.get("checks", [])
            if check.get("status") == "fail"
        ]
        raise EvaluatorRejected(
            "LLMBench preflight failed — " + ("; ".join(failed) or str(result)[:300])
        )

    def poll(self, external_ref: str, *, managed=False) -> EvalOutcome:
        try:
            submission = self.client.get_submission(external_ref)
        except httpx.HTTPError as exc:
            # Transient poll failure is not a run failure — stay RUNNING.
            logger.warning("LLMBench poll(%s) failed: %s", external_ref, exc)
            return EvalOutcome(status=EvalStatus.RUNNING, error=str(exc))

        status = submission.get("status", "")
        if status == "done":
            from app.measures.measurements import read_measurements

            try:
                read_measurements(submission)
            except (ValueError, TypeError, OverflowError):
                error = "LLMBench returned invalid structured measurement evidence"
                return EvalOutcome(status=EvalStatus.FAILED, error=error,
                                   raw={"status": "rejected", "error": error})
            if submission.get("measurement_only"):
                if managed:
                    # Never emit PASSED until the receipt and the job's frozen rules are checked.
                    return EvalOutcome(
                        status=EvalStatus.FAILED,
                        raw=submission,
                        error="awaiting AutoTune rule evaluation",
                    )
                error = "Measurement-only evidence requires an AutoTune rule evaluation"
                return EvalOutcome(status=EvalStatus.FAILED, error=error,
                                   raw={"status": "rejected", "error": error})
            # `done` only means the modules RAN. LLMBench reports the verdict
            # separately in `passed`: False when a module breached a redline or
            # threshold, or was skipped because an earlier one did. Treating
            # `done` as success would let a service that fails its own
            # acceptance criteria pass the canary — or worse, let a config that
            # serves garbage at great throughput win the leaderboard.
            if submission.get("passed") is False:
                return EvalOutcome(
                    status=EvalStatus.FAILED,
                    error="benchmark ran but did not pass: "
                    + (_failed_modules(submission) or "see submission detail"),
                    metrics=_flatten_metrics(submission),
                    raw=submission,
                )
            if submission.get("passed") is None:
                # `done` with no verdict means no module produced a result
                # (LLMBench leaves `passed` null then). There is nothing to
                # rank; reporting it as a pass would enter an empty row that
                # fails every redline later, with no hint why.
                return EvalOutcome(
                    status=EvalStatus.FAILED,
                    error="benchmark finished but no module reported a result",
                    metrics=_flatten_metrics(submission),
                    raw=submission,
                )
            return EvalOutcome(
                status=EvalStatus.PASSED,
                metrics=_flatten_metrics(submission),
                raw=submission,
            )
        if status in _TERMINAL_FAIL:
            return EvalOutcome(
                status=EvalStatus.FAILED,
                error=submission.get("error") or f"LLMBench submission {status}",
                metrics={} if submission.get("measurement_only") else _flatten_metrics(submission),
                raw=submission,
            )
        # Still going: the modules already done are worth reading now.
        return EvalOutcome(status=EvalStatus.RUNNING, progress=progress_of(submission))

    def cancel(self, external_ref: str) -> None:
        self.client.cancel(external_ref)
