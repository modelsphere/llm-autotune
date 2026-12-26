"""RunNode: the per-machine binding a run became when multi-node arrived.

Two things are being protected here:

  * the invariant that every run has a rank-0 node, kept by a mapper event so
    the API, the worker, the baseline canary, policy launches and test doubles
    cannot each forget it differently;
  * the time-scoped grouping contract — a node group is a named topology, NOT a
    reservation. Members stay usable for single-node work, and a machine is
    taken only while a gang is actually deployed on it.
"""

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.control.orchestrator.supervisor import Supervisor
from app.control.run_nodes import node_hosts_live_gang, nodes_of
from app.db.base import Base
from app.db.models import (
    Campaign,
    CampaignStatus,
    Candidate,
    Node,
    NodeState,
    Run,
    RunNode,
    RunStatus,
    User,
)
from tests.fakes import NullDriver, StubEvaluator
from tests.resources import resource_pool


def _db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def _seed(factory, *, pinned: list[str]) -> None:
    with factory() as session:
        session.add(User(id=1, username="u", password_hash="x"))
        pool = resource_pool()
        for node_id, name in ((1, "gpu-01"), (2, "gpu-02")):
            session.add(
                Node(pool=pool,
                    id=node_id, name=name, host=f"10.0.0.{node_id}",
                    state=NodeState.AVAILABLE.value, gpu_count=8,
                )
            )
        session.flush()
        from app.control.orchestrator import jobs as job_book
        from app.control.recipe.legacy import from_fields
        from app.ledger import configs as ledger_configs

        recipe = from_fields(engine="sglang", image="img", served_model_name="m",
                             engine_args={"tp_size": 2})
        config = ledger_configs.record(session, recipe, {}, model="m", origin_kind="recipe")
        job_book.create_job(
            session, config=config, benchmark_slug="bench",
            pool_id=pool.id, node_ids=[int(name[-1]) for name in pinned],
            model_path="/models/m", actor="u", origin_kind="api", share_machine=True,
        )
        # An old campaign carries the gang run: its run is what occupies the
        # machines.
        session.add(
            Campaign(
                id=2, owner_id=1, name="gang-owner", engine="sglang", image="img",
                model_path="/models/m", served_model_name="m",
                search_space={}, status=CampaignStatus.DRAFT.value,
            )
        )
        session.commit()


def _gang(factory, *, status: str = RunStatus.BENCHING.value) -> int:
    """A live two-node run: rank 0 on gpu-01, rank 1 on gpu-02.

    Built by hand because the driver cannot launch a gang yet — this is the
    data shape step 4 will produce, and the scheduler's grouping rules already
    have to read it correctly.
    """
    with factory() as session:
        candidate = Candidate(
            campaign_id=2, config={"tp_size": 8}, config_hash="gang", status="exhausted"
        )
        session.add(candidate)
        session.flush()
        run = Run(
            campaign_id=2, candidate_id=candidate.id, node_id=1,
            gpu_indices=[0, 1, 2, 3], service_port=28200, status=status,
            gang_name="pair",
        )
        session.add(run)
        session.flush()
        # The mapper event wrote rank 0; a gang's worker is rank 1 on machine 2.
        session.add(
            RunNode(
                run_id=run.id, node_id=2, rank=1, is_master=False,
                gpu_indices=[0, 1, 2, 3], container_name=f"autotune-run-{run.id}-r1",
                status=status,
            )
        )
        session.commit()
        return run.id


def _supervisor(factory) -> Supervisor:
    supervisor = Supervisor(
        session_factory=factory, driver_name="ssh_docker",
        health_evaluator=StubEvaluator(), bench_evaluator=StubEvaluator(),
    )
    supervisor.driver = NullDriver()
    return supervisor


# -- the model invariant ------------------------------------------------------


