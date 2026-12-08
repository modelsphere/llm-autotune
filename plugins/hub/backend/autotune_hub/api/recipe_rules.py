"""The Hub's recipe rules, edited from its Recipe rules tab.

Reading is any signed-in principal: a submitter can see what a recipe is
checked against. Saving and deleting are admin work. A save takes effect on
the next entry and the next catalog export; nothing already entered or
measured is re-checked.
"""

from __future__ import annotations

from app.plugin_api import (
    Principal,
    User,
    get_async_session,
    get_principal,
    require_admin_principal,
)
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub.models import RecipeRule
from autotune_hub.recipe_rules import NAME_RE, Rule, RuleError, check_rule
from autotune_hub.schemas import RecipeRuleIn, RecipeRuleOut

router = APIRouter(prefix="/baseline-hub", tags=["baseline hub recipe rules"])


async def _out(session: AsyncSession, row: RecipeRule) -> RecipeRuleOut:
    out = RecipeRuleOut.model_validate(row)
    if row.updated_by_user_id is not None:
        user = await session.get(User, row.updated_by_user_id)
        out.updated_by = user.username if user is not None else ""
    return out


def _name_or_422(name: str) -> str:
    if not NAME_RE.match(name):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "a rule's name is lowercase letters, digits and dashes, up to 63 characters",
        )
    return name


@router.get("/recipe-rules", response_model=list[RecipeRuleOut])
async def recipe_rules(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Every rule a recipe entry and a catalog export are checked against,
    switched-off ones included."""
    rows = (await session.execute(select(RecipeRule).order_by(RecipeRule.name))).scalars()
    return [await _out(session, r) for r in rows]


@router.put("/recipe-rules/{name}", response_model=RecipeRuleOut)
async def save_recipe_rule(
    name: str,
    body: RecipeRuleIn,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Save a rule under `name`; a new name creates one. Refused when the
    path is not a dotted chart value path, or an equals rule has no single
    value to compare with."""
    _name_or_422(name)
    try:
        check_rule(Rule(name=name, path=body.path.strip(), match=body.match, value=body.value,
                        topologies=tuple(body.topologies), severity=body.severity,
                        reason=body.reason, enabled=body.enabled))
    except RuleError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    row = await session.get(RecipeRule, name)
    if row is None:
        row = RecipeRule(name=name)
        session.add(row)
    row.path = body.path.strip()
    row.match = body.match
    row.value = body.value if body.match == "equals" else None
    row.topologies = list(dict.fromkeys(body.topologies))
    row.severity = body.severity
    row.reason = body.reason.strip()
    row.enabled = body.enabled
    row.updated_by_user_id = principal.user.id
    await session.commit()
    await session.refresh(row)
    return await _out(session, row)


@router.delete("/recipe-rules/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_recipe_rule(
    name: str,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Delete a rule. (Switching it off keeps it for later instead.)"""
    row = await session.get(RecipeRule, _name_or_422(name))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no rule {name!r}")
    await session.delete(row)
    await session.commit()
