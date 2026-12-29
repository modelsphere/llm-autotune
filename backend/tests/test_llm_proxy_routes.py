"""Keep the passthrough route usable both over HTTP and in the API description."""

import httpx
from fastapi import FastAPI

from app.api import v1
from app.api.v1 import llm_proxy
from app.db.base import get_async_session

METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}
PREFIX = "/api/v1/llm-proxy"


def _app():
    app = FastAPI()
    v1.install(app)
    app.include_router(llm_proxy.router, prefix=v1.V1_PREFIX)
    app.dependency_overrides[get_async_session] = lambda: None
    return app


def test_each_proxy_method_has_a_stable_openapi_operation():
    def operations():
        schema = _app().openapi()["paths"][f"{PREFIX}/{{path}}"]
        return {method: info["operationId"] for method, info in schema.items()}

    expected = {m.lower(): f"proxy_llm_api_v1_llm_proxy__path__{m.lower()}" for m in METHODS}
    assert operations() == operations() == expected


async def test_proxy_methods_still_win_over_later_routes_and_preserve_allow():
    app = _app()
    path = f"{PREFIX}/v1/chat/completions"

    @app.get(path)
    async def later_plugin():
        return {"unexpected": True}

    assert str(app.url_path_for("proxy_llm", path="v1/chat/completions")) == path
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for method in METHODS:
            response = await client.request(method, path)
            assert response.status_code == 401
            assert response.json()["error"]["code"] == "unauthenticated"
        for method in ("HEAD", "OPTIONS"):
            response = await client.request(method, path)
            assert response.status_code == 405
            assert set(response.headers["allow"].split(", ")) == METHODS
        assert (await client.get("/api/v1/llm-proxy-other/models")).status_code == 404
