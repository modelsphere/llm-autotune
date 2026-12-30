"""Targets, workspaces, their jobs and results, and the agent's channel.

The first cut of the main flow (plan P2.5): a workspace is created ready to
run from a target (by id, or a Hub track) and a start config, confirmed into
the queue, and run by an external agent holding a workspace token. Setup,
Brief, hosted agents, deployments and messages from the user come later;
their routes answer `not_supported` until then.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import sqlite3
from datetime import timedelta
from typing import Any, Literal

import anyio
import httpx
import yaml
from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response
from fastapi.responses import PlainTextResponse
from jsonschema import ValidationError as SchemaError
from sqlalchemy import func, or_, select, type_coerce
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1 import ApiError, IdempotencyKey, PageCursor
from app.api.v1.benchmarks import check_target_metrics, check_target_thresholds
from app.api.v1.jobs import check_retry_config, config_ref, retry_conflict
from app.api.v1.jobs import out as job_out
from app.control.engines import references
from app.control.launch import MachineInfo, get_driver
from app.control.launch.base import DeploymentHandle
from app.control.orchestrator import jobs as job_book
from app.core import platform_settings as ps
from app.core.auth import Principal, contestant_access, get_principal
from app.db.base import get_async_session
from app.db.models import (
    AgentKindRow,
    Cluster,
    ConfigRecord,
    Event,
    Job,
    JobMode,
    Node,
    PlatformSetting,
    Run,
    Target,
    User,
    UserRole,
    Workspace,
    WorkspaceMessage,
    WorkspaceResult,
)
from app.evaluation.benchmark_pin import reference
from app.evaluation.llmbench import LLMBenchClient
from app.reporting.run_log import read_run_log
from app.workspaces import agent_manifest as portable
from app.workspaces import artifacts, core, engines, hosting, insights, vitals
from app.workspaces import targets as target_book

router = APIRouter(tags=["Workspaces"])


def _refused(exc: core.WorkspaceRefused | target_book.TargetRefused) -> ApiError:
    if isinstance(exc, core.WorkspaceRefused):
        return ApiError(exc.status, exc.code, str(exc), exc.problems)
    return ApiError(422, "invalid", str(exc), exc.problems)


def _person(principal: Principal) -> None:
    if principal.is_agent:
        raise ApiError(403, "forbidden", "an agent cannot do this")


# -- agent kinds ------------------------------------------------------------------


def _kind_out(row: AgentKindRow) -> dict[str, Any]:
    return {"kind": row.kind, "version": row.version, "image": row.image,
            "contract": row.contract, "hosting": row.hosting,
            "capabilities": list(row.capabilities or []),
            "exclude_from_auto": row.exclude_from_auto,
            "params_schema": dict(row.params_schema or {}), "pod": dict(row.pod or {}),
            "digest_map": dict(row.digest_map or {}),
            "status": row.status or "active",
            "owner_id": row.owner_id,
            "owner": row.owner or row.actor or "",
            "description": row.description,
            "registered_at": row.registered_at.isoformat() if row.registered_at else None,
            "actor": row.actor}


def _normalize_hosted_pod(body: dict[str, Any]) -> dict[str, Any] | None:
    """Support both unified `pod: {containers: [...]}` and single-image shorthand
    `{image, command?, env?, mounts?, workdir?, memory?, cpu?}`."""
    if body.get("pod") is not None:
        return body["pod"]
    if body.get("image"):
        container: dict[str, Any] = {
            "name": "agent",
            "image": str(body["image"]),
            "command": list(body.get("command") or []),
            "env": {
                "AUTOTUNE_API": "{api}",
                "AUTOTUNE_WORKSPACE": "{workspace}",
                "AUTOTUNE_TOKEN": "{token}",
                "LLM_BASE_URL": "{llm.base_url}",
                "LLM_MODEL": "{llm.model}",
                "LLM_API_KEY": "{llm.api_key}",
                **dict(body.get("env") or {}),
            },
            "mounts": dict(body.get("mounts") or {}),
            "workdir": str(body.get("workdir") or ""),
            "memory": str(body.get("memory") or "2Gi"),
        }
        if body.get("cpu"):
            container["cpu"] = str(body["cpu"])
        return {"containers": [container]}
    return None


@router.get("/agents", tags=["Agent hosting"], summary="The registered agent kinds")
@contestant_access
async def list_agents(
    mine: bool = False,
    owner: str | None = None,
    status: str | None = None,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    query = select(AgentKindRow).order_by(AgentKindRow.kind, AgentKindRow.id)
    owned = AgentKindRow.owner_id == principal.user.id
    if mine or principal.user.role == UserRole.CONTESTANT.value:
        query = query.where(owned)
    if owner:
        query = query.where(AgentKindRow.owner == owner)
    if status:
        query = query.where(AgentKindRow.status == status)
    rows = (await db.execute(query)).scalars()
    result: dict[str, Any] = {"items": [_kind_out(r) for r in rows]}
    if (not mine and not owner and not principal.is_agent
            and principal.user.role != UserRole.CONTESTANT.value):
        default = await db.run_sync(_default_agent)
        if default is not None:
            result["default_agent"] = default
    if mine and principal.user.role != UserRole.ADMIN.value:
        limits = await db.run_sync(ps.agent_hosting_settings)
        # Match registration even when list filters hide archived or external versions.
        # An administrator may have added a version to a user-owned kind.
        counts = await db.execute(
            select(AgentKindRow.kind, func.count(AgentKindRow.id))
            .where(AgentKindRow.kind.in_(select(AgentKindRow.kind).where(owned)))
            .group_by(AgentKindRow.kind)
        )
        result["registration"] = {
            "enabled": limits["allow_self_service_registration"],
            "max_agent_kinds_per_user": limits["max_agent_kinds_per_user"],
            "max_versions_per_kind": limits["max_versions_per_kind"],
            "versions_by_kind": dict(counts.all()),
        }
    return result


SUPPORTED_CONTRACTS = ("1",)


@router.post("/agents", status_code=201, tags=["Agent hosting"],
             summary="Register an agent kind, or a new version of one")
@contestant_access
async def register_agent(body: dict[str, Any] = Body(...),
                         db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    return await _register_agent(body, db, principal, imported=False)


async def _register_agent(body: dict[str, Any], db: AsyncSession, principal: Principal,
                          *, imported: bool):
    _person(principal)
    is_admin = principal.user.role == UserRole.ADMIN.value
    limits = await db.run_sync(ps.agent_hosting_settings)
    if not is_admin and not limits.get("allow_self_service_registration", True):
        raise ApiError(
            403, "forbidden", "self-service agent registration is disabled; admins register kinds"
        )
    missing = [k for k in ("kind", "version", "contract", "hosting") if not body.get(k)]
    if missing:
        raise ApiError(422, "invalid", f"an agent kind needs {', '.join(missing)}",
                       [{"path": f"/{k}", "message": "required"} for k in missing])
    kind_name = str(body["kind"]).strip()
    version_name = str(body["version"]).strip()
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value)
               for value in (kind_name, version_name)):
        raise ApiError(422, "invalid", "invalid agent kind or version")
    if kind_name == "tuning-agent" and principal.user.role == UserRole.CONTESTANT.value:
        raise ApiError(403, "forbidden", "the product default agent name is reserved")
    if kind_name == "hosting":
        raise ApiError(422, "invalid", "'hosting' is a reserved route name",
                       [{"path": "/kind", "message": "reserved"}])
    if str(body["contract"]) not in SUPPORTED_CONTRACTS:
        raise ApiError(422, "not_supported", f"contract {body['contract']} is not supported",
                       [{"path": "/contract", "message": "supported: 1"}])
    if body["hosting"] not in ("hosted", "external"):
        raise ApiError(422, "invalid", "hosting is hosted or external",
                       [{"path": "/hosting", "message": "unknown"}])

    if principal.user.role == UserRole.CONTESTANT.value:
        if body["hosting"] != "hosted":
            raise ApiError(422, "invalid", "contestants register hosted agents only")
        limits = {**limits, "require_digest_pin": True}
    if not isinstance(body.get("params_schema", {}), dict) or not isinstance(
        body.get("capabilities", []), list
    ):
        raise ApiError(422, "invalid", "expected a params_schema object and capabilities array")
    if not all(isinstance(c, str) for c in body.get("capabilities", [])):
        raise ApiError(422, "invalid", "capabilities must be strings")
    if "params" in body and "params_schema" in body:
        raise ApiError(422, "invalid", "provide one parameter declaration")
    try:
        if "params" in body:
            body = {**body, "params_schema": portable.definitions(body["params"])}
        if body.get("params_schema") or "params" in body:
            portable.validate_spec(body.get("params_schema", {}), {})
    except (ValueError, TypeError, KeyError, AttributeError, SchemaError) as exc:
        raise ApiError(422, "invalid", "invalid agent parameter declaration") from exc
    if not is_admin:
        # Serialize registration and quota checks for the same owner.
        await db.scalar(select(User.id).where(User.id == principal.user.id).with_for_update())
    # Namespace ownership: only the original owner or an admin may register new versions.
    existing_kind = (
        await db.execute(
            select(AgentKindRow)
            .where(AgentKindRow.kind == kind_name)
            .order_by(AgentKindRow.id)
            .limit(1)
        )
    ).scalars().first()
    if existing_kind is not None and not is_admin:
        if existing_kind.owner_id is not None and existing_kind.owner_id != principal.user.id:
            raise ApiError(
                403,
                "forbidden",
                f"agent kind {kind_name!r} is owned by {existing_kind.owner or 'another user'}",
            )
        if existing_kind.owner_id is None:
            raise ApiError(
                403,
                "forbidden",
                f"agent kind {kind_name!r} is platform-owned; only admins may add versions",
            )

    pod: dict[str, Any] = {}
    digest_map: dict[str, str] = {}
    if body["hosting"] == "hosted":
        try:
            raw_pod = _normalize_hosted_pod(body)
            pod = hosting.check_pod(raw_pod, limits=limits)
        except (hosting.HostingRefused, ValueError, TypeError) as exc:
            raise ApiError(422, "invalid", str(exc),
                           [{"path": "/pod", "message": str(exc)}]) from exc
        if body.get("params_schema") or "params" in body:
            try:
                portable.validate_spec(body.get("params_schema", {}), pod)
            except (ValueError, SchemaError) as exc:
                raise ApiError(422, "invalid", "invalid agent parameter binding") from exc
        digest_map = hosting.extract_digests(pod)
        if body.get("image") and body["image"] != pod["containers"][0]["image"]:
            raise ApiError(422, "invalid", "image must match the first container")
        body = {**body, "image": pod["containers"][0]["image"]}

    taken = (await db.execute(select(AgentKindRow).where(
        AgentKindRow.kind == kind_name, AgentKindRow.version == version_name,
    ))).scalars().first()
    if taken is not None:
        if sorted(taken.capabilities or []) == sorted(body.get("capabilities") or []) and \
                taken.contract == str(body["contract"]) and \
                taken.hosting == body["hosting"] and taken.image == (body.get("image") or "") \
                and dict(taken.manifest_extensions or {}) == body.get("extensions", {}) \
                and dict(taken.pod or {}) == pod \
                and dict(taken.params_schema or {}) == (body.get("params_schema") or {}):
            return _kind_out(taken)  # registered already, the same
        raise ApiError(409, "conflict", f"{kind_name} {version_name} is registered "
                       "differently; register a new version")
    if not is_admin:
        if existing_kind is None:
            kinds = await db.scalar(select(func.count(AgentKindRow.kind.distinct())).where(
                AgentKindRow.owner_id == principal.user.id))
            if kinds >= limits["max_agent_kinds_per_user"]:
                raise ApiError(429, "quota_exceeded", "agent registration quota reached")
        versions = await db.scalar(select(func.count(AgentKindRow.id)).where(
            AgentKindRow.kind == kind_name))
        if versions >= limits["max_versions_per_kind"]:
            raise ApiError(429, "quota_exceeded", "agent version quota reached")
    if "extensions" in body:
        try:
            portable.validate_extensions(body["extensions"])
        except (ValueError, TypeError, SchemaError) as exc:
            raise ApiError(422, "invalid", "invalid manifest metadata") from exc
    row = AgentKindRow(
        manifest_extensions=body.get("extensions", {}),
        exclude_from_auto=imported or not is_admin,
        kind=kind_name,
        version=version_name,
        image=str(body.get("image") or ""),
        contract=str(body["contract"]),
        hosting=body["hosting"],
        capabilities=[str(c) for c in body.get("capabilities") or []],
        params_schema=dict(body.get("params_schema") or {}),
        pod=pod,
        digest_map=digest_map,
        status="active",
        owner_id=principal.user.id,
        owner=principal.user.username,
        description=str(body.get("description") or ""),
        actor=principal.actor,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _kind_out(row)


@router.post("/agents/import", status_code=201, tags=["Agent hosting"])
@contestant_access
async def import_agent(request: Request, db: AsyncSession = Depends(get_async_session),
                       principal: Principal = Depends(get_principal)):
    """Import one complete YAML or JSON document through normal registration policy."""
    _person(principal)
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > portable.MAX_BYTES:
            raise ApiError(413, "too_large", "agent manifest exceeds 64 KiB")
        data.extend(part)
    try:
        doc = portable.parse(bytes(data))
        spec, values = portable.inspect_manifest(doc)
    except (ValueError, TypeError, RecursionError, yaml.YAMLError, SchemaError) as exc:
        path = exc.json_path if isinstance(exc, SchemaError) else "$"
        raise ApiError(422, "invalid", f"invalid agent manifest at {path}") from exc
    registration = {k: v for k, v in doc.items() if k not in {"schema_version", "params", "values"}}
    registration["params_schema"] = spec
    item = await _register_agent(registration, db, principal, imported=True)
    # Instance values belong to the enrollment/Workspace, never to the shared kind.
    agent = {"kind": item["kind"], "version": item["version"]}
    if values is not None:
        agent["params"] = values
    return {"registered": item, "agent": agent}


@router.get("/agents/{kind}/{version}/export", tags=["Agent hosting"])
@contestant_access
async def export_kind(kind: str, version: str, db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    _person(principal)
    row = await db.scalar(select(AgentKindRow).filter_by(kind=kind, version=version))
    if row is None or (principal.user.role != UserRole.ADMIN.value
                       and principal.user.id != row.owner_id):
        raise ApiError(404, "not_found", "no such agent")
    try:
        return portable.export_agent(row)
    except ValueError as exc:
        raise ApiError(422, "invalid_agent", str(exc)) from exc


def _default_agent(session: Session) -> dict[str, Any] | None:
    setting = session.get(PlatformSetting, ps.DEFAULT_AGENT)
    if setting is None or not setting.value:
        return None
    return json.loads(setting.value)


def _check_default(session: Session, row: AgentKindRow) -> None:
    if row.hosting != "hosted" or row.status != "active":
        raise ApiError(422, "invalid", "select an active hosted agent version")
    try:
        # The target site's policy can change after import. Check every container.
        limits = {**ps.agent_hosting_settings(session), "require_digest_pin": True}
        hosting.check_pod(row.pod, limits=limits)
        portable.export_agent(row)
    except ValueError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc


@router.put("/agents/default", tags=["Agent hosting"], summary="Pin the default Workspace agent")
async def set_default_agent(body: dict[str, Any] = Body(...),
                            db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):
    _admin(principal)
    if set(body) - {"kind", "version", "params"} or not all(
        isinstance(body.get(k), str) and body[k] for k in ("kind", "version")
    ):
        raise ApiError(422, "invalid", "provide kind, exact version and optional params only")
    row = await db.scalar(select(AgentKindRow).filter_by(
        kind=body["kind"], version=body["version"],
    ).with_for_update())
    if row is None:
        raise ApiError(404, "not_found", "agent version is not registered on this site")
    await db.run_sync(_check_default, row)
    try:
        params = portable.registered_params(row, body.get("params", {}))
    except ValueError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
    choice = {"kind": row.kind, "version": row.version, "params": params}
    await ps.put(db, ps.DEFAULT_AGENT, json.dumps(choice), principal.user.id)
    await db.commit()
    return {"default_agent": choice}


@router.delete("/agents/default", tags=["Agent hosting"], summary="Restore default agent selection")
async def clear_default_agent(db: AsyncSession = Depends(get_async_session),
                              principal: Principal = Depends(get_principal)):
    _admin(principal)
    await ps.put(db, ps.DEFAULT_AGENT, "", principal.user.id)
    await db.commit()
    return {"default_agent": None}


def _agent_of(session: Session, raw: Any) -> dict[str, Any]:
    if raw is not None and not isinstance(raw, dict):
        raise ApiError(422, "invalid", "agent must be an object",
                       [{"path": "/agent", "message": "expected an object"}])
    raw = raw or {}
    default = _default_agent(session)
    if default and not raw.get("kind") and not raw.get("version"):
        supplied = raw.get("params", {})
        if not isinstance(supplied, dict):
            raise ApiError(422, "invalid", "agent params must be an object")
        raw = {**raw, **default, "params": {**default["params"], **supplied}}
    kind = str(raw.get("kind") or "tuning-agent")
    query = select(AgentKindRow).where(AgentKindRow.kind == kind, AgentKindRow.status == "active")
    if kind == "tuning-agent" and not raw.get("version"):
        # Importing a newer namesake must not change a site's implicit default.
        query = query.where(AgentKindRow.exclude_from_auto.is_(False))
    if raw.get("version"):
        query = query.where(AgentKindRow.version == str(raw["version"]))
    row = session.scalars(query.order_by(AgentKindRow.id.desc())).first()
    if row is None:
        raise ApiError(422, "invalid", f"no agent kind {kind}"
                       + (f" {raw['version']}" if raw.get("version") else ""),
                       [{"path": "/agent/version" if raw.get("version") else "/agent/kind",
                         "message": "not registered or archived"}])
    is_default = default is not None and (row.kind, row.version) == (
        default["kind"], default["version"]
    )
    if is_default:
        _check_default(session, row)
    if row.hosting == "hosted":
        conf = hosting.settings(session)
        cluster = hosting.cluster_id(conf.get("cluster"))
        if cluster is not None and session.get(Cluster, cluster) is None:
            raise ApiError(
                422, "not_supported",
                f"Agent hosting cluster {cluster} no longer exists. Ask an admin to select a "
                "cluster with PUT /api/v1/agents/hosting, or use an external agent.",
                [{"path": "/agent/kind", "message": "missing hosting cluster"}],
            )
        if cluster is None or not conf.get("api_url"):
            raise ApiError(422, "not_supported", "this install hosts no agents yet: an admin sets "
                           "PUT /api/v1/agents/hosting first, or use an external kind",
                           [{"path": "/agent/kind", "message": "hosted"}])
    try:
        values = portable.registered_params(row, raw.get("params", {}), strict=is_default)
    except (ValueError, TypeError) as exc:
        raise ApiError(422, "invalid", "invalid agent parameters",
                       [{"path": "/agent/params", "message": str(exc)}]) from exc
    out: dict[str, Any] = {
        "kind": row.kind, "version": row.version, "params": values,
        "contract": row.contract, "hosting": row.hosting,
        "capabilities": list(row.capabilities or []),
        **hosting.agent_image_snapshot(row),
    }
    if isinstance(raw.get("llm"), dict):
        out["llm"] = dict(raw["llm"])
    # Deleting the registering account clears owner_id, not its recorded owner.
    if row.hosting == "hosted" and (is_default or row.owner_id is not None or row.owner):
        out["llm"] = {**out.get("llm", {}), "metered": True}
    return out


# -- targets -----------------------------------------------------------------------


@router.post("/targets", status_code=201, tags=["Setup"], summary="Create a target")
async def create_target(body: dict[str, Any] = Body(...),
                        db: AsyncSession = Depends(get_async_session),
                        principal: Principal = Depends(get_principal)):
    _person(principal)
    check_target_thresholds(body)
    slug = body.get("benchmark")
    held = None
    if isinstance(slug, str) and slug:
        held = await anyio.to_thread.run_sync(lambda: LLMBenchClient().get_benchmark(slug))
        if held is None:
            raise ApiError(404, "not_found", f"LLMBench has no benchmark {slug}",
                           [{"path": "/benchmark", "message": "unknown"}])
        if not held.get("is_locked"):
            raise ApiError(409, "conflict", f"benchmark {slug} is not locked",
                           [{"path": "/benchmark", "message": "not locked"}])
    try:
        document = target_book.document_from_input(body, (held or {}).get("config_hash") or "")
        document["benchmark"] = reference({**(held or {}), "slug": slug})
        check_target_metrics(held, document)
    except target_book.TargetRefused as exc:
        raise _refused(exc) from exc

    def _create(session: Session) -> int:
        return target_book.create(session, document, actor=principal.actor).id

    target_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: _target_out(s, target_id, None))


def _target_out(session: Session, target_id: int, revision: int | None) -> dict[str, Any]:
    target = session.get(Target, target_id)
    if target is None:
        raise ApiError(404, "not_found", f"no target {target_id}")
    try:
        rev = target_book.revision(session, target, revision)
    except Exception:
        raise ApiError(404, "not_found", f"target {target_id} has no revision {revision}") \
            from None
    return target_book.out(target, rev)


@router.get("/targets/{target_id}", tags=["Setup"], summary="A target, at a revision")
async def get_target(target_id: int, revision: int | None = None,
                     db: AsyncSession = Depends(get_async_session),
                     principal: Principal = Depends(get_principal)):
    if principal.is_agent:
        ws = await db.get(Workspace, principal.workspace_id)
        if not ws or (ws.isolated and (
            target_id != ws.target_id or revision not in (None, ws.target_revision)
        )):
            raise ApiError(404, "not_found", "unknown workspace target")
        if ws.isolated:
            revision = ws.target_revision
    return await db.run_sync(lambda s: _target_out(s, target_id, revision))


# -- workspaces ----------------------------------------------------------------------


def _visible(
    session: Session, workspace_id: int, principal: Principal, *, for_update: bool = False,
) -> Workspace:
    ws = session.get(Workspace, workspace_id, with_for_update=for_update or None,
                     populate_existing=for_update)
    allowed = ws is not None and (
        principal.for_workspace(workspace_id)
        or (not principal.is_agent and (ws.owner_id == principal.user.id
                                        or principal.user.role == UserRole.ADMIN.value))
    )
    if not allowed:
        raise ApiError(404, "not_found", f"no workspace {workspace_id}")
    return ws


def _owner_only(principal: Principal) -> None:
    if principal.is_agent:
        raise ApiError(403, "forbidden", "only a person acts on the workspace itself")


@router.post("/workspaces", status_code=201, summary="Create a workspace")
async def create_workspace(body: dict[str, Any] = Body(...),
                           idempotency_key: IdempotencyKey = None,
                           db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    _person(principal)

    def _create(session: Session) -> int:
        if idempotency_key:
            session.scalar(select(User.id).where(User.id == principal.user.id).with_for_update())
            again = session.scalars(select(Workspace).where(
                Workspace.idempotency_key == idempotency_key,
                Workspace.owner_id == principal.user.id)).first()
            if again is not None:
                return again.id
        agent = _agent_of(session, body.get("agent"))
        if body.get("isolated") and body.get("hands_off") and agent["hosting"] == "hosted":
            raise ApiError(403, "forbidden", "managed evaluations are dispatched by the scheduler")
        try:
            return core.create(session, body, owner=principal.user, actor=principal.actor,
                               agent=agent, idempotency_key=idempotency_key).id
        except (core.WorkspaceRefused, target_book.TargetRefused) as exc:
            raise _refused(exc) from exc

    ws_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: core.out(s, s.get(Workspace, ws_id)))


@router.get("/workspaces", summary="Workspaces, newest first")
async def list_workspaces(status: str | None = None, label: str | None = None,
                          track: str | None = None, owner: str | None = None,
                          limit: int = Query(50, ge=1, le=500), cursor: PageCursor = None,
                          db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    _person(principal)

    def _list(session: Session) -> dict[str, Any]:
        query = select(Workspace).order_by(Workspace.id.desc())
        if principal.user.role != UserRole.ADMIN.value:
            query = query.where(Workspace.owner_id == principal.user.id)
        if status:
            query = query.where(Workspace.status == status)
        if owner:
            query = query.where(Workspace.owner == owner)
        if track:
            query = query.join(Target, Target.id == Workspace.target_id).where(
                Target.track == track)
        if label:
            # Page over matches only. Generic JSON.contains uses string matching.
            if session.get_bind().dialect.name == "postgresql":
                query = query.where(type_coerce(Workspace.labels, JSONB).contains([label]))
            else:
                labels = func.json_each(Workspace.labels).table_valued("value")
                query = query.where(
                    select(1).select_from(labels).where(labels.c.value == label).exists()
                )
        if cursor:
            query = query.where(Workspace.id < int(cursor))
        rows = session.scalars(query.limit(limit + 1)).all()
        more = len(rows) > limit
        rows = rows[:limit]
        return {"items": [core.out(session, w) for w in rows],
                "next_cursor": str(rows[-1].id) if more and rows else None}

    return await db.run_sync(_list)


@router.get("/workspaces/{workspace_id}", summary="A workspace")
async def get_workspace(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                        principal: Principal = Depends(get_principal)):
    item = await db.run_sync(lambda s: core.out(s, _visible(s, workspace_id, principal)))
    return _workspace_view(item, principal)


def _workspace_view(item: dict, principal: Principal) -> dict:
    if principal.managed:
        for k in ("owner", "allocation", "annotations"):
            item.pop(k, None)
        for k in ("pod", "llm"):
            item["agent"].pop(k, None)
        for k in ("nodes", "pool", "pool_id", "node_ids", "candidate_pool_ids", "gang_name"):
            item["grant"].pop(k, None)
    return item


async def _act(db: AsyncSession, workspace_id: int, principal: Principal, fn) -> dict[str, Any]:
    def _do(session: Session) -> None:
        ws = _visible(session, workspace_id, principal, for_update=True)
        try:
            fn(session, ws)
        except (core.WorkspaceRefused, target_book.TargetRefused) as exc:
            raise _refused(exc) from exc

    await db.run_sync(_do)
    await db.commit()
    item = await db.run_sync(lambda s: core.out(s, s.get(Workspace, workspace_id)))
    return _workspace_view(item, principal)


@router.post("/workspaces/{workspace_id}/confirm",
             summary="Start it: the allocation joins the queue")
async def confirm_workspace(workspace_id: int, body: dict[str, Any] = Body(default={}),
                            db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):
    _owner_only(principal)
    return await _act(db, workspace_id, principal,
                      lambda s, ws: core.confirm(s, ws, actor=principal.actor, body=body or {}))


@router.post("/workspaces/{workspace_id}/stop", status_code=202, summary="End the run")
async def stop_workspace(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    reason = "agent" if principal.is_agent else "user"
    return await _act(db, workspace_id, principal,
                      lambda s, ws: core.request_stop(s, ws, by=principal.actor, reason=reason))


@router.post("/workspaces/{workspace_id}/pause", status_code=202,
             summary="Release the cards and stop the clock")
async def pause_workspace(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    _owner_only(principal)
    return await _act(db, workspace_id, principal,
                      lambda s, ws: core.pause(s, ws, actor=principal.actor))


@router.post("/workspaces/{workspace_id}/resume", status_code=202,
             summary="Queue the cards again for the time left")
async def resume_workspace(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    _owner_only(principal)
    return await _act(db, workspace_id, principal,
                      lambda s, ws: core.resume(s, ws, actor=principal.actor))


@router.post("/workspaces/{workspace_id}/agent/token", status_code=201,
             tags=["Agent hosting"],
             summary="Issue the workspace token an external agent runs with (shown once)")
async def workspace_token(workspace_id: int, response: Response,
                          db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    _owner_only(principal)

    def _issue(session: Session) -> str:
        # Manual rotation invalidates the current token. Hosted credentials
        # belong to the platform and rotate only as part of its pod lifecycle.
        ws = _visible(session, workspace_id, principal, for_update=True)
        if ws.owner_id != principal.user.id:
            raise ApiError(403, "forbidden", "only the workspace owner can issue a token")
        if (ws.agent or {}).get("hosting") != "external":
            raise ApiError(403, "forbidden", "manual tokens are only for external agents")
        if ws.status in ("stopping", "stopped"):
            raise ApiError(409, "state_conflict", f"the workspace is {ws.status}")
        return core.issue_token(session, ws)

    token = await db.run_sync(_issue)
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": token, "workspace": str(workspace_id),
            "note": "Shown once. Send it as `Authorization: Bearer <token>`; it reaches this "
                    "workspace only and is revoked when the workspace stops."}


# -- jobs and results ----------------------------------------------------------------


@router.get("/workspaces/{workspace_id}/jobs", summary="The workspace's jobs, newest first")
async def workspace_jobs(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    def _list(session: Session) -> dict[str, Any]:
        _visible(session, workspace_id, principal)
        ws = session.get(Workspace, workspace_id)
        jobs = session.scalars(select(Job).where(
            Job.workspace_id == workspace_id, Job.mode != JobMode.DEPLOY.value,
        ).order_by(Job.id.desc())).all()
        known = insights.measurements(session, ws)
        return {"items": [job_out(session, j, known, managed=principal.managed) for j in jobs],
                "next_cursor": None}

    return await db.run_sync(_list)


def _check_job_retry(session: Session, ws: Workspace, job: Job, body: dict[str, Any]) -> None:
    # Replaying a receipt must work after release or budget exhaustion. Use
    # only the recorded job and workspace, without a new admission check.
    if job.mode != JobMode.BENCH.value:
        from app.api.v1.configs import check_workspace_ref

        ref = body.get("config")
        check_workspace_ref(session, ws, ref)
        check_retry_config(session, job, ref)
    if job.mode == JobMode.DEPLOY.value:
        if body.get("cards") is not None and body["cards"] != job_book.cards_of(job):
            raise retry_conflict("cards")
    elif core.search_dataset_label(ws, body.get("dataset")) != (job.dataset or core.VALIDATION):
        raise retry_conflict("dataset")


@router.post("/workspaces/{workspace_id}/jobs", status_code=202,
             summary="Agent: measure one config on the allocation")
async def add_workspace_job(workspace_id: int, body: dict[str, Any] = Body(...),
                            idempotency_key: IdempotencyKey = None,
                            db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):

    def _add(session: Session) -> int:
        ws = _visible(session, workspace_id, principal, for_update=True)
        if idempotency_key:
            again = session.scalars(select(Job).where(
                Job.workspace_id == ws.id, Job.mode == JobMode.MEASURE.value,
                Job.final.is_(False), Job.idempotency_key == idempotency_key)).first()
            if again is not None:
                _check_job_retry(session, ws, again, body)
                return again.id
        config = _config_of(session, body.get("config"), ws, principal.actor)
        try:
            job = core.add_job(session, ws, config, actor=principal.actor,
                               annotations=body.get("annotations") or {},
                               dataset=body.get("dataset"))
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc
        job.idempotency_key = idempotency_key
        return job.id

    job_id = await db.run_sync(_add)
    await db.commit()
    return await db.run_sync(lambda s: _with_note(s, s.get(Job, job_id), principal))


def _with_note(session: Session, job: Job, principal: Principal) -> dict[str, Any]:
    """A new measurement, and a note when its config's mean is already known."""
    out = job_out(session, job, managed=principal.managed)
    note = insights.note_for(session, session.get(Workspace, job.workspace_id), job.config_id)
    if note:
        out["note"] = note
    return out


