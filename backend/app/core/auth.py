import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import apikeys
from app.core.config import get_settings
from app.db.base import get_async_session
from app.db.models import ApiKey, Job, User, UserRole, Workspace
from app.db.models import PolicySession as PolicySessionModel

_audit = logging.getLogger("autotune.managed_access")
_bearer = HTTPBearer(auto_error=False)
# auto_error=False so a request carrying only a JWT is not rejected here before
# the bearer path gets a chance to run.
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _expired(expires_at: datetime | None) -> bool:
    """Whether a key's expiry has passed. Naive timestamps (sqlite strips the
    zone) are read as UTC — the only zone the platform writes."""
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at <= datetime.now(UTC)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), password_hash.encode())
    except ValueError:
        return False


def create_token(user: User) -> str:
    settings = get_settings()
    payload = {
        "sub": str(user.id),
        "role": user.role,
        "exp": datetime.now(UTC) + timedelta(minutes=settings.jwt_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


async def _user_from_jwt(
    credentials: HTTPAuthorizationCredentials | None,
    session: AsyncSession,
) -> User:
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    settings = get_settings()
    try:
        payload = jwt.decode(
            credentials.credentials, settings.jwt_secret, algorithms=[settings.jwt_algorithm]
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token") from exc
    user = (
        await session.execute(select(User).where(User.id == int(payload["sub"])))
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown user")
    return user


# -- machine-to-machine -------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    """Whoever is making this request, person or service.

    Endpoints that both a browser and an external system may call take this
    instead of `User`, so neither has to care which the other is. `actor` is
    what lands in the audit trail: `alice` or `key:fleet-manager`, never the
    credential itself.
    """

    user: User
    actor: str
    via_key: bool = False
    # Set for a workspace token: the agent of this workspace, and nothing
    # else (`for_workspace`, `not_an_agent`).
    workspace_id: int | None = None
    managed: bool = False

    def for_workspace(self, workspace_id: int) -> bool:
        """May this caller act on that workspace's agent routes?"""
        return self.workspace_id == workspace_id

    @property
    def is_agent(self) -> bool:
        return self.workspace_id is not None


async def _principal_from_key(
    presented: str, session: AsyncSession
) -> Principal | None:
    prefix = apikeys.split(presented)
    if prefix is None:
        return None
    key = (
        await session.execute(select(ApiKey).where(ApiKey.prefix == prefix))
    ).scalar_one_or_none()
    if key is None or not key.active or not apikeys.matches(presented, key.key_hash):
        return None
    # A policy-session token is scoped to its session and nothing else: it must
    # not double as a general service key, however valid its hash is. The
    # policy router resolves it with get_policy_session instead.
    if key.policy_session_id is not None:
        return None
    if _expired(key.expires_at):
        return None
    owner = await session.get(User, key.owner_id)
    if owner is None:
        return None
    if key.workspace_id is not None:
        ws = await session.get(Workspace, key.workspace_id)
        if ws is None or ws.owner_id != key.owner_id:
            return None
        managed = managed_evaluation(ws)
        if managed and (ws.status != "running" or not ws.deadline or _expired(ws.deadline)
                        or ws.stop_requested_at is not None):
            return None
        key.last_used_at = datetime.now(UTC)
        await session.commit()
        return Principal(user=owner, actor=f"agent:workspace-{key.workspace_id}",
                         via_key=True, workspace_id=key.workspace_id, managed=managed)
    # Cheap liveness signal, and the only way to tell a key that is still in
    # use from one that was minted and forgotten — which is what you need to
    # know before revoking anything.
    key.last_used_at = datetime.now(UTC)
    await session.commit()
    return Principal(user=owner, actor=f"key:{key.name}", via_key=True)


def agent_may(workspace_id: int, method: str, path: str) -> bool:
    """What a workspace token may call: its own workspace's routes, and
    reading the ledger (configs, benchmarks, a job) and importing a config.
    Everything else is refused, so a token in an agent's pod can never act
    as its owner anywhere else. A job route checks the job is the
    workspace's own."""
    own = f"/api/v1/workspaces/{workspace_id}"
    if path == own or path.startswith(own + "/"):
        return True
    if path.startswith("/api/v1/llm-proxy/"):
        return True
    if method == "GET" and path.startswith(("/api/v1/configs", "/api/v1/benchmarks/",
                                            "/api/v1/jobs/", "/api/v1/engine/",
                                            "/api/v1/targets/")):
        return True
    # A dataset's metadata (its load reading, its summary), never its requests.
    if method == "GET" and path.startswith("/api/v1/datasets/") and not path.endswith("/content"):
        return True
    return method == "POST" and path in ("/api/v1/configs/import", "/api/v1/configs/check")


def contestant_access(endpoint):
    """Opt a route into the limited account role. Ownership checks still apply."""
    endpoint.contestant_access = True
    return endpoint


def managed_evaluation(ws: Workspace) -> bool:
    return bool(ws.isolated and ws.hands_off and (ws.agent or {}).get("hosting") == "hosted")


def owner_or_admin(user: User, owner_id: int | None) -> bool:
    return user.role == UserRole.ADMIN.value or (owner_id is not None and user.id == owner_id)


def job_stop_denial(user: User, job: Job, ws: Workspace | None) -> str | None:
    """Run stops and job cancellations both stop the job. Apply one policy."""
    if job.workspace_id is not None:
        if ws is None or ws.id != job.workspace_id or managed_evaluation(ws):
            return "managed evaluation is hands-off"
        owner_id = ws.owner_id
    else:
        owner_id = job.submitted_by_id
    if not owner_or_admin(user, owner_id):
        return "only the owner or an administrator can stop this job"
    return None


_W = "/api/v1/workspaces/{workspace_id}"
_MANAGED_ROUTES = {
    "GET": {
        _W, _W + "/summary", _W + "/events", _W + "/agent/inbox",
        _W + "/jobs", _W + "/deployments", _W + "/deployments/{deployment_id}",
        _W + "/results", _W + "/results/{result_id}",
        "/api/v1/jobs/{job_id}", "/api/v1/targets/{target_id}",
        "/api/v1/benchmarks/{slug}", "/api/v1/configs/{config_id}",
        "/api/v1/engine/vocabulary",
    },
    "POST": {
        _W + "/agent/heartbeat", _W + "/agent/events", _W + "/agent/usage",
        _W + "/jobs", _W + "/configs/check", "/api/v1/configs/check",
        _W + "/deployments", _W + "/deployments/{deployment_id}/benchmarks",
        _W + "/results/{result_id}/declare", _W + "/stop",
        "/api/v1/llm-proxy/{path:path}",
    },
    "DELETE": {_W + "/deployments/{deployment_id}"},
}


def _managed_may(principal: Principal, request: Request) -> bool:
    route = getattr(request.scope.get("route"), "path", None)
    if not route:
        return False
    # Some FastAPI versions keep the include_router prefix off APIRoute.path.
    if not route.startswith("/api/v1/"):
        route = "/api/v1" + route
    if route not in _MANAGED_ROUTES.get(request.method, ()):
        return False
    concrete = route.replace("{path:path}", "{path}").format_map(request.path_params)
    if concrete != request.scope["path"]:
        return False
    return not route.startswith(_W) or str(request.path_params.get("workspace_id")) == str(
        principal.workspace_id
    )


async def get_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    api_key: str | None = Depends(_api_key_header),
    session: AsyncSession = Depends(get_async_session),
) -> Principal:
    """Accept either a browser session or a service key.

    The key is tried first: an external caller sends only that header, and
    falling through to the JWT path would answer it with "Not authenticated"
    rather than something it can act on.
    """
    # A key may also come as a bearer token (`Authorization: Bearer atk_…`),
    # which is how the product API names it.
    if not api_key and credentials is not None and apikeys.split(credentials.credentials):
        api_key = credentials.credentials
    if api_key:
        principal = await _principal_from_key(api_key, session)
        if principal is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or revoked API key")
        if principal.managed:
            allowed = _managed_may(principal, request)
            _audit.info("workspace=%s method=%s route=%s allowed=%s", principal.workspace_id,
                        request.method, getattr(request.scope.get("route"), "path", ""), allowed)
            if not allowed:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "operation unavailable to this task")
            return principal
        if principal.is_agent and not agent_may(
            principal.workspace_id, request.method, request.url.path
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "a workspace token reaches its own workspace only")
        if principal.is_agent:
            return principal
    else:
        user = await _user_from_jwt(credentials, session)
        principal = Principal(user=user, actor=user.username)
    if (principal.user.role == UserRole.CONTESTANT.value
            and not getattr(request.scope.get("endpoint"), "contestant_access", False)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not available to contestants")
    wid = request.path_params.get("workspace_id")
    if wid is not None and request.method not in ("GET", "HEAD"):
        # Authorize the same integer the handler will receive, including signed spellings.
        try:
            workspace_id = int(wid)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, "invalid workspace identifier") from exc
        if not 0 < workspace_id < 2**63:
            raise HTTPException(422, "invalid workspace identifier")
        ws = await session.get(Workspace, workspace_id)
        if ws is not None and managed_evaluation(ws):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "managed evaluation is hands-off")
    return principal


async def get_current_user(
    principal: Principal = Depends(get_principal),
) -> User:
    return principal.user


async def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != UserRole.ADMIN.value:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin only")
    return user


async def require_admin_principal(
    principal: Principal = Depends(get_principal),
) -> Principal:
    """Admin-only for endpoints that also record `principal.actor`."""
    if principal.user.role != UserRole.ADMIN.value:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin only")
    return principal


# -- policy sessions -----------------------------------------------------------


@dataclass(frozen=True)
class PolicyCaller:
    """The policy container behind a session token.

    Deliberately not a Principal: a session token identifies a *night*, not a
    person or a fleet, and every route that takes this is implicitly scoped to
    `session` — handlers never see a campaign id from the wire without checking
    it against this row.
    """

    session: "PolicySessionModel"
    actor: str  # "policy:<name>" in the audit trail


