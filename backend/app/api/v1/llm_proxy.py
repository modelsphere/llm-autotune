"""Lightweight, transparent LLM metering proxy for workspaces & Arena runs.

Mounted at `/api/v1/llm-proxy/{path:path}`.

Design goals:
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
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core import apikeys
from app.core import platform_settings as ps
from app.core.auth import _principal_from_key
from app.db.base import get_async_session
from app.db.models import LlmEndpoint, Workspace, WorkspaceStatus
from app.workspaces import core as ws_core

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/llm-proxy", tags=["LLM Proxy"])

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
            obj = json.loads(payload)
        except ValueError:
            return
        usage = _extract_usage_dict(obj)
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
    chosen = ((ws.agent or {}).get("llm") or {}).get("endpoint")
    if chosen is None:
        chosen = ps.agent_hosting_settings(session).get("llm_endpoint")
    if chosen is None:
        return None
    row = session.get(LlmEndpoint, int(chosen))
    return ps.target_of(row) if row is not None else None


def _budget_error(ws: Workspace) -> str | None:
    if ws.status != WorkspaceStatus.RUNNING.value:
        return f"workspace {ws.id} is {ws.status}, not running"
    llm_grant = (ws.grant or {}).get("llm") or {}
    token_cap = llm_grant.get("tokens")
    total_tokens = (
        int(ws.llm_input_tokens or 0)
        + int(ws.llm_cached_input_tokens or 0)
        + int(ws.llm_output_tokens or 0)
    )
    if token_cap is not None and total_tokens >= int(token_cap):
        return f"LLM token budget exceeded ({total_tokens} / {token_cap})"
    cost_cap = llm_grant.get("cost_usd")
    if cost_cap is not None and float(ws.llm_cost_usd or 0.0) >= float(cost_cap):
        return f"LLM cost budget exceeded (${ws.llm_cost_usd:.4f} / ${float(cost_cap):.4f})"
    return None


def _record_usage_sync(
    session: Session, workspace_id: int, target: ps.LlmTarget, usage: TokenUsage
) -> None:
    if usage.total <= 0:
        return
    ws = session.get(Workspace, workspace_id)
    if ws is None:
        return
    cost = target.compute_cost(usage.uncached_input, usage.cached_input, usage.output)
    ws_core.report_usage(
        session,
        ws,
        usage.uncached_input,
        usage.output,
        cached_input_tokens=usage.cached_input,
        cost_usd=cost,
    )


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def proxy_llm(
    path: str,
    request: Request,
    db: AsyncSession = Depends(get_async_session),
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

    def _preflight(session: Session) -> tuple[ps.LlmTarget | None, str | None, int]:
        ws = session.get(Workspace, workspace_id)
        if ws is None:
            return None, "workspace not found", 404
        err = _budget_error(ws)
        if err is not None:
            if ws.status == WorkspaceStatus.RUNNING.value:
                ws_core.request_stop(session, ws, by="platform", reason="budget")
                return None, err, 429
            return None, err, 409
        target = _resolve_endpoint(session, ws)
        if target is None:
            return None, "no LLM endpoint configured for this workspace", 503
        return target, None, 200

    target, err_msg, err_status = await db.run_sync(_preflight)
    if err_msg is not None:
        await db.commit()
        code = "budget_exceeded" if err_status == 429 else "proxy_refused"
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
    if target.api_key:
        if anthropic_auth:
            fwd_headers["x-api-key"] = target.api_key
        else:
            fwd_headers["authorization"] = f"Bearer {target.api_key}"

    body_bytes = await request.body()

    client = httpx.AsyncClient(timeout=PROXY_TIMEOUT, transport=_transport())
    try:
        upstream_req = client.build_request(
            request.method, upstream_url, headers=fwd_headers, content=body_bytes
        )
        upstream_resp = await client.send(upstream_req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        return JSONResponse(
            {"error": {"message": f"upstream LLM unreachable: {exc}",
                       "type": "upstream_error", "code": "upstream_error"}},
            status_code=502,
        )

    resp_headers = {
        k: v
        for k, v in upstream_resp.headers.items()
        if k.lower() not in _HOP_BY_HOP_RESP
    }
    content_type = (upstream_resp.headers.get("content-type") or "").lower()
    is_sse = "text/event-stream" in content_type

    if not is_sse:
        try:
            raw = await upstream_resp.aread()
        finally:
            await upstream_resp.aclose()
            await client.aclose()
        if upstream_resp.status_code == 200:
            try:
                parsed = json.loads(raw)
                usage = _extract_usage_dict(parsed)
                if usage is not None and usage.total > 0:
                    await db.run_sync(lambda s: _record_usage_sync(s, workspace_id, target, usage))
                    await db.commit()
            except ValueError:
                pass
        return Response(
            content=raw,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    tracker = SseUsageTracker()

    async def _stream():
        try:
            async for chunk in upstream_resp.aiter_bytes():
                if upstream_resp.status_code == 200:
                    tracker.feed(chunk)
                yield chunk
        finally:
            await upstream_resp.aclose()
            await client.aclose()
            if upstream_resp.status_code == 200:
                usage = tracker.finish()
                if usage.total > 0:
                    try:
                        await db.run_sync(
                            lambda s: _record_usage_sync(s, workspace_id, target, usage)
                        )
                        await db.commit()
                    except Exception:
                        logger.exception(
                            "failed to record streamed LLM usage for ws %s", workspace_id
                        )

    return StreamingResponse(
        _stream(),
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        media_type=upstream_resp.headers.get("content-type"),
    )
