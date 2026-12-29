"""Lightweight, transparent LLM metering proxy for workspaces & Arena runs.

Mounted at `/api/v1/llm-proxy/{path:path}`.

Ordinary running workspaces retain the following behavior. Managed tasks and
pre-allocation planning restrict the model, fields, tool types, size and
concurrency. Managed tasks also limit the request rate.

- Zero behavior change to the agent harness: HTTP method, path, query string,
  non-hop-by-hop headers, request body, response status, and streaming SSE
  chunks pass through byte-for-byte.
- Protocol-agnostic: supports OpenAI Chat Completions, OpenAI Responses API,
  and Anthropic Messages API (accepts either `Authorization: Bearer <token>`
  or `x-api-key: <token>`).
- Passive 3-part usage metering (uncached input, cached input, output) +
  3-part pricing from `LlmEndpoint` (`input_price_per_1m`,
  `cached_input_price_per_1m`, `output_price_per_1m`).
- Authoritative budget gate before forwarding the next request: once a
  workspace exhausts `grant.llm.tokens` or `grant.llm.cost_usd`, returns 429
  and triggers `core.request_stop(..., reason="budget")`.
"""

from __future__ import annotations

import json
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.types import Receive, Scope, Send

from app.core import apikeys
from app.core import platform_settings as ps
from app.core.auth import _principal_from_key, managed_evaluation
from app.db.base import get_async_session
from app.db.models import Workspace, WorkspaceStatus
from app.workspaces import brief, metering
from app.workspaces import core as ws_core

logger = logging.getLogger(__name__)

_PROXY_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH")


class _ProxyRoute(APIRoute):
    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Starlette delegates 405 to the first matching path. Keep the full Allow
        # header even though each verb now has a separate OpenAPI operation.
        if scope["method"] not in _PROXY_METHODS:
            raise HTTPException(405, headers={"Allow": ", ".join(_PROXY_METHODS)})
        await super().handle(scope, receive, send)


router = APIRouter(prefix="/llm-proxy", tags=["LLM Proxy"], route_class=_ProxyRoute)

PROXY_TIMEOUT = httpx.Timeout(300.0, connect=15.0)

_HOP_BY_HOP_REQ = frozenset({
    "host",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "authorization",
    "x-api-key",
})

_HOP_BY_HOP_RESP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
})


def _transport() -> httpx.AsyncBaseTransport | None:
    """Tests swap in an httpx.MockTransport here."""
    return None


@dataclass
class TokenUsage:
    uncached_input: int = 0
    cached_input: int = 0
    output: int = 0

    @property
    def total(self) -> int:
        return self.uncached_input + self.cached_input + self.output


def _extract_usage_dict(obj: dict[str, Any]) -> TokenUsage | None:
    """Parse token usage from an OpenAI or Anthropic response/event object."""
    if not isinstance(obj, dict):
        return None
    # OpenAI Responses API wraps final object under `response`
    if isinstance(obj.get("response"), dict) and isinstance(obj["response"].get("usage"), dict):
        return _parse_usage(obj["response"]["usage"], provider="openai")
    # Anthropic `message_start` wraps initial usage under `message.usage`
    if obj.get("type") == "message_start" and isinstance(obj.get("message"), dict):
        u = obj["message"].get("usage")
        if isinstance(u, dict):
            return _parse_usage(u, provider="anthropic")
    if isinstance(obj.get("usage"), dict):
        is_anthropic = (
            obj.get("type") in ("message", "message_delta", "message_start")
            or "cache_read_input_tokens" in obj["usage"]
            or "cache_creation_input_tokens" in obj["usage"]
        )
        return _parse_usage(obj["usage"], provider="anthropic" if is_anthropic else "openai")
    return None


def _json_usage(raw: bytes | bytearray) -> TokenUsage:
    try:
        return _extract_usage_dict(json.loads(raw)) or TokenUsage()
    except (ValueError, TypeError, OverflowError, RecursionError):
        return TokenUsage()


