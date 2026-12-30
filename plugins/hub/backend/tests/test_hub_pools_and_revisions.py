"""Tests for Milestone 2 Hub enablers: unified machine pools on Tracks and
deterministic Track revision snapshots + diff classification."""

from __future__ import annotations

from app.control.pools import move_node_to_pool
from app.db.models import Cluster, Node, NodeState, Pool
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from autotune_hub.models import BaselineTrack, BaselineTrackStatus
from autotune_hub.public import (
    classify_track_diff,
    track_nodes,
    track_revision_id,
    track_snapshot,
)


def _make_session():
    from app.db.base import Base

    from autotune_hub.models import HubBase

    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    HubBase.metadata.create_all(eng)
    return sessionmaker(eng, expire_on_commit=False)()


def test_track_unified_pool_and_node_pin_resolution_and_live_move():
    s = _make_session()
    cl = Cluster(name="ssh-lab", driver="ssh_docker")
    s.add(cl)
    s.flush()
    pool_a = Pool(name="hub-h100", cluster_id=cl.id, gpu_type="H100")
    pool_b = Pool(name="spare-h100", cluster_id=cl.id, gpu_type="H100")
    s.add_all([pool_a, pool_b])
    s.flush()
    n1 = Node(name="h100-1", pool_id=pool_a.id, host="10.0.0.1", gpu_count=8,
              state=NodeState.AVAILABLE.value)
    n2 = Node(name="h100-2", pool_id=pool_a.id, host="10.0.0.2", gpu_count=8,
              state=NodeState.AVAILABLE.value)
    n3 = Node(name="h100-3", pool_id=pool_b.id, host="10.0.0.3", gpu_count=8,
              state=NodeState.AVAILABLE.value)
    s.add_all([n1, n2, n3])
    s.flush()

    track = BaselineTrack(
        slug="qwen-h100",
        name="Qwen on H100",
        status=BaselineTrackStatus.OPEN.value,
        model_name="Qwen/Qwen2.5-7B",
        served_model_name="qwen",
        model_path="/models/qwen",
        gpu_type="H100",
        pool_id=pool_a.id,
        images=[{"engine": "sglang", "image": "sglang:v1"}],
    )
    s.add(track)
    s.flush()

    assert [n.name for n in track_nodes(s, track)] == ["h100-1", "h100-2"]

    # Live move h100-1 out of pool_a -> track immediately sees only h100-2
    move_node_to_pool(s, n1, pool_b)
    assert [n.name for n in track_nodes(s, track)] == ["h100-2"]

    # Move h100-1 back and pin strictly to h100-1 inside pool_a
    move_node_to_pool(s, n1, pool_a)
    track.pinned_node_ids = [n1.id]
    assert [n.name for n in track_nodes(s, track)] == ["h100-1"]

    # Unpinned fallback (clear pool + pinned_node_ids) -> sees all 3 H100s
    track.pool_id = None
    track.pinned_node_ids = []
    assert [n.name for n in track_nodes(s, track)] == ["h100-1", "h100-2", "h100-3"]


