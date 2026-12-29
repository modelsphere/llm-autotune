"""Track templates, stored in the database and edited from the Hub's
Templates tab.

A template is an LLMBench benchmark export YAML. Every template is a row of
`baseline_track_templates`, seeded once from the deprecated
`track_templates/` files (migration hub_005). A track reads its template by
name when its benchmark is created or replaced, so a save changes what the
NEXT benchmark is made from and never touches an existing one.

Reading is any signed-in principal (the new-track form lists templates).
Saving, flagging and deleting are admin work.
"""

from __future__ import annotations

from typing import Any

import anyio
from app.plugin_api import (
    Principal,
    User,
    get_async_session,
    get_principal,
    require_admin_principal,
)
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub.benchmark_binding import BenchmarkBinder
from autotune_hub.models import BaselineTrack, TrackTemplate
from autotune_hub.schemas import (
    TrackTemplateCheck,
    TrackTemplateDetail,
    TrackTemplateFlags,
    TrackTemplateIn,
    TrackTemplateOut,
)
from autotune_hub.templates import (
    TemplateError,
    check_name,
    check_template,
    list_templates,
    parse_template,
    summarize_doc,
)

router = APIRouter(prefix="/baseline-hub", tags=["baseline hub templates"])


async def saved_templates(session: AsyncSession) -> dict[str, str]:
    """{name: yaml} of every template — what `autotune_hub.templates`
    resolves a name against."""
    rows = (await session.execute(select(TrackTemplate.name, TrackTemplate.yaml))).all()
    return {name: text for name, text in rows}


async def default_template(session: AsyncSession) -> str:
    """The template a track is created from when it names none; "" if no
    template is marked default."""
    return (await session.execute(
        select(TrackTemplate.name).where(TrackTemplate.is_default.is_(True))
        .order_by(TrackTemplate.name).limit(1)
    )).scalar_one_or_none() or ""


async def _rows(session: AsyncSession) -> list[dict[str, Any]]:
    return [
        {"name": r.name, "yaml": r.yaml, "listed": r.listed, "is_default": r.is_default}
        for r in (await session.execute(select(TrackTemplate))).scalars()
    ]


