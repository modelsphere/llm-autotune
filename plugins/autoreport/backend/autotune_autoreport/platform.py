"""The platform as a report writer sees it: the agent API, nothing else.

The plugin reads runs and saves reports the way any outside writer does — the
same comparison, the same block check, the same save — so a report written
here is indistinguishable from one written by hand, and the plugin needs none
of the platform's internals. The calls go to the app in-process (no network,
no port) as the person who started the job.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

import httpx

AGENT = "/api/agent/v1"


class PlatformError(RuntimeError):
    def __init__(self, status: int, path: str, detail: Any):
        self.status, self.path, self.detail = status, path, detail
        super().__init__(f"{path} answered {status}: {detail}")

    @property
    def text(self) -> str:
        """The refusal in words: the agent API answers {error, reasons, …}."""
        d = self.detail
        if not isinstance(d, dict):
            return str(d)
        code = str(d.get("error") or "")
        if code == "no_such_run":
            return f"run {d.get('run_id')} does not exist"
        if code == "no_such_track":
            return f"there is no track {d.get('slug')!r}"
        if code == "not_comparable":
            why = "; ".join(
                str(r.get("detail") or r.get("code")) for r in d.get("reasons") or [])
            return f"the runs did not measure the same things ({why})"
        if code == "bad_blocks":
            return "; ".join(f"line {r.get('line')}: {r.get('problem')}"
                             for r in d.get("reasons") or [])
        words = d.get("detail") or code.replace("_", " ")
        return str(words)


class Platform:
    """`app` is the platform's ASGI app; `auth` the headers of the person the
    job runs as (their bearer token or API key)."""

    def __init__(self, app: Any, auth: dict[str, str]):
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://platform",
            headers=auth, timeout=120,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, path: str, **kw: Any) -> Any:
        resp = await self._client.request(method, path, **kw)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text
            raise PlatformError(resp.status_code, path, detail)
        return resp.json()

    async def track(self, slug: str) -> dict[str, Any]:
        return await self._call("GET", f"{AGENT}/tracks/{slug}")

    async def comparison(
        self, baseline: int, attempts: list[int], *, force: bool = False,
    ) -> dict[str, Any]:
        params = {"baseline": baseline, "attempts": ",".join(map(str, attempts))}
        if force:
            params["force"] = "true"
        path = f"{AGENT}/comparison?{urlencode(params)}"
        doc = await self._call("GET", path)
        if not doc.get("snapshot_digest"):
            raise PlatformError(409, path, "The platform build lacks report comparison snapshots")
        runs = (doc["baseline"], *doc["attempts"])
        has_bfcl = any(s["kind"] == "bfcl" for r in runs for s in r["results"]["scenarios"])
        if has_bfcl:
            extension = (doc.get("extensions") or {}).get("autoreport") or {}
            benchmarks = extension.get("bfcl_benchmarks") or {}
            if not isinstance(benchmarks, dict) or not all(
                isinstance(benchmarks.get(str(r["run_id"])), dict) for r in runs
            ):
                raise PlatformError(409, path, "Missing per-run BFCL benchmark snapshots")
        reasons = doc.get("reasons", [])
        different_modules = any(r["code"] == "bfcl_module_differs" for r in reasons)
        if not doc["comparable"] and (not force or not has_bfcl or different_modules):
            raise PlatformError(422, path, {"error": "not_comparable", "reasons": reasons})
        return doc

    async def check(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._call("POST", f"{AGENT}/reports?dry_run=true", json=body)

    async def save(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._call("POST", f"{AGENT}/reports", json=body)