def test_track_revision_diff_classifier_all_three_classes():
    base_track = BaselineTrack(
        slug="qwen-h100",
        name="Qwen on H100",
        status=BaselineTrackStatus.OPEN.value,
        model_name="Qwen/Qwen2.5-7B",
        served_model_name="qwen",
        model_path="/models/qwen",
        precision="fp8",
        gpu_type="H100",
        benchmark_slug="bh-qwen-h100",
        benchmark_config_hash="hash_v1",
        benchmark_config_hashes=[],
        ranking_metric="perf_guidellm_sweep.total_tpm_card_norm",
        slo={"ttft_ms": 500, "ttft_percentile": "p50", "min_request_output_tps": 20},
        quality_floors={"gpqa.accuracy": 0.60},
        images=[{"engine": "sglang", "image": "sglang:v1"}],
        reference={"measurement_id": 10},
    )
    snap1 = track_snapshot(base_track, reference_objective_value=1000.0)
    rev1 = track_revision_id(snap1)
    assert len(rev1) == 16

    # 1. Metadata / additive image change -> "metadata"
    base_track.images = [
        {"engine": "sglang", "image": "sglang:v1"},
        {"engine": "sglang", "image": "sglang:v2"},
    ]
    snap_meta = track_snapshot(base_track, reference_objective_value=1000.0)
    diff_meta = classify_track_diff(snap1, snap_meta)
    assert diff_meta.impact == "metadata" and not diff_meta.fresh_measurement

    # 2. Compatible hash + quality floor change -> "rejudge"
    base_track.benchmark_config_hashes = ["hash_v1"]
    base_track.benchmark_config_hash = "hash_v2"
    base_track.quality_floors = {"gpqa.accuracy": 0.62}
    snap_rejudge = track_snapshot(base_track, reference_objective_value=1000.0)
    diff_rejudge = classify_track_diff(snap1, snap_rejudge)
    assert diff_rejudge.impact == "rejudge" and not diff_rejudge.fresh_measurement
    assert track_revision_id(snap_rejudge) != rev1

    # 3. SLO gate change -> "breaking"
    base_track.slo = {"ttft_ms": 300, "ttft_percentile": "p50", "min_request_output_tps": 20}
    snap_break = track_snapshot(base_track, reference_objective_value=1000.0)
    diff_break = classify_track_diff(snap1, snap_break)
    assert diff_break.impact == "breaking" and diff_break.fresh_measurement

    # 4. Removing an image used by runs -> "breaking"
    snap_drop_img = {**snap1, "images": ["sglang:v2"]}
    diff_img = classify_track_diff(snap1, snap_drop_img, used_images=["sglang:v1"])
    assert diff_img.impact == "breaking" and not diff_img.fresh_measurement
    diff_img_unused = classify_track_diff(snap1, snap_drop_img, used_images=["sglang:v2"])
    assert diff_img_unused.impact == "metadata"

    metric = {**snap1, "ranking_metric": "perf_guidellm_sweep.output_tpm_card_norm"}
    diff_metric = classify_track_diff(snap1, metric)
    assert diff_metric.impact == "breaking" and not diff_metric.fresh_measurement
    assert classify_track_diff(snap1, {**metric, "model_path": "v2"}).fresh_measurement

    # A recorded origin cannot make a discarded hash eligible again.
    sibling = {**snap_rejudge, "benchmark_slug": "sibling", "evaluation": {
        "benchmark_origins": {"hash_v1": snap1["benchmark_slug"]},
    }}
    assert not classify_track_diff(snap1, sibling).fresh_measurement
    sibling["accepted_benchmark_hashes"] = []
    assert classify_track_diff(snap1, sibling).fresh_measurement


def test_frozen_workload_wins_over_comparable_flag():
    import copy

    old = {"benchmark_config_hash": "a", "evaluation": {"benchmark": {"modules": [
        {"module_name": "bfcl_v4", "params": {"task_set": "tools"}},
        {"module_name": "bfcl_v4", "params": {"task_set": "multi", "concurrency": 4}},
    ]}}}
    new = copy.deepcopy(old)
    new.update(benchmark_config_hash="b", accepted_benchmark_hashes=["a"])
    assert classify_track_diff(old, new).impact == "rejudge"
    new["evaluation"]["benchmark"]["modules"][1]["params"]["concurrency"] = 8
    assert classify_track_diff(old, new).impact == "breaking"
    view = copy.deepcopy(old)
    view["evaluation"]["metrics"] = {"bfcl_v4#2.accuracy": {"category": "quality"}}
    assert classify_track_diff(old, view).impact == "metadata"
    view["evaluation"]["metrics"]["bfcl_v4#2.accuracy"]["min"] = .8
    assert classify_track_diff(old, view).impact == "rejudge"