def _parse_usage(u: dict[str, Any], *, provider: str) -> TokenUsage | None:
    if not isinstance(u, dict):
        return None
    if provider == "anthropic":
        base_in = int(u.get("input_tokens") or 0)
        cache_create = int(u.get("cache_creation_input_tokens") or 0)
        cache_read = int(u.get("cache_read_input_tokens") or 0)
        out = int(u.get("output_tokens") or 0)
        return TokenUsage(
            uncached_input=max(0, base_in + cache_create),
            cached_input=max(0, cache_read),
            output=max(0, out),
        )
    # OpenAI Chat Completions (`prompt_tokens`/`completion_tokens`) or
    # Responses API (`input_tokens`/`output_tokens`)
    if "prompt_tokens" in u or "completion_tokens" in u:
        total_in = int(u.get("prompt_tokens") or 0)
        details = u.get("prompt_tokens_details") or {}
        cached_in = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        out = int(u.get("completion_tokens") or 0)
        return TokenUsage(
            uncached_input=max(0, total_in - cached_in),
            cached_input=max(0, cached_in),
            output=max(0, out),
        )
    if "input_tokens" in u or "output_tokens" in u:
        total_in = int(u.get("input_tokens") or 0)
        details = u.get("input_tokens_details") or {}
        cached_in = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        out = int(u.get("output_tokens") or 0)
        return TokenUsage(
            uncached_input=max(0, total_in - cached_in),
            cached_input=max(0, cached_in),
            output=max(0, out),
        )
    return None


class SseUsageTracker:
    """Incrementally scans SSE chunks without buffering or modifying the stream."""

    def __init__(self) -> None:
        self._buf = ""
        self.uncached_input = 0
        self.cached_input = 0
        self.output = 0

    def feed(self, chunk: bytes) -> None:
        self._buf += chunk.decode("utf-8", errors="replace")
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._handle_line(line)

    def finish(self) -> TokenUsage:
        if self._buf:
            self._handle_line(self._buf)
            self._buf = ""
        return TokenUsage(
            uncached_input=self.uncached_input,
            cached_input=self.cached_input,
            output=self.output,
        )

    def _handle_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped.startswith("data:"):
            return
        payload = stripped[5:].strip()
        if not payload or payload == "[DONE]":
            return
        try:
            usage = _extract_usage_dict(json.loads(payload))
        except (ValueError, TypeError, OverflowError):
            # Malformed counters are not valid usage. Never log the upstream frame.
            return
        if usage is None:
            return
        # Streaming events may emit input usage in an earlier frame (`message_start`)
        # and cumulative output usage in a later frame (`message_delta`), or full usage
        # in the final OpenAI chunk. Taking the max of each counter handles both cleanly.
        if usage.uncached_input > self.uncached_input:
            self.uncached_input = usage.uncached_input
        if usage.cached_input > self.cached_input:
            self.cached_input = usage.cached_input
        if usage.output > self.output:
            self.output = usage.output


def _extract_token(request: Request) -> tuple[str | None, bool]:
    """Return `(workspace_token, is_anthropic_header)`."""
    x_key = request.headers.get("x-api-key")
    if x_key and apikeys.split(x_key):
        return x_key.strip(), True
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if apikeys.split(tok):
            return tok, bool(request.headers.get("anthropic-version"))
    return None, False


def _resolve_endpoint(session: Session, ws: Workspace) -> ps.LlmTarget | None:
    row = metering.endpoint_for(session, ws)
    if row is None:
        return None
    target = ps.target_of(row)
    pinned = metering.snapshot(ws)
    if pinned and pinned["rates_usd"] is not None:
        return replace(target, currency="USD", **pinned["rates_usd"])
    return target


def _record_usage_sync(
    session: Session, workspace_id: int, target: ps.LlmTarget, usage: TokenUsage
) -> None:
    ws = session.get(Workspace, workspace_id, populate_existing=True, with_for_update=True)
    if ws is None or metering.usage_lost(ws):
        # A late reply cannot revise a tournament that already settled an
        # abandoned lease as unknown.
        return
    metering.finish_usage(ws, missing=usage.total <= 0)
    if usage.total <= 0:
        # Only restricted requests settle missing usage. A plan may already
        # have been submitted or confirmed while the response was streaming.
        if ws.status in (WorkspaceStatus.READY.value, WorkspaceStatus.WAITING.value,
                         WorkspaceStatus.RUNNING.value):
            ws_core.request_stop(session, ws, by="platform", reason="missing_llm_usage")
        return
    pinned = metering.snapshot(ws)
    cost = None if pinned and pinned["rates_usd"] is None else target.compute_cost(
        usage.uncached_input, usage.cached_input, usage.output
    )
    if managed_evaluation(ws):
        logger.info("workspace=%d endpoint=%d tokens=%d cost=%s",
                    workspace_id, target.endpoint_id, usage.total, cost)
    ws_core.report_usage(
        session,
        ws,
        usage.uncached_input,
        usage.output,
        cached_input_tokens=usage.cached_input,
        cost_usd=cost,
    )


