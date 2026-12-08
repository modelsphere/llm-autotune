"""A Hub entry admitted to a machine holds it until its run is placed: the
machine queue counts the hold (the Hub's `reservations` hook) as a tenant, so
a policy session does not take the box in the gap.
"""

from datetime import UTC, datetime, timedelta

from app.control.orchestrator.supervisor import Supervisor
from app.db.models import (
    Campaign,
    CampaignStatus,
    Machine,
    MachineState,
    Policy,
    PolicySession,
    User,
)
from autotune_plugin_testing.fakes import NullDriver
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from autotune_hub.models import BaselineSubmission, BaselineSubmissionStatus
from tests.db import create_all


def _space(tp: int) -> dict:
    return {"base": {"tp": tp}, "grid": {"mem_fraction_static": [0.85, 0.9]}}


def _entrant(tp: int, *, share: bool = True) -> dict:
    """A campaign the way the competition API stamps it: a sharing entrant
    carries the cards its widest candidate needs."""
    return {"space": _space(tp), "share": share, "cards": tp if share else None}


def _stack(campaigns: list[dict], *, gpu_count: int = 8, ports: int = 4):
    engine = create_engine("sqlite://")
    create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    with factory() as s:
        s.add(User(id=1, username="u", password_hash="x"))
        s.add(Policy(id=1, owner_id=1, name="rs", image="policy:1", ports=ports))
        s.add(Machine(id=1, name="gpu-1", host="10.0.0.1", gpu_count=gpu_count,
                      state=MachineState.AVAILABLE.value))
        for i, spec in enumerate(campaigns):
            s.add(Campaign(
                id=100 + i, owner_id=1, name=f"c{i}", engine="sglang", image="img",
                model_path="/m", served_model_name="m", search_space=spec["space"],
                objective={"target_metric": "score_total"}, machine_names=["gpu-1"],
                status=CampaignStatus.ACTIVE.value, run_baseline_canary=False,
                window_start=now - timedelta(minutes=1), window_end=now + timedelta(hours=4),
                policy_id=1, policy_settings={
                    "max_contenders": 1, "approx_minutes_each": 5,
                    **({"cards": spec["cards"]} if spec.get("cards") else {}),
                },
                share_machine=spec.get("share", False), service_port=28200,
            ))
        s.commit()
    sup = Supervisor(session_factory=factory)
    sup.driver = NullDriver()
    sup.settings.public_api_url = "http://platform.test"
    return sup, factory


def _sessions(factory) -> dict[int, PolicySession]:
    with factory() as s:
        rows = s.scalars(select(PolicySession).order_by(PolicySession.id)).all()
        return {r.campaign_id: r for r in rows}


def _hold_nv1(factory, *, share: bool = False, cards: int = 8) -> None:
    """A Hub submission admitted to gpu-1 whose run is not placed yet."""
    with factory() as s:
        s.add(Campaign(
            id=900, owner_id=1, name="baseline #1", engine="sglang", image="img",
            model_path="/m", served_model_name="m", search_space={"base": {"tp": cards}},
            machine_names=["gpu-1"], status=CampaignStatus.ACTIVE.value,
            share_machine=share, run_baseline_canary=False,
        ))
        s.add(BaselineSubmission(
            id=1, name="b", served_model_name="m", model_path="/m", engine="sglang",
            image="img", engine_args={"tp": cards}, gpu_type="", gpu_count=cards,
            benchmark_slug="x", status=BaselineSubmissionStatus.RUNNING.value,
            campaign_id=900, machine_name="gpu-1", share_machine=share, created_by=1,
        ))
        s.commit()


def test_a_session_does_not_take_a_machine_held_for_a_submission():
    sup, factory = _stack([_entrant(1, share=False)])
    _hold_nv1(factory)
    for _ in range(2):
        sup.tick()
    assert _sessions(factory)[100].machine_id is None


def test_a_sharing_session_leaves_a_sharing_holds_cards_alone():
    sup, factory = _stack([_entrant(2)])
    _hold_nv1(factory, share=True, cards=7)
    for _ in range(2):
        sup.tick()
    # 8 cards, 7 held for the submission: one left, and the session needs two.
    assert _sessions(factory)[100].machine_id is None
