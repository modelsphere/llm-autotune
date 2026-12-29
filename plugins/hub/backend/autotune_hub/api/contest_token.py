"""Your saved contest API token: PUT/DELETE /api/auth/me/contest-token.

So Baseline Hub entries can be forwarded to the external contest platform
without retyping the token. Entirely opt-in, and it changes nothing on its
own: an entry is forwarded only when its TRACK names a contest board, and
under the token the entry carried at submit time — saving or clearing this
later never rewrites an entry already in flight.

The token is a credential the platform holds on the user's behalf, encrypted
at rest (it has to be replayed later, so it cannot be hashed), and reported
only as a yes/no. The name entries are published under is the platform's own
`contributor` (PUT /api/auth/me/contributor).
"""

from typing import Any

from app.plugin_api import (
    User,
    UserOut,
    encrypt_secret,
    get_async_session,
    get_current_user,
    record_event,
)
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub.models import ContestCredential

router = APIRouter(prefix="/auth/me/contest-token", tags=["auth"])


class ContestTokenSet(BaseModel):
    """Save (or replace) your own contest API token."""

    token: str = Field(min_length=1, max_length=512)

    _strip = field_validator("token", mode="before")(
        lambda v: v.strip() if isinstance(v, str) else v
    )


async def token_enc_of(session: AsyncSession, user_id: int) -> str:
    row = await session.get(ContestCredential, user_id)
    return row.token_enc if row is not None else ""


async def set_token_enc(session: AsyncSession, user_id: int, token_enc: str) -> None:
    row = await session.get(ContestCredential, user_id)
    if row is None:
        session.add(ContestCredential(user_id=user_id, token_enc=token_enc))
    else:
        row.token_enc = token_enc


async def _me(session: AsyncSession, user: User) -> dict[str, Any]:
    return UserOut.model_validate(user).model_dump() | {
        "has_contest_token": bool(await token_enc_of(session, user.id))
    }


@router.get("")
async def get_contest_token(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """You, with whether a contest token is saved for you."""
    return await _me(session, user)


@router.put("")
async def save_contest_token(
    body: ContestTokenSet,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    await set_token_enc(session, user.id, encrypt_secret(body.token))
    # The token is a secret; the event records that one was saved, not what.
    record_event(session, "contest_token_saved", plugin="hub", actor=user.username, payload={})
    await session.commit()
    return await _me(session, user)


@router.delete("")
async def clear_contest_token(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Forget the saved token. Entries already submitted keep theirs."""
    await set_token_enc(session, user.id, "")
    record_event(session, "contest_token_cleared", plugin="hub", actor=user.username, payload={})
    await session.commit()
    return await _me(session, user)