def _unknown_params(doc: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(unknown, unchecked): params LLMBench's live module schema does not
    have, and modules it would not describe. LLMBench's params models ignore
    names they do not know, so a typo would import with a 200 and then change
    nothing — the reason this is worth a round trip per module. Runs in a
    worker thread (the binder is synchronous HTTP)."""
    binder = BenchmarkBinder()
    accepted_by: dict[str, set[str] | None] = {}
    unknown: list[str] = []
    unchecked: list[str] = []
    for mod in doc.get("modules", []):
        name = str(mod.get("module_name") or "")
        if name not in accepted_by:
            accepted_by[name] = binder.module_param_names(name)
            if accepted_by[name] is None:
                unchecked.append(name)
        accepted = accepted_by[name]
        if accepted is None:
            continue
        for param in mod.get("params") or {}:
            if param not in accepted:
                unknown.append(f"{name}.{param}")
    return unknown, unchecked


async def _check(text: str, name: str, *, strict: bool) -> TrackTemplateCheck:
    """Parse, summarize and check a template. `strict` (a save) turns params
    LLMBench does not know into the error; a preview lists them as warnings so
    the admin sees everything at once while typing."""
    try:
        doc = parse_template(text, name)
        check_template(doc)
    except TemplateError as exc:
        return TrackTemplateCheck(ok=False, error=str(exc))
    summary = TrackTemplateOut(**summarize_doc(name or "preview", doc))
    unknown, unchecked = await anyio.to_thread.run_sync(_unknown_params, doc)
    warnings = [
        f"LLMBench would not describe module {m!r}; its param names are not checked"
        for m in unchecked
    ]
    if unknown:
        message = (
            f"LLMBench has no param {', '.join(unknown)} — it would be dropped in "
            "silence rather than refused. Check the spelling, or update LLMBench first."
        )
        if strict:
            return TrackTemplateCheck(ok=False, error=message, warnings=warnings,
                                      template=summary)
        warnings.insert(0, message)
    return TrackTemplateCheck(ok=True, warnings=warnings, template=summary)


async def _used_by(session: AsyncSession, name: str) -> list[BaselineTrack]:
    return list((await session.execute(
        select(BaselineTrack).where(BaselineTrack.template == name).order_by(BaselineTrack.id)
    )).scalars())


def _name_or_422(name: str) -> str:
    try:
        return check_name(name)
    except TemplateError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


async def _row_or_404(session: AsyncSession, name: str) -> TrackTemplate:
    _name_or_422(name)
    row = await session.get(TrackTemplate, name)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no template {name!r}")
    return row


async def _detail(session: AsyncSession, row: TrackTemplate) -> TrackTemplateDetail:
    out = TrackTemplateDetail(
        name=row.name,
        yaml=row.yaml,
        listed=row.listed,
        default=row.is_default,
        updated_at=row.updated_at,
        used_by=[t.slug for t in await _used_by(session, row.name)],
    )
    if row.updated_by_user_id is not None:
        user = await session.get(User, row.updated_by_user_id)
        out.updated_by = user.username if user is not None else ""
    try:
        out.template = TrackTemplateOut(
            **summarize_doc(row.name, parse_template(row.yaml, row.name)),
            default=row.is_default, listed=row.listed,
        )
    except TemplateError as exc:
        out.error = str(exc)
    return out


async def _make_default(session: AsyncSession, name: str) -> None:
    """Exactly one default: setting it moves it."""
    await session.execute(
        update(TrackTemplate).where(TrackTemplate.name != name).values(is_default=False))


@router.get("/track-templates", response_model=list[TrackTemplateOut])
async def track_templates(
    all: bool = Query(False, description="include unlisted ones and ones that do not parse "
                                         "(the Templates tab)"),
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The benchmark templates a track can be created from, each an LLMBench
    export YAML."""
    return list_templates(await _rows(session), include_unlisted=all)


@router.post("/track-templates/check", response_model=TrackTemplateCheck)
async def check_track_template(
    body: TrackTemplateIn,
    name: str = Query("", description="the name it would be saved under"),
    _: Principal = Depends(require_admin_principal),
):
    """What a template would run, without saving it — the editor's live
    preview. Never an error status: the answer says what is wrong."""
    return await _check(body.yaml, name, strict=False)


@router.get("/track-templates/{name}", response_model=TrackTemplateDetail)
async def get_track_template(
    name: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """One template's YAML, with its summary and the tracks created from it."""
    return await _detail(session, await _row_or_404(session, name))


@router.put("/track-templates/{name}", response_model=TrackTemplateDetail)
async def save_track_template(
    name: str,
    body: TrackTemplateIn,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Save a template under `name` — a new name creates one. Refused when it
    does not parse, when no module takes the track's gate, or when LLMBench
    does not know one of its params. Benchmarks that already exist are not
    touched; the next one created from this name is. `listed` / `default`,
    when given, are set too (a new template is listed and not the default
    unless they say otherwise)."""
    _name_or_422(name)
    checked = await _check(body.yaml, name, strict=True)
    if not checked.ok:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, checked.error)
    row = await session.get(TrackTemplate, name)
    if row is None:
        row = TrackTemplate(name=name, listed=True, is_default=False)
        session.add(row)
    row.yaml = body.yaml
    row.updated_by_user_id = principal.user.id
    _apply_flags(row, TrackTemplateFlags(listed=body.listed, default=body.default))
    if row.is_default:
        await _make_default(session, name)
    await session.commit()
    await session.refresh(row)
    return await _detail(session, row)


def _apply_flags(row: TrackTemplate, flags: TrackTemplateFlags) -> None:
    listed = row.listed if flags.listed is None else flags.listed
    default = row.is_default if flags.default is None else flags.default
    if default and not listed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "the default template must be listed — the new-track form preselects it",
        )
    if row.is_default and flags.default is False:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "there is always one default template — make another one the default instead",
        )
    row.listed, row.is_default = listed, default


@router.patch("/track-templates/{name}", response_model=TrackTemplateDetail)
async def flag_track_template(
    name: str,
    body: TrackTemplateFlags,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Offer a template for new tracks or not, or make it the default."""
    row = await _row_or_404(session, name)
    _apply_flags(row, body)
    if row.is_default:
        await _make_default(session, name)
    await session.commit()
    await session.refresh(row)
    return await _detail(session, row)


@router.delete("/track-templates/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_track_template(
    name: str,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Delete a template. Refused for the default, and while a track that is
    not retired names it — replacing that track's benchmark would then have
    nothing to be made from. (Unlisting hides it from new tracks instead.)"""
    row = await _row_or_404(session, name)
    if row.is_default:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{name!r} is the default template; make another one the default first",
        )
    live = [t.slug for t in await _used_by(session, name) if t.status != "retired"]
    if live:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"template {name!r} is the template of track(s) {', '.join(live)}; "
            "retire them, unlist the template, or save over it instead",
        )
    await session.delete(row)
    await session.commit()
