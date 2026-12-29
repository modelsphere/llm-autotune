"""The product API, /api/v1 (docs/rework/openapi.yaml).

Routes move here component by component as the rework builds them; the
routes under /api keep working until their replacements have run in
production.

Errors answer `{"error": {"code", "message", "problems"}}` with a stable code,
as the contract says, rather than FastAPI's `{"detail": ...}`.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AfterValidator

V1_PREFIX = "/api/v1"

IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)]


def _page_cursor(value: str | None) -> str | None:
    """The API emits decimal row IDs or offsets. Keep an empty first-page request valid."""
    if value and (len(value) > 10 or not value.isascii() or not value.isdecimal()
                  or int(value) > 2**31 - 1):
        raise ValueError("use the position returned by the previous page")
    return value


PageCursor = Annotated[str | None, Query(), AfterValidator(_page_cursor)]


class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, problems: list[dict[str, Any]] | None = None
    ):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.problems = problems or []


def _body(code: str, message: str, problems: list[dict[str, Any]]) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "problems": problems}}


def install(app: FastAPI) -> None:
    """The error handlers for /api/v1 (the rest of /api keeps its own shape)."""

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(_body(exc.code, exc.message, exc.problems), status_code=exc.status)

    previous = app.exception_handlers.get(RequestValidationError)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        if not request.url.path.startswith(V1_PREFIX + "/"):
            if previous is not None:
                return await previous(request, exc)
            from fastapi.exception_handlers import request_validation_exception_handler

            return await request_validation_exception_handler(request, exc)
        problems = [
            {"path": "/" + "/".join(str(p) for p in err.get("loc", ())[1:]),
             "message": str(err.get("msg", ""))}
            for err in exc.errors()
        ]
        return JSONResponse(_body("invalid", "the request is not valid", problems), status_code=422)

    from starlette.exceptions import HTTPException as StarletteHTTPException

    previous_http = app.exception_handlers.get(StarletteHTTPException)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        # Raised by dependencies the product API shares with /api (auth).
        if not request.url.path.startswith(V1_PREFIX + "/"):
            if previous_http is not None:
                return await previous_http(request, exc)
            from fastapi.exception_handlers import http_exception_handler

            return await http_exception_handler(request, exc)
        code = _CODES.get(exc.status_code, "error")
        message = exc.detail if isinstance(exc.detail, str) else code
        payload = _body(code, message, [])
        if exc.status_code < 500 and isinstance(exc.detail, dict):
            payload["error"]["message"] = exc.detail.get("message") or message
            payload["error"]["details"] = exc.detail
        elif exc.status_code == 422 and isinstance(exc.detail, list):
            payload["error"]["problems"] = [
                {"path": "/" + "/".join(str(part) for part in p.get("loc", [])),
                 "message": str(p.get("msg", "invalid"))}
                for p in exc.detail if isinstance(p, dict)
            ]
        return JSONResponse(payload, status_code=exc.status_code, headers=exc.headers)


_CODES = {
    400: "invalid", 401: "unauthenticated", 403: "forbidden", 404: "not_found",
    409: "conflict", 422: "invalid", 429: "rate_limited",
}