async def _inference_slot(db: AsyncSession = Depends(get_async_session)):
    """One managed or planning request per workspace, including streaming."""
    held = None

    async def acquire(wid, *, planning=False):
        nonlocal held
        now = datetime.now(UTC)
        until = now + timedelta(minutes=6)
        eligible = (Workspace.status == WorkspaceStatus.READY.value,) if planning else (
            Workspace.status == WorkspaceStatus.RUNNING.value, Workspace.deadline > now,
        )
        result = await db.execute(update(Workspace).where(
            Workspace.id == wid, *eligible,
            or_(Workspace.llm_proxy_until.is_(None), Workspace.llm_proxy_until <= now),
        ).values(llm_proxy_until=until).execution_options(synchronize_session=False))
        if not result.rowcount:
            raise HTTPException(429, "workspace inference busy")
        # The caller commits the lease and metering marker together, before
        # forwarding. A concurrent stop must see both or neither.
        held = (wid, until, now if planning else now + timedelta(seconds=1))

    try:
        yield acquire
    finally:
        if held:
            wid, until, retry = held
            with anyio.CancelScope(shield=True):
                await db.rollback()
                await db.execute(update(Workspace).where(
                    Workspace.id == wid, Workspace.llm_proxy_until == until,
                ).values(llm_proxy_until=retry).execution_options(synchronize_session=False))
                await db.commit()


async def _proxy_resources():
    """Settle the stream and close HTTP resources before releasing the slot and DB.

    A disconnect cancels Starlette's streaming task, possibly while the generator
    is suspended at yield. Its finally block may run after the DB session closes.
    Request-scoped cleanup instead runs once, after the streaming task has exited.
    """
    resources = AsyncExitStack()
    try:
        yield resources
    finally:
        with anyio.CancelScope(shield=True):
            await resources.aclose()


def _safe_content(value: Any) -> bool:
    if isinstance(value, list):
        return all(_safe_content(v) for v in value)
    if not isinstance(value, dict):
        return True
    # Tool inputs and function descriptions are inert. Reject provider-side tools,
    # references to stored conversations/files, and remote content sources.
    if value.keys() & {"url", "image_url", "file_id", "file_url", "source", "audio",
                       "server_url", "container_id", "item_id", "image", "file_data"}:
        return False
    if value.get("type") in ("item_reference", "computer_call", "input_image", "input_file",
                              "web_search_call", "mcp_call", "file_search_call"):
        return False
    return all(_safe_content(v) for v in value.values())


async def _managed_body(request: Request, model: str, path: str) -> bytes:
    if request.url.query or request.headers.get("content-encoding"):
        raise HTTPException(403, "inference options unavailable")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024 * 1024:
            raise HTTPException(413, "inference request exceeds 1 MiB")
        body.extend(chunk)
    fields = {
        "model", "messages", "input", "system", "instructions", "stream", "temperature",
        "max_tokens", "max_output_tokens", "max_completion_tokens", "top_p", "top_k", "stop",
        "stop_sequences", "reasoning_effort", "reasoning", "thinking", "tools", "tool_choice",
        "parallel_tool_calls", "response_format", "stream_options", "store", "text",
    }
    try:
        doc = json.loads(body)
        if not isinstance(doc, dict) or not doc.keys() <= fields or not model or (
            doc.get("model", model) != model or doc.get("store") or not _safe_content(doc)
        ):
            raise HTTPException(403, "inference request outside workspace policy")
        tools = doc.get("tools", [])
        if not isinstance(tools, list) or any(
            not isinstance(t, dict) or t.get("type", "function") != "function"
            or (not t.get("type") and not (path.endswith("messages") and "input_schema" in t))
            for t in tools
        ):
            raise HTTPException(403, "only local function tools are allowed")
        doc["model"] = model
        if path.endswith("responses"):
            doc["store"] = False
        if path.endswith("chat/completions") and doc.get("stream"):
            doc["stream_options"] = {"include_usage": True}
        return json.dumps(doc, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError) as exc:
        raise HTTPException(422, "invalid inference body") from exc


