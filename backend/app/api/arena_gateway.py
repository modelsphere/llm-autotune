"""Serve with a dedicated listener behind TLS. No admin, JWT or public UI routes."""

from fastapi import Depends, FastAPI, HTTPException, Request

from app.api import v1
from app.api.v1 import benchmarks, configs, jobs, llm_proxy, workspaces
from app.core.auth import Principal, get_principal


async def task_only(request: Request, principal: Principal = Depends(get_principal)):
    credentials = [
        *request.headers.getlist("authorization"),
        *request.headers.getlist("x-api-key"),
    ]
    if not principal.managed or len(credentials) != 1:
        raise HTTPException(403, "one managed task token required")


app = FastAPI(
    dependencies=[Depends(task_only)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
)
v1.install(app)
for router in (
    workspaces.router,
    benchmarks.router,
    configs.router,
    configs.engine_router,
    jobs.router,
    llm_proxy.router,
):
    app.include_router(router, prefix=v1.V1_PREFIX)