def test_every_run_gets_a_rank0_master_node():
    factory = _db()
    _seed(factory, pinned=[])
    with factory() as session:
        candidate = Candidate(campaign_id=1, config={"tp_size": 2}, config_hash="a", status="valid")
        session.add(candidate)
        session.flush()
        run = Run(
            campaign_id=1, candidate_id=candidate.id, node_id=1,
            gpu_indices=[4, 5], service_port=28300, status=RunStatus.PENDING.value,
        )
        session.add(run)
        session.commit()
        run_id = run.id

    with factory() as session:
        nodes = nodes_of(session, run_id)
        assert len(nodes) == 1
        node = nodes[0]
        assert (node.rank, node.is_master) == (0, True)
        assert node.node_id == 1
        assert node.gpu_indices == [4, 5]
        assert node.service_port == 28300
        assert node.status == RunStatus.PENDING.value


def test_the_master_node_follows_the_run_after_launch():
    """container_name and endpoint_url are only known after the row exists and
    the driver has run; the node must not keep the empty values it was born
    with."""
    factory = _db()
    _seed(factory, pinned=[])
    with factory() as session:
        candidate = Candidate(campaign_id=1, config={"tp_size": 2}, config_hash="b", status="valid")
        session.add(candidate)
        session.flush()
        run = Run(campaign_id=1, candidate_id=candidate.id, node_id=1, gpu_indices=[0, 1])
        session.add(run)
        session.flush()
        run.container_name = f"autotune-run-{run.id}"
        run.endpoint_url = "http://10.0.0.1:28200"
        run.launch_command = "docker run ..."
        run.status = RunStatus.LAUNCHING.value
        session.commit()
        run_id = run.id

    with factory() as session:
        node = nodes_of(session, run_id)[0]
        assert node.container_name == f"autotune-run-{run_id}"
        assert node.endpoint_url == "http://10.0.0.1:28200"
        assert node.launch_command == "docker run ..."
        assert node.status == RunStatus.LAUNCHING.value


# -- the grouping contract ----------------------------------------------------


def test_a_single_node_run_is_not_a_gang():
    factory = _db()
    _seed(factory, pinned=[])
    with factory() as session:
        candidate = Candidate(campaign_id=1, config={"tp_size": 2}, config_hash="c", status="valid")
        session.add(candidate)
        session.flush()
        session.add(
            Run(campaign_id=1, candidate_id=candidate.id, node_id=1, gpu_indices=[0, 1])
        )
        session.commit()
    with factory() as session:
        assert node_hosts_live_gang(session, 1) is False


def test_a_live_gang_occupies_every_member_and_a_finished_one_does_not():
    factory = _db()
    _seed(factory, pinned=[])
    _gang(factory)

    with factory() as session:
        # Both the master's machine and the worker's are occupied by the gang.
        assert node_hosts_live_gang(session, 1) is True
        assert node_hosts_live_gang(session, 2) is True

    with factory() as session:
        run = session.get(Run, 1)
        run.status = RunStatus.SUCCEEDED.value
        session.commit()

    with factory() as session:
        # Different time window, same machines: grouping does not reserve them.
        assert node_hosts_live_gang(session, 1) is False
        assert node_hosts_live_gang(session, 2) is False


def test_a_member_of_a_live_gang_takes_no_single_node_work():
    factory = _db()
    _seed(factory, pinned=["gpu-02"])  # the job wants the WORKER machine
    _gang(factory)
    supervisor = _supervisor(factory)

    supervisor.tick()
    with factory() as session:
        placed = session.scalars(select(Run).where(Run.job_id == 1)).all()
        assert placed == [], "nothing may be placed on a machine a gang is using"


def test_a_member_is_an_ordinary_machine_when_no_gang_is_live():
    """The requirement, in one test: grouping two boxes does not stop either
    from running single-node work — it only stops the two from overlapping."""
    factory = _db()
    _seed(factory, pinned=["gpu-02"])
    run_id = _gang(factory, status=RunStatus.SUCCEEDED.value)
    supervisor = _supervisor(factory)

    supervisor.tick()
    with factory() as session:
        placed = session.scalars(
            select(Run).where(Run.job_id == 1, Run.id != run_id)
        ).all()
        assert len(placed) == 1
        assert placed[0].node_id == 2  # the member the job named


def test_benching_a_gang_is_still_live():
    """A gang mid-benchmark is occupying its machines, not parked."""
    factory = _db()
    _seed(factory, pinned=[])
    _gang(factory, status=RunStatus.BENCHING.value)
    with factory() as session:
        assert node_hosts_live_gang(session, 2) is True