async def proxy_llm(
    path: str,
    request: Request,
    db: AsyncSession = Depends(get_async_session),
    acquire=Depends(_inference_slot),
    resources: AsyncExitStack = Depends(_proxy_resources),
):
    token, anthropic_auth = _extract_token(request)
    if not token:
        return JSONResponse(
            {"error": {"message": "Missing workspace token", "type": "authentication_error",
                       "code": "unauthenticated"}},
            status_code=401,
        )
    principal = await _principal_from_key(token, db)
    if principal is None or not principal.is_agent or principal.workspace_id is None:
        return JSONResponse(
            {"error": {"message": "Invalid or revoked workspace token",
                       "type": "authentication_error", "code": "unauthenticated"}},
            status_code=401,
        )
    workspace_id = principal.workspace_id
    planning = None

    def _preflight(session: Session) -> tuple[ps.LlmTarget | None, str | None, int]:
        nonlocal planning
        ws = session.get(Workspace, workspace_id, populate_existing=True)
        if ws is None:
            return None, "workspace not found", 404
        planning = brief.inference(ws)
        if (ws.isolated or planning) and (request.method != "POST" or path not in {
            "chat/completions", "responses", "messages", "v1/chat/completions",
            "v1/responses", "v1/messages",
        }):
            return None, "only inference requests are available", 403
        if planning:
            status = planning["status"]
            if status != "available":
                if status in ("token_limit", "expired"):
                    return None, "Plan limit reached. Confirm to skip planning or stop.", 429
                if status == "budget_exhausted":
                    return None, "The workspace LLM budget is exhausted.", 429
                return None, "The owner must request the plan.", 403
        elif ws.status != WorkspaceStatus.RUNNING.value:
            return None, f"workspace {ws.id} is {ws.status}, not running", 409
        elif metering.usage_lost(ws):
            ws_core.request_stop(session, ws, by="platform", reason="missing_llm_usage")
            return None, "previous inference usage unavailable", 429
        elif err := ws_core.llm_budget_error(ws):
            ws_core.request_stop(session, ws, by="platform", reason="budget")
            return None, err, 429
        target = _resolve_endpoint(session, ws)
        if target is None:
            return None, "no LLM endpoint configured for this workspace", 503
        return target, None, 200

    target, err_msg, err_status = await db.run_sync(_preflight)
    if err_msg is not None:
        await db.commit()
        code = "budget_exceeded" if err_status == 429 else "proxy_refused"
        if planning and planning["status"] != "available":
            code = "brief_" + planning["status"]
        return JSONResponse(
            {"error": {"message": err_msg, "type": code, "code": code}},
            status_code=err_status,
        )
    assert target is not None

    upstream_url = f"{target.base_url.rstrip('/')}/{path.lstrip('/')}"
    if request.url.query:
        upstream_url += f"?{request.url.query}"

    fwd_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP_REQ
    }
    restricted = principal.managed or bool(planning)
    if restricted:
        body_bytes = await _managed_body(request, target.model, path)
        await acquire(workspace_id, planning=bool(planning))
        ws = await db.get(Workspace, workspace_id, populate_existing=True)
        if planning:
            if (brief.inference(ws) or {}).get("status") != "available":
                raise HTTPException(409, "inference for this plan ended")
        elif ws.status != WorkspaceStatus.RUNNING.value or ws_core.llm_budget_error(ws):
            raise HTTPException(429, "workspace inference budget exhausted")
        if not metering.begin_usage(ws):
            # A prior lease expired between preflight and the atomic claim.
            # Roll back the new claim instead of extending that request.
            raise HTTPException(429, "previous inference usage unavailable")
        await db.commit()
        fwd_headers = {"content-type": "application/json"}
        if anthropic_auth:
            fwd_headers["anthropic-version"] = "2023-06-01"
    else:
        body_bytes = await request.body()
    if target.api_key:
        if anthropic_auth:
            fwd_headers["x-api-key"] = target.api_key
        else:
            fwd_headers["authorization"] = f"Bearer {target.api_key}"

    async def _close(resource: httpx.Response | httpx.AsyncClient):
        try:
            await resource.aclose()
        except httpx.HTTPError:
            if not restricted:
                raise
            logger.warning("failed to close upstream for ws %s", workspace_id)

    async def _unbilled():
        # No HTTP 200 was accepted. Unlike a truncated successful response, a
        # known rejection is not missing usage and should not block retries.
        if principal.managed:
            with anyio.CancelScope(shield=True):
                row = await db.get(Workspace, workspace_id, populate_existing=True,
                                   with_for_update=True)
                if row and metering.managed_llm_pending(row):
                    metering.finish_usage(row, missing=False)
                await db.commit()

    client = httpx.AsyncClient(timeout=PROXY_TIMEOUT, transport=_transport())
    resources.push_async_callback(_close, client)
    try:
        upstream_req = client.build_request(
            request.method, upstream_url, headers=fwd_headers, content=body_bytes
        )
        upstream_resp = await client.send(upstream_req, stream=True)
        resources.push_async_callback(_close, upstream_resp)
    except httpx.HTTPError as exc:
        await _unbilled()
        return JSONResponse(
            {"error": {"message": ("upstream unavailable" if restricted
                                   else f"upstream LLM unreachable: {exc}"),
                       "type": "upstream_error", "code": "upstream_error"}},
            status_code=502,
        )

    resp_headers = {
        k: v
        for k, v in upstream_resp.headers.items()
        if k.lower() not in _HOP_BY_HOP_RESP
    }
    content_type = (upstream_resp.headers.get("content-type") or "").lower()
    if restricted:
        if upstream_resp.status_code != 200:
            await _unbilled()
            raise HTTPException(502, "inference rejected by upstream")
        resp_headers = {}
    is_sse = "text/event-stream" in content_type

    if not is_sse:
        if restricted:
            # A 200 has already been accepted. HTTPX may fail while reading
            # or closing the response. Keep the received bytes so a complete
            # usage record survives either cancellation or a late close error.
            buffered = bytearray()
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    buffered.extend(chunk)
            except (httpx.HTTPError, OSError):
                raise HTTPException(502, "inference response interrupted") from None
            finally:
                # Commit once, before sending a response or releasing the slot.
                # A partial or unmetered reply stops the managed workspace.
                usage = _json_usage(buffered)
                with anyio.CancelScope(shield=True):
                    await db.run_sync(_record_usage_sync, workspace_id, target, usage)
                    await db.commit()
            if usage.total <= 0:
                raise HTTPException(502, "missing inference usage")
            raw = bytes(buffered)
        else:
            raw = await upstream_resp.aread()
            if upstream_resp.status_code == 200 and (usage := _json_usage(raw)).total > 0:
                await db.run_sync(_record_usage_sync, workspace_id, target, usage)
                await db.commit()
        return Response(
            content=raw,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    tracker = SseUsageTracker()

    async def _settle_stream():
        usage = tracker.finish()
        if restricted or usage.total > 0:
            try:
                await db.run_sync(_record_usage_sync, workspace_id, target, usage)
                await db.commit()
            except Exception as exc:
                await db.rollback()
                logger.error("failed to record streamed LLM usage for ws %s (%s)",
                             workspace_id, type(exc).__name__)

    if upstream_resp.status_code == 200:
        resources.push_async_callback(_settle_stream)

    async def _stream():
        try:
            async for chunk in upstream_resp.aiter_bytes():
                if upstream_resp.status_code == 200:
                    tracker.feed(chunk)
                yield chunk
        except httpx.HTTPError:
            if restricted:
                raise httpx.ReadError("inference stream interrupted") from None
            raise

    return StreamingResponse(
        _stream(),
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        media_type="text/event-stream" if restricted else upstream_resp.headers.get(
            "content-type"
        ),
    )


# FastAPI assigns one OpenAPI operation ID per route, even for multiple methods.
for _method in _PROXY_METHODS:
    router.add_api_route("/{path:path}", proxy_llm, methods=[_method])