@router.get("/workspaces/{workspace_id}/results",
            summary="One row per measured config on each search dataset")
async def workspace_results(workspace_id: int, dataset: str | None = None,
                            db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):
    def _list(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        rows = core.results(session, ws)
        if dataset:
            rows = [r for r in rows if r["dataset"] == dataset]
        return {"items": rows, "next_cursor": None}

    out = await db.run_sync(_list)
    await db.commit()
    return out


def _result_row(session: Session, ws: Workspace, result_id: str) -> WorkspaceResult:
    row = session.get(WorkspaceResult, int(result_id)) if result_id.isdigit() else None
    if row is None or row.workspace_id != ws.id:
        raise ApiError(404, "not_found", f"workspace {ws.id} has no result {result_id}")
    return row


@router.get("/workspaces/{workspace_id}/results/{result_id}", summary="One result")
async def workspace_result(workspace_id: int, result_id: str,
                           db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    def _one(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        row = _result_row(session, ws, result_id)
        return next(r for r in core.results(session, ws) if r["id"] == str(row.id))

    return await db.run_sync(_one)


@router.post("/workspaces/{workspace_id}/results/{result_id}/declare",
             summary="Declare a workspace result best or request final verification")
async def declare_result(workspace_id: int, result_id: str, body: dict[str, Any] = Body(...),
                         db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    def _declare(session: Session) -> None:
        ws = _visible(session, workspace_id, principal, for_update=True)
        row = _result_row(session, ws, result_id)
        try:
            core.declare(session, ws, row, str(body.get("as") or ""), actor=principal.actor)
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc

    await db.run_sync(_declare)
    await db.commit()
    return await workspace_result(workspace_id, result_id, db, principal)


# -- the agent's channel --------------------------------------------------------------


def _agent_only(principal: Principal, workspace_id: int) -> None:
    if not principal.for_workspace(workspace_id):
        raise ApiError(403, "forbidden", "the agent's channel takes the workspace token")


@router.post("/workspaces/{workspace_id}/agent/heartbeat", tags=["Agent hosting"],
             summary="Agent: alive, and what it is doing")
async def heartbeat(workspace_id: int, body: dict[str, Any] | None = Body(None),
                    db: AsyncSession = Depends(get_async_session),
                    principal: Principal = Depends(get_principal)):
    _agent_only(principal, workspace_id)

    def _beat(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        return core.heartbeat(session, ws, str((body or {}).get("doing") or ""))

    out = await db.run_sync(_beat)
    await db.commit()
    return out


@router.post("/workspaces/{workspace_id}/agent/usage", tags=["Agent hosting"],
             summary="Agent: LLM tokens used since the last report")
async def usage(workspace_id: int, body: dict[str, Any] = Body(...),
                db: AsyncSession = Depends(get_async_session),
                principal: Principal = Depends(get_principal)):
    _agent_only(principal, workspace_id)
    counts = [body.get("input_tokens"), body.get("output_tokens")]
    cached = body.get("cached_input_tokens", 0)
    if not all(
        isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in (*counts, cached)
    ):
        raise ApiError(
            422,
            "invalid",
            "usage is input_tokens, output_tokens (and optional cached_input_tokens)",
            [{"path": "/input_tokens", "message": "expected a non-negative integer"}],
        )

    def _report(session: Session) -> int | None:
        ws = _visible(session, workspace_id, principal)
        if principal.managed or (ws.agent.get("llm") or {}).get("metered"):
            # Preserve the usage response for clients that also report proxy traffic.
            limit = (ws.grant.get("llm") or {}).get("tokens")
            return None if limit is None else max(0, int(limit) - core.total_llm_tokens(ws))
        return core.report_usage(
            session, ws, counts[0], counts[1], cached_input_tokens=cached
        )

    left = await db.run_sync(_report)
    await db.commit()
    return {"llm_tokens_left": left}


_message_out = core.message_out


@router.get("/workspaces/{workspace_id}/agent/inbox", tags=["Agent hosting"],
            summary="Agent: messages and notices since the last one seen")
async def inbox(workspace_id: int, after: PageCursor = None,
                wait_seconds: int = Query(0, ge=0, le=60),
                db: AsyncSession = Depends(get_async_session),
                principal: Principal = Depends(get_principal)):
    _agent_only(principal, workspace_id)
    after_id = int(after or 0)

    def _read(session: Session) -> list[dict[str, Any]]:
        _visible(session, workspace_id, principal)
        rows = session.scalars(select(WorkspaceMessage).where(
            WorkspaceMessage.workspace_id == workspace_id, WorkspaceMessage.to == "agent",
            WorkspaceMessage.id > after_id).order_by(WorkspaceMessage.id)).all()
        return [_message_out(m) for m in rows]

    items = await db.run_sync(_read)
    waited = 0
    while not items and waited < wait_seconds:
        await asyncio.sleep(1)
        waited += 1
        db.expire_all()
        items = await db.run_sync(_read)
    return {"items": items, "next": items[-1]["id"] if items else after}


# -- deployments -----------------------------------------------------------------------


def _config_of(session: Session, ref: Any, ws: Workspace | None = None,
               actor: str = "") -> ConfigRecord:
    if ws is not None and ws.isolated:
        from app.api.v1.configs import check_workspace_ref

        check_workspace_ref(session, ws, ref)
    return config_ref(session, ref, actor=actor, origin_kind="workspace" if ws else "agent",
                      origin_ref=f"workspace {ws.id}" if ws else "")


def _deployment(session: Session, ws: Workspace, deployment_id: str) -> Job:
    row = session.get(Job, int(deployment_id)) if deployment_id.isdigit() else None
    if row is None or row.workspace_id != ws.id or row.mode != JobMode.DEPLOY.value:
        raise ApiError(404, "not_found", f"workspace {ws.id} has no deployment {deployment_id}")
    return row


# -- workspace engine references and launch preview ----------------------------------


def _with_target(session: Session, workspace_id: int, principal: Principal) -> Workspace:
    ws = _visible(session, workspace_id, principal)
    if ws.target_id is None:
        raise ApiError(409, "state_conflict", "Setup has not created the workspace target yet")
    return ws


def _engine_input(session, workspace_id, principal, base, image, deployment):
    ws = _with_target(session, workspace_id, principal)
    job = _deployment(session, ws, deployment) if deployment else None
    try:
        recipe, mounted = engines.resolve(session, ws, base, image, job)
    except ValueError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
    run = core.engine_run(session, job) if job else None
    return ws, recipe, mounted, (run.env_snapshot if run else None)


@router.get("/workspaces/{workspace_id}/engine/context")
async def engine_context(workspace_id: int, base: str = "", image: str = "", deployment: str = "",
                         db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    def read(session: Session):
        ws, recipe, mounted, snapshot = _engine_input(session, workspace_id, principal,
                                            base, image, deployment)
        return {"base": base or (None if deployment else "start"), "deployment": deployment or None,
                **engines.context(session, ws, recipe, mounted, snapshot)}

    return await db.run_sync(read)


@router.get("/workspaces/{workspace_id}/engine/vocabulary")
async def engine_vocabulary(workspace_id: int, base: str = "", image: str = "",
                            deployment: str = "", kind: str = Query("", pattern="^(|flag|env)$"),
                            query: str = Query("", max_length=200), direction: str = "",
                            level: str = Query("", pattern="^(|high|mid|low|unknown)$"),
                            limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0),
                            db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):
    def read(session: Session):
        ws, recipe, _, snapshot = _engine_input(
            session, workspace_id, principal, base, image, deployment)
        return engines.flags(session, ws, recipe, kind=kind, query=query, direction=direction,
                             level=level, limit=limit, offset=offset, snapshot=snapshot)

    return await db.run_sync(read)


@router.get("/workspaces/{workspace_id}/engine/{kind}")
async def engine_reference(workspace_id: int, kind: Literal["docs", "source"], op: str,
                           base: str = "", image: str = "", deployment: str = "",
                           component: str = "", revision: str = "", path: str = "",
                           pattern: str = "", start: int = 1, lines: int = 30,
                           limit: int = Query(20, alias="max"),
                           db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    context = await engine_context(workspace_id, base, image, deployment, db, principal)
    try:
        result = await anyio.to_thread.run_sync(lambda: references.lookup(
            context["references"], kind, op, component=component, revision=revision, path=path,
            pattern=pattern, start=start, lines=lines, limit=limit))
    except ValueError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise ApiError(503, "unavailable", "reference index unavailable or timed out") from exc
    return {"base": context["base"], "deployment": context["deployment"],
            "engine": context["engine"], "image": context["image"], **result}


@router.post("/workspaces/{workspace_id}/configs/check")
async def workspace_check(workspace_id: int, body: dict[str, Any] = Body(...),
                          db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    from app.api.v1 import configs
    from app.control.recipe.shape import shape
    from app.ledger import configs as ledger
    from app.ledger import refs
    from app.workspaces import preflight

    def preview(session: Session):
        ws = _with_target(session, workspace_id, principal)
        ref = body.get("config")
        configs.check_workspace_ref(session, ws, ref)
        try:
            recipe, files, row = refs.build(session, ref)
            if row is None:
                base = session.get(ConfigRecord, int(ref["from"])) if "from" in ref else None
                row = ConfigRecord(recipe=recipe.model_dump(), files=files, engine=recipe.engine,
                                   gpu_type=base.gpu_type if base else "")
            details = preflight.validate(session, ws, row)
            if not details:
                return configs.check(session, ref, body.get("cards"))
            count = shape(recipe).total_gpus
            if body.get("cards") not in (None, count):
                raise core.WorkspaceRefused(f"expected {count} cards")
            return {"ok": True, "problems": [], "cards": count, "image": recipe.image,
                    "engine": recipe.engine, "flags": recipe.flags(), "env": recipe.env(),
                    "files": sorted(files),
                    "config_hash": ledger.identify(session, recipe, files)[0], **details}
        except refs.RefRefused as exc:
            return {"ok": False, "problems": [{"path": exc.path, "message": str(exc)}]}
        except core.WorkspaceRefused as exc:
            return {"ok": False, "problems": exc.problems or [
                {"path": "/config", "message": str(exc)}]}
        except (TypeError, ValueError, AttributeError, KeyError) as exc:
            return {"ok": False, "problems": [{"path": "/config", "message": str(exc)}]}

    return await db.run_sync(preview)


def _deployment_view(session, job, principal):
    item = core.deployment_out(session, job)
    if principal.managed:
        for k in ("address", "machine", "gpus"):
            item.pop(k, None)
        if item.get("failure"):
            item["failure"].pop("message", None)
    return item


@router.get("/workspaces/{workspace_id}/deployments", summary="Engines kept up on the allocation")
async def list_deployments(workspace_id: int, live: bool = False,
                           db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    def _list(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        rows = core.deployments(session, ws, live_only=live)
        return {"items": [_deployment_view(session, d, principal) for d in reversed(rows)],
                "next_cursor": None}

    return await db.run_sync(_list)


@router.post("/workspaces/{workspace_id}/deployments", status_code=202,
             summary="Agent: launch a config and keep it up")
async def create_deployment(workspace_id: int, body: dict[str, Any] = Body(...),
                            idempotency_key: IdempotencyKey = None,
                            db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):
    cards = body.get("cards")
    if cards is not None and (not isinstance(cards, int) or isinstance(cards, bool)):
        raise ApiError(422, "invalid", "cards is a whole number",
                       [{"path": "/cards", "message": "expected an integer"}])

    def _add(session: Session) -> int:
        ws = _visible(session, workspace_id, principal, for_update=True)
        if idempotency_key:
            again = session.scalars(select(Job).where(
                Job.workspace_id == ws.id, Job.mode == JobMode.DEPLOY.value,
                Job.idempotency_key == idempotency_key)).first()
            if again is not None:
                _check_job_retry(session, ws, again, body)
                return again.id
        config = _config_of(session, body.get("config"), ws, principal.actor)
        try:
            job = core.add_deployment(session, ws, config, actor=principal.actor, cards=cards,
                                      annotations=body.get("annotations") or {})
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc
        job.idempotency_key = idempotency_key
        return job.id

    job_id = await db.run_sync(_add)
    await db.commit()
    return await db.run_sync(lambda s: _deployment_view(s, s.get(Job, job_id), principal))


@router.get("/workspaces/{workspace_id}/deployments/{deployment_id}", summary="A deployment")
async def get_deployment(workspace_id: int, deployment_id: str,
                         db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    def _get(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        return _deployment_view(session, _deployment(session, ws, deployment_id), principal)

    return await db.run_sync(_get)


@router.delete("/workspaces/{workspace_id}/deployments/{deployment_id}", status_code=202,
               summary="Agent: release a deployment")
async def release_deployment(workspace_id: int, deployment_id: str,
                             db: AsyncSession = Depends(get_async_session),
                             principal: Principal = Depends(get_principal)):
    def _release(session: Session) -> int:
        ws = _visible(session, workspace_id, principal)
        row = _deployment(session, ws, deployment_id)
        core.release_deployment(session, row, actor=principal.actor)
        return row.id

    job_id = await db.run_sync(_release)
    await db.commit()
    return await db.run_sync(lambda s: _deployment_view(s, s.get(Job, job_id), principal))


@router.post("/workspaces/{workspace_id}/deployments/{deployment_id}/benchmarks",
             status_code=202, summary="Agent: benchmark a kept deployment")
async def benchmark_deployment(workspace_id: int, deployment_id: str,
                               body: dict[str, Any] | None = Body(None),
                               idempotency_key: IdempotencyKey = None,
                               db: AsyncSession = Depends(get_async_session),
                               principal: Principal = Depends(get_principal)):
    body = body or {}
    if body.get("final"):
        raise ApiError(422, "not_supported",
                       "a final check runs on a fresh launch: declare the result final "
                       "(POST /workspaces/{id}/results/{result}/declare)",
                       [{"path": "/final", "message": "declare the result instead"}])

    def _add(session: Session) -> int:
        ws = _visible(session, workspace_id, principal, for_update=True)
        row = _deployment(session, ws, deployment_id)
        if idempotency_key:
            again = session.scalars(select(Job).where(
                Job.workspace_id == ws.id, Job.deployment_id == row.id,
                Job.idempotency_key == idempotency_key)).first()
            if again is not None:
                _check_job_retry(session, ws, again, body)
                return again.id
        try:
            job = core.add_benchmark(session, ws, row, actor=principal.actor,
                                     annotations=body.get("annotations") or {},
                                     dataset=body.get("dataset"))
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc
        job.idempotency_key = idempotency_key
        return job.id

    job_id = await db.run_sync(_add)
    await db.commit()
    return await db.run_sync(lambda s: _with_note(s, s.get(Job, job_id), principal))


async def _engine(db: AsyncSession, workspace_id: int, deployment_id: str,
                  principal: Principal, *, serving: bool) -> Run:
    """The deployment's engine run: the serving one, or (`serving=False`)
    its latest, live or not."""
    def _find(session: Session) -> int:
        ws = _visible(session, workspace_id, principal)
        row = _deployment(session, ws, deployment_id)
        if serving:
            run = core.engine_run(session, row)
            if run is None:
                raise ApiError(409, "state_conflict",
                               f"deployment {row.id} is {core.deployment_status(session, row)}, "
                               "not serving")
            return run.id
        runs = job_book.runs_of(session, row)
        if not runs:
            raise ApiError(404, "not_found", f"deployment {row.id} has not launched yet")
        return runs[-1].id

    return await db.get(Run, await db.run_sync(_find))


@router.get("/workspaces/{workspace_id}/deployments/{deployment_id}/log",
            response_class=PlainTextResponse, summary="The engine's log")
async def deployment_log(workspace_id: int, deployment_id: str,
                         tail: int = Query(500, ge=1, le=20000),
                         db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    run = await _engine(db, workspace_id, deployment_id, principal, serving=False)
    text = await read_run_log(db, run)
    return "\n".join((text or "").splitlines()[-tail:])


@router.post("/workspaces/{workspace_id}/deployments/{deployment_id}/exec",
             summary="Agent: run a command inside the engine container")
async def deployment_exec(workspace_id: int, deployment_id: str,
                          body: dict[str, Any] = Body(...),
                          db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    """For diagnosis. The deployment is tainted from here on, whatever the
    command did: it can no longer be benchmarked; deploy its config again to
    measure it. stdout carries stdout and stderr together."""
    command = body.get("command")
    if isinstance(command, list) and command and all(isinstance(c, str) for c in command):
        line = shlex.join(command)
    elif isinstance(command, str) and command.strip():
        line = command
    else:
        raise ApiError(422, "invalid", "command is a list of arguments",
                       [{"path": "/command", "message": 'expected e.g. ["nvidia-smi"]'}])
    timeout = body.get("timeout_seconds", 60)
    if not isinstance(timeout, int) or not 1 <= timeout <= 600:
        raise ApiError(422, "invalid", "timeout_seconds is 1 to 600",
                       [{"path": "/timeout_seconds", "message": "out of range"}])
    run = await _engine(db, workspace_id, deployment_id, principal, serving=True)
    run.tainted = True
    await db.commit()
    node = await db.get(Node, run.node_id)
    driver = get_driver(node.driver or "ssh_docker", cluster_id=node.cluster_id)
    handle = DeploymentHandle(
        driver=getattr(driver, "name", ""),
        container_name=run.container_name or f"autotune-run-{run.id}",
        machine=MachineInfo.of(node), endpoint_url=run.endpoint_url or "",
    )
    try:
        code, output = await anyio.to_thread.run_sync(driver.exec_in, handle, line, timeout)
    except NotImplementedError as exc:
        raise ApiError(422, "not_supported", str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - the cluster's or the ssh's reason
        raise ApiError(502, "upstream_failed", f"exec failed: {exc}") from exc
    return {"exit_code": code, "stdout": output[-65536:], "stderr": ""}


@router.get("/workspaces/{workspace_id}/deployments/{deployment_id}/metrics",
            response_class=PlainTextResponse,
            summary="The engine's own metrics endpoint, passed through")
async def deployment_metrics(workspace_id: int, deployment_id: str,
                             db: AsyncSession = Depends(get_async_session),
                             principal: Principal = Depends(get_principal)):
    run = await _engine(db, workspace_id, deployment_id, principal, serving=True)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            answer = await client.get(run.endpoint_url.rstrip("/") + "/metrics")
    except httpx.HTTPError as exc:
        raise ApiError(502, "upstream_failed", f"the engine did not answer: {exc}") from exc
    if answer.status_code != 200:
        raise ApiError(502, "upstream_failed",
                       f"the engine answered {answer.status_code} on /metrics")
    return answer.text


# -- insights ------------------------------------------------------------------------------


@router.get("/workspaces/{workspace_id}/insights/noise", summary="How noisy the measurement is")
async def workspace_noise(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    return await db.run_sync(
        lambda s: insights.noise(s, _visible(s, workspace_id, principal)))


@router.get("/workspaces/{workspace_id}/insights/directions",
            summary="The image's flags grouped by what they change, and which were tried")
async def workspace_directions(workspace_id: int, image: str | None = None,
                               db: AsyncSession = Depends(get_async_session),
                               principal: Principal = Depends(get_principal)):
    try:
        return await db.run_sync(
            lambda s: insights.directions(s, _with_target(s, workspace_id, principal), image))
    except core.WorkspaceRefused as exc:
        raise _refused(exc) from exc


@router.put("/workspaces/{workspace_id}/insights/directions",
            summary="Agent: classify the image's flags the rules do not know")
async def classify_directions(workspace_id: int, body: dict[str, Any] = Body(...),
                              db: AsyncSession = Depends(get_async_session),
                              principal: Principal = Depends(get_principal)):
    answers = body.get("directions")
    if not isinstance(answers, dict) or not all(isinstance(v, str) for v in answers.values()):
        raise ApiError(422, "invalid", "directions is {flag: direction}",
                       [{"path": "/directions", "message": "expected an object of strings"}])

    def _save(session: Session) -> dict[str, Any]:
        ws = _with_target(session, workspace_id, principal)
        image = body.get("image") or insights.image_of(
            session.get(ConfigRecord, int(ws.search["start"])))
        try:
            saved = insights.save_directions(session, image, answers, ws)
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc
        except ValueError as exc:
            raise ApiError(422, "invalid", str(exc),
                           [{"path": "/directions", "message": "not accepted"}]) from exc
        return {"image": image, "saved": saved}

    out = await db.run_sync(_save)
    await db.commit()
    return out


@router.get("/workspaces/{workspace_id}/vitals",
            summary="Each measurement's vitals and flags, and each config against the start")
async def workspace_vitals(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    return await db.run_sync(
        lambda s: vitals.workspace_vitals(s, _visible(s, workspace_id, principal)))


# -- the message thread, events, summary ------------------------------------------------------


def _thread_position(after: str | None, cursor: str | None) -> int:
    # Older API docs advertised cursor for both feeds. Never silently restart
    # a poll at page one or skip messages when the two positions disagree.
    if after and cursor and int(after) != int(cursor):
        raise ApiError(422, "invalid", "send a single position for this feed",
                       [{"path": "/cursor", "message": "cursor and after must agree"}])
    return int(after or cursor or 0)


@router.get("/workspaces/{workspace_id}/messages", summary="The message thread, oldest first")
async def list_messages(workspace_id: int, open: bool = False, after: PageCursor = None,
                        limit: int = Query(100, ge=1, le=500),
                        cursor: PageCursor = None,
                        db: AsyncSession = Depends(get_async_session),
                        principal: Principal = Depends(get_principal)):
    after_id = _thread_position(after, cursor)

    def _list(session: Session) -> dict[str, Any]:
        _visible(session, workspace_id, principal)
        query = select(WorkspaceMessage).where(WorkspaceMessage.workspace_id == workspace_id,
                                               WorkspaceMessage.id > after_id)
        if open:
            query = query.where(WorkspaceMessage.status == "open")
        rows = session.scalars(query.order_by(WorkspaceMessage.id).limit(limit + 1)).all()
        items = [core.message_out(m) for m in rows[:limit]]
        return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}

    return await db.run_sync(_list)


@router.post("/workspaces/{workspace_id}/messages", status_code=201, summary="Add a message")
async def post_message(workspace_id: int, body: dict[str, Any] = Body(...),
                       idempotency_key: IdempotencyKey = None,
                       db: AsyncSession = Depends(get_async_session),
                       principal: Principal = Depends(get_principal)):
    def _post(session: Session) -> int:
        # Serialize the retry lookup and the open -> answered transition. Two
        # browser tabs can answer at once, or a client can retry before commit.
        ws = _visible(session, workspace_id, principal, for_update=True)
        author = "agent" if principal.is_agent else principal.actor
        if idempotency_key:
            again = session.scalars(select(WorkspaceMessage).where(
                WorkspaceMessage.workspace_id == ws.id, WorkspaceMessage.author == author,
                WorkspaceMessage.to == ("user" if principal.is_agent else "agent"),
                WorkspaceMessage.idempotency_key == idempotency_key)).first()
            if again is not None:
                if not core.same_message(again, body):
                    raise ApiError(409, "state_conflict",
                                   "this idempotency key already identifies a different message")
                return again.id
        try:
            row = core.post_message(session, ws, author=author, from_agent=principal.is_agent,
                                    body=body)
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc
        row.idempotency_key = idempotency_key
        return row.id

    message_id = await db.run_sync(_post)
    await db.commit()
    return await db.run_sync(lambda s: core.message_out(s.get(WorkspaceMessage, message_id)))


def _event_out(e: Event) -> dict[str, Any]:
    head, _, rest = e.kind.partition("_")
    if e.job_id is not None and head != "workspace":
        subject = {"type": "job", "id": str(e.job_id)}
    else:
        subject = {"type": "workspace", "id": str(e.workspace_id or "")}
    return {"id": str(e.id), "at": e.ts.isoformat() if e.ts else None,
            "kind": f"{head}.{rest}" if rest else head, "subject": subject,
            "actor": e.actor, "data": dict(e.payload or {})}


@router.get("/workspaces/{workspace_id}/events",
            summary="Everything that happens on the workspace, in order")
async def workspace_events(workspace_id: int, after: PageCursor = None,
                           kind: str | None = None, limit: int = Query(200, ge=1, le=1000),
                           cursor: PageCursor = None,
                           db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    after_id = _thread_position(after, cursor)

    def _list(session: Session) -> dict[str, Any]:
        _visible(session, workspace_id, principal)
        jobs = select(Job.id).where(Job.workspace_id == workspace_id)
        query = select(Event).where(
            or_(Event.workspace_id == workspace_id, Event.job_id.in_(jobs)),
            Event.id > after_id,
        )
        if kind:
            query = query.where(Event.kind == kind.replace(".", "_", 1))
        rows = session.scalars(query.order_by(Event.id).limit(limit + 1)).all()
        items = [_event_out(e) for e in rows[:limit]]
        if principal.managed:
            for item in items:
                if item.pop("actor") != "agent":
                    item["data"] = {k: v for k, v in item["data"].items()
                                    if k in ("status", "reason", "deadline", "result")}
        return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}

    return await db.run_sync(_list)


@router.get("/workspaces/{workspace_id}/report", response_class=PlainTextResponse,
            summary="The run as one Markdown page")
async def workspace_report(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    from app.workspaces import report

    def _read(session: Session) -> str:
        ws = _visible(session, workspace_id, principal)
        if ws.target_id is None:
            raise ApiError(409, "state_conflict", "a draft has no run to report yet")
        return report.markdown(session, ws)

    return PlainTextResponse(await db.run_sync(_read), media_type="text/markdown")


@router.get("/workspaces/{workspace_id}/summary", summary="Where the run stands, or how it ended")
async def workspace_summary(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):
    return await db.run_sync(
        lambda s: core.summary(s, _visible(s, workspace_id, principal)))


@router.post("/workspaces/{workspace_id}/agent/events", status_code=201, tags=["Agent hosting"],
             summary="Agent: one of its own events")
async def post_agent_event(workspace_id: int, body: dict[str, Any] = Body(...),
                           db: AsyncSession = Depends(get_async_session),
                           principal: Principal = Depends(get_principal)):
    _agent_only(principal, workspace_id)

    def _post(session: Session) -> int:
        ws = _visible(session, workspace_id, principal)
        data = body.get("data") or {}
        if principal.managed:
            if len(json.dumps(body).encode()) > 32768 or not re.fullmatch(
                r"agent\.[a-zA-Z0-9_.-]{1,54}", str(body.get("kind") or "")
            ) or (isinstance(data, dict) and {"workspace", "text"} & data.keys()):
                raise ApiError(422, "invalid", "invalid or oversized agent event")
            session.scalar(select(Workspace.id).where(Workspace.id == ws.id).with_for_update())
            recent = session.scalar(select(func.count(Event.id)).where(
                Event.workspace_id == ws.id, Event.actor == "agent",
                Event.ts >= core.now() - timedelta(minutes=1),
            ))
            if recent >= 60:
                raise ApiError(429, "quota_exceeded", "agent event rate exceeded")
        if not isinstance(data, dict):
            raise ApiError(422, "invalid", "data is an object",
                           [{"path": "/data", "message": "expected an object"}])
        try:
            return core.agent_event(session, ws, str(body.get("kind") or ""),
                                    str(body.get("text") or ""), data).id
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc

    event_id = await db.run_sync(_post)
    await db.commit()
    return await db.run_sync(lambda s: _event_out(s.get(Event, event_id)))


@router.get("/workspaces/{workspace_id}/compare",
            summary="Finished measurements side by side, changes against the first")
async def compare_jobs(workspace_id: int, jobs: str = Query(..., max_length=200),
                       metrics: str = "", db: AsyncSession = Depends(get_async_session),
                       principal: Principal = Depends(get_principal)):
    ids = [int(x) for x in jobs.split(",") if x.strip().isdigit()]

    def _compare(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        try:
            return insights.compare(session, ws, ids, metrics)
        except ValueError as exc:
            raise ApiError(422, "invalid", str(exc),
                           [{"path": "/jobs", "message": str(exc)}]) from exc
        except LookupError as exc:
            raise ApiError(404, "not_found", str(exc)) from exc

    return await db.run_sync(_compare)


@router.get("/workspaces/{workspace_id}/model",
            summary="The model's own config and the facts read from it")
async def workspace_model(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    return await db.run_sync(
        lambda s: core.model_facts(s, _visible(s, workspace_id, principal)))


# -- agent hosting ----------------------------------------------------------------------------


def _admin(principal: Principal) -> None:
    _person(principal)
    if principal.user.role != UserRole.ADMIN.value:
        raise ApiError(403, "forbidden", "admins set up agent hosting")


@router.get("/agents/hosting", tags=["Agent hosting"], summary="Where hosted agents run")
async def get_hosting(db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    _admin(principal)
    return await db.run_sync(lambda s: hosting.settings(s) or None)


@router.put("/agents/hosting", tags=["Agent hosting"], summary="Set where hosted agents run")
async def put_hosting(body: dict[str, Any] = Body(...),
                      db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    """The cluster (by id) and namespace the agents' pods run in, their node
    selector and tolerations, the storage class of their volumes, the LLM
    endpoint they get by default, and the address they reach this platform
    at."""
    _admin(principal)

    def _put(session: Session) -> dict[str, Any]:
        try:
            return hosting.put_settings(session, body, principal.user.id)
        except hosting.HostingRefused as exc:
            raise ApiError(422, "invalid", str(exc)) from exc

    out = await db.run_sync(_put)
    await db.commit()
    return out


@router.get("/agents/{kind}", tags=["Agent hosting"], summary="List versions of an agent kind")
async def get_agent_kind_versions(
    kind: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    rows = (
        await db.execute(
            select(AgentKindRow)
            .where(AgentKindRow.kind == kind)
            .order_by(AgentKindRow.id.desc())
        )
    ).scalars().all()
    if not rows:
        raise ApiError(404, "not_found", f"no agent kind {kind!r}")
    return {"items": [_kind_out(r) for r in rows]}


@router.get(
    "/agents/{kind}/{version}", tags=["Agent hosting"], summary="Inspect one agent kind version"
)
async def get_agent_kind_version(
    kind: str,
    version: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    row = (
        await db.execute(
            select(AgentKindRow).where(
                AgentKindRow.kind == kind, AgentKindRow.version == version
            )
        )
    ).scalars().first()
    if row is None:
        raise ApiError(404, "not_found", f"no agent kind {kind!r} version {version!r}")
    return _kind_out(row)


@router.patch(
    "/agents/{kind}/{version}",
    tags=["Agent hosting"],
    summary="Update description or archive status of an agent kind version",
)
@contestant_access
async def patch_agent_kind_version(
    kind: str,
    version: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    _person(principal)
    row = (
        await db.execute(
            select(AgentKindRow).where(
                AgentKindRow.kind == kind, AgentKindRow.version == version
            ).with_for_update()
        )
    ).scalars().first()
    if row is None:
        raise ApiError(404, "not_found", f"no agent kind {kind!r} version {version!r}")
    is_admin = principal.user.role == UserRole.ADMIN.value
    if not is_admin and (row.owner_id is None or row.owner_id != principal.user.id):
        raise ApiError(403, "forbidden", "only the agent owner or an admin may edit this version")
    default = await db.run_sync(_default_agent)
    is_default = default and (kind, version) == (default["kind"], default["version"])
    if "description" in body and body["description"] is not None:
        row.description = str(body["description"])
        if is_default:
            try:
                portable.export_agent(row)
            except ValueError as exc:
                raise ApiError(422, "invalid", str(exc)) from exc
    if "status" in body and body["status"] is not None:
        st = str(body["status"]).strip()
        if st not in ("active", "archived"):
            raise ApiError(
                422,
                "invalid",
                "status must be active or archived",
                [{"path": "/status", "message": "expected active|archived"}],
            )
        if st == "archived" and is_default:
            raise ApiError(409, "conflict", "change or clear the site default before archiving")
        row.status = st
    await db.commit()
    await db.refresh(row)
    return _kind_out(row)


@router.post("/workspaces/{workspace_id}/agent/restart", status_code=202,
             tags=["Agent hosting"], summary="Restart a hosted agent's pod on its volume")
async def restart_agent(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                        principal: Principal = Depends(get_principal)):
    _owner_only(principal)

    def _restart(session: Session) -> None:
        ws = _visible(session, workspace_id, principal, for_update=True)
        try:
            hosting.restart(session, ws)
        except hosting.HostingRefused as exc:
            raise ApiError(409, "state_conflict", str(exc)) from exc
        core._event(session, ws, "agent_restart_requested", actor=principal.actor)

    await db.run_sync(_restart)
    await db.commit()
    item = await db.run_sync(lambda s: core.out(s, s.get(Workspace, workspace_id)))
    return _workspace_view(item, principal)


@router.get("/workspaces/{workspace_id}/agent/logs", response_class=PlainTextResponse,
            tags=["Agent hosting"], summary="A hosted agent's own log")
async def agent_logs(workspace_id: int, tail: int = Query(200, ge=1, le=5000),
                     db: AsyncSession = Depends(get_async_session),
                     principal: Principal = Depends(get_principal)):
    _owner_only(principal)

    def _read(session: Session) -> str:
        ws = _visible(session, workspace_id, principal)
        if (ws.agent or {}).get("hosting") != "hosted":
            raise ApiError(422, "not_supported", "an external agent keeps its own log")
        return hosting.logs(session, ws, tail)

    return await db.run_sync(_read)


# -- workspace artifacts ----------------------------------------------------------


@router.get("/workspaces/{workspace_id}/artifacts",
            summary="Files published by the workspace's agent")
async def list_artifacts(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    def _list(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        return {"items": artifacts.list_for(session, ws)}

    return await db.run_sync(_list)


@router.get("/workspaces/{workspace_id}/artifacts/{name:path}",
            summary="One file published by the workspace's agent")
async def get_artifact(workspace_id: int, name: str,
                       if_none_match: str | None = Header(None, alias="If-None-Match"),
                       db: AsyncSession = Depends(get_async_session),
                       principal: Principal = Depends(get_principal)):
    def _read(session: Session) -> tuple[dict[str, Any], bytes] | None:
        ws = _visible(session, workspace_id, principal)
        try:
            return artifacts.get(session, ws, name)
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc

    found = await db.run_sync(_read)
    if found is None:
        raise ApiError(404, "not_found", f"artifact {name!r} not found")
    meta, raw = found
    etag = f'"{meta["sha256"]}"'
    headers = {
        "ETag": etag,
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
    }
    base_ct = meta["content_type"].split(";", 1)[0].strip().lower()
    if base_ct in ("text/html", "image/svg+xml"):
        headers["Content-Security-Policy"] = "sandbox allow-scripts"
    if if_none_match and if_none_match.strip() in (etag, f"W/{etag}"):
        return Response(status_code=304, headers=headers)
    return Response(content=raw, media_type=meta["content_type"], headers=headers)


@router.put("/workspaces/{workspace_id}/artifacts/{name:path}",
            tags=["Agent hosting"], summary="Agent: publish or replace an artifact")
async def put_artifact(workspace_id: int, name: str, request: Request,
                       db: AsyncSession = Depends(get_async_session),
                       principal: Principal = Depends(get_principal)):
    _agent_only(principal, workspace_id)
    raw = bytearray()
    try:
        async for chunk in request.stream():
            artifacts.check_size(len(raw) + len(chunk))
            raw.extend(chunk)
    except core.WorkspaceRefused as exc:
        raise _refused(exc) from exc
    content_type = request.headers.get("content-type", "application/octet-stream")

    def _put(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        try:
            return artifacts.put(session, ws, name, bytes(raw), content_type)
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc

    meta = await db.run_sync(_put)
    await db.commit()
    return meta
