"""Tests for Milestone 2 Hub enablers: unified machine pools on Tracks and
deterministic Track revision snapshots + diff classification."""

from __future__ import annotations

from app.control.machine_pools import create_pool, remove_pool_member
from app.db.models import Machine, MachineState
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from autotune_hub.models import BaselineTrack, BaselineTrackStatus
from autotune_hub.public import (
    classify_track_diff,
    track_machines,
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


def test_track_unified_machine_pool_resolution_and_live_edit():
    s = _make_session()
    m1 = Machine(name="h100-1", host="10.0.0.1", gpu_count=8, gpu_type="H100",
                 state=MachineState.AVAILABLE.value)
    m2 = Machine(name="h100-2", host="10.0.0.2", gpu_count=8, gpu_type="H100",
                 state=MachineState.AVAILABLE.value)
    m3 = Machine(name="h100-3", host="10.0.0.3", gpu_count=8, gpu_type="H100",
                 state=MachineState.AVAILABLE.value)
    s.add_all([m1, m2, m3])
    s.flush()

    pool = create_pool(s, name="hub-h100", machine_names=["h100-1", "h100-2"])
    track = BaselineTrack(
        slug="qwen-h100",
        name="Qwen on H100",
        status=BaselineTrackStatus.OPEN.value,
        model_name="Qwen/Qwen2.5-7B",
        served_model_name="qwen",
        model_path="/models/qwen",
        gpu_type="H100",
        machine_pool_id=pool.id,
        images=[{"engine": "sglang", "image": "sglang:v1"}],
    )
    s.add(track)
    s.flush()

    assert [m.name for m in track_machines(s, track)] == ["h100-1", "h100-2"]

    # Live remove h100-1 from the pool -> track immediately sees only h100-2
    remove_pool_member(s, pool, "h100-1")
    assert [m.name for m in track_machines(s, track)] == ["h100-2"]

    # Unpinned fallback (clear pool) -> sees all 3 H100s
    track.machine_pool_id = None
    assert [m.name for m in track_machines(s, track)] == ["h100-1", "h100-2", "h100-3"]

    # Inline pinned_machine_ids list
    track.pinned_machine_ids = [m1.id, m3.id]
    assert [m.name for m in track_machines(s, track)] == ["h100-1", "h100-3"]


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
    assert diff_meta.impact == "metadata"

    # 2. Compatible hash + quality floor change -> "rejudge"
    base_track.benchmark_config_hashes = ["hash_v1"]
    base_track.benchmark_config_hash = "hash_v2"
    base_track.quality_floors = {"gpqa.accuracy": 0.62}
    snap_rejudge = track_snapshot(base_track, reference_objective_value=1000.0)
    diff_rejudge = classify_track_diff(snap1, snap_rejudge)
    assert diff_rejudge.impact == "rejudge"
    assert track_revision_id(snap_rejudge) != rev1

    # 3. SLO gate change -> "breaking"
    base_track.slo = {"ttft_ms": 300, "ttft_percentile": "p50", "min_request_output_tps": 20}
    snap_break = track_snapshot(base_track, reference_objective_value=1000.0)
    diff_break = classify_track_diff(snap1, snap_break)
    assert diff_break.impact == "breaking"

    # 4. Removing an image used by runs -> "breaking"
    snap_drop_img = {**snap1, "images": ["sglang:v2"]}
    diff_img = classify_track_diff(snap1, snap_drop_img, used_images=["sglang:v1"])
    assert diff_img.impact == "breaking"
    diff_img_unused = classify_track_diff(snap1, snap_drop_img, used_images=["sglang:v2"])
    assert diff_img_unused.impact == "metadata"
