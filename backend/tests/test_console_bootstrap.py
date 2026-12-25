"""Existing accounts keep their roles and only the deploy job sees raw keys."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core import apikeys
from app.db import bootstrap
from app.db.base import Base
from app.db.models import ApiKey, Event, SearchSpace, User


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.delenv("BOOTSTRAP_CONSOLE_USERNAME", raising=False)
    monkeypatch.delenv("BOOTSTRAP_CONSOLE_API_KEY", raising=False)
    monkeypatch.delenv("BOOTSTRAP_CONSOLE_REVOKE_KEY", raising=False)
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    with Session(db) as session:
        session.add_all([User(username=name, password_hash="unused", role=role)
                         for name, role in [("owner", "user"), ("other", "admin")]])
        session.commit()
    return db


def test_console_registration_is_optional_and_additive(engine, monkeypatch):
    bootstrap._seed_console_key(engine)
    with Session(engine) as session:
        assert session.query(ApiKey).count() == 0
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "owner")
    for _ in range(2):
        token, _, _ = apikeys.mint()
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token)
        bootstrap._seed_console_key(engine)
        bootstrap._seed_console_key(engine)
    with Session(engine) as session:
        assert session.query(ApiKey).count() == session.query(Event).count() == 2
        assert session.query(User).filter_by(username="owner").one().role == "user"
        key = session.query(ApiKey).filter_by(prefix=apikeys.split(token)).one()
        assert apikeys.matches(token, key.key_hash)
        assert key.owner.username == "owner"
        assert all(token not in str(event.payload) for event in session.query(Event))


def test_console_rejects_missing_owner_bad_keys_collisions_and_revocations(engine, monkeypatch):
    token, prefix, _ = apikeys.mint()
    for name, value in [("absent", token), ("owner", ""), ("owner", "atk_1234_short")]:
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", name)
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", value)
        with pytest.raises(ValueError):
            bootstrap._seed_console_key(engine)
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token)
    bootstrap._seed_console_key(engine)
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "other")
    with pytest.raises(ValueError):
        bootstrap._seed_console_key(engine)
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "owner")
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token + "x")
    with pytest.raises(ValueError):
        bootstrap._seed_console_key(engine)
    with Session(engine) as session:
        key = session.query(ApiKey).filter_by(prefix=prefix).one()
        key.revoked_at = datetime.now(UTC)
        session.commit()
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token)
    with pytest.raises(ValueError):
        bootstrap._seed_console_key(engine)
    with Session(engine) as session:
        assert session.query(User).count() == 2
        assert not session.query(ApiKey).one().active


def test_example_space_preserves_owner_and_edits(engine):
    bootstrap._seed_example_space(engine)
    with Session(engine) as session:
        space = session.query(SearchSpace).one()
        assert space.name == "sglang-smoke-v1" and space.engine == "sglang"
        assert space.candidate_count == 2
        space.grid = {"mem_fraction_static": [0.7]}
        space.owner_id = session.query(User).filter_by(username="owner").one().id
        session.commit()
    bootstrap._seed_example_space(engine)
    with Session(engine) as session:
        space = session.query(SearchSpace).one()
        assert space.candidate_count == 1
        assert session.get(User, space.owner_id).username == "owner"


def test_console_fresh_account(engine, monkeypatch):
    token, _, _ = apikeys.mint()
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_CREATE_USER", "true")
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "pocproxy")
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token)
    for _ in range(2):
        bootstrap._seed_console_key(engine)
    with Session(engine) as session:
        owner = session.query(User).filter_by(username="pocproxy").one()
        assert owner.role == "user" and session.query(ApiKey).one().owner_id == owner.id
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "other")
    with pytest.raises(ValueError, match="ordinary user"):
        bootstrap._seed_console_key(engine)


def test_console_rotation_targets_only_the_previous_seeded_key(engine, monkeypatch):
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "owner")
    old, spare, new = [apikeys.mint()[0] for _ in range(3)]
    for token in (old, spare, new):
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token)
        bootstrap._seed_console_key(engine)
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_REVOKE_KEY", old)
    for _ in range(2):
        bootstrap._seed_console_key(engine)
    with Session(engine) as session:
        active = {k.prefix for k in session.query(ApiKey) if k.active}
        assert active == {apikeys.split(spare), apikeys.split(new)}
        event = session.query(Event).filter_by(kind="api_key_revoked").one()
        assert event.payload["prefix"] == apikeys.split(old)
        assert old not in str(event.payload)


def test_rotation_rolls_back_on_mismatch(engine, monkeypatch):
    old, prefix, _ = apikeys.mint()
    new = apikeys.mint()[0]
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "owner")
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", old)
    bootstrap._seed_console_key(engine)
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", new)
    for user, previous in [("owner", new), ("other", old), ("owner", old + "x")]:
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", user)
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_REVOKE_KEY", previous)
        with pytest.raises(ValueError, match="different Console key"):
            bootstrap._seed_console_key(engine)
    with Session(engine) as session:
        key = session.query(ApiKey).one()
        assert key.prefix == prefix and key.active
        key.name = "personal"
        session.commit()
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_REVOKE_KEY", old)
    with pytest.raises(ValueError, match="different Console key"):
        bootstrap._seed_console_key(engine)
