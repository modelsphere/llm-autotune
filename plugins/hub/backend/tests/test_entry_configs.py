"""Hub entries and measurements point at the platform's shared config record."""

from __future__ import annotations

import pytest
from app.db.models import ConfigRecord, Result
from app.plugin_api import config_hash
from sqlalchemy import select

from autotune_hub import configs as hub_configs
from autotune_hub.models import BaselineMeasurement, BaselineSubmission
from autotune_hub.plugin import plugin
from tests.test_baseline_hub_controller import (
    _advance,
    _finished_campaign_rows,
    _stack,
    _submission,
)

RECIPE = {
    "engine": "sglang",
    "chart": {"name": "sglang", "version": "0.3.x"},
    "values": {
        "image": {"repository": "img", "tag": "v1"},
        "model": {"name": "glm-5", "gpus": "2"},
        "extraArgs": ["--tp-size", "2"],
    },
}


def test_a_flat_entry_declares_exactly_what_its_run_ran():
    ctrl, factory = _stack(_finished_campaign_rows())
    _advance(ctrl, factory)
    with factory() as s:
        m = s.scalars(select(BaselineMeasurement)).one()
        sub = s.get(BaselineSubmission, 1)
        declared = hub_configs.link_entry(s, sub)
        s.commit()
        assert m.config_id is not None, "the measurement points at what its run ran"
        assert declared.id == m.config_id, "an entry of flags runs the recipe its fields make"
        row = s.get(ConfigRecord, m.config_id)
        assert row.config_hash == m.config_hash, "the same identity the Hub already records"


def test_a_measurement_takes_the_config_the_platform_linked_to_its_result():
    ctrl, factory = _stack(_finished_campaign_rows())
    with factory() as s:
        other = ConfigRecord(config_hash="sha256:other", recipe={}, files={})
        s.add(other)
        s.flush()
        s.execute(select(Result)).scalars().one().config_id = other.id
        s.commit()
        other_id = other.id
    _advance(ctrl, factory)
    with factory() as s:
        measured = s.scalars(select(BaselineMeasurement)).one()
        assert measured.config_id == other_id
        assert measured.source["config_status"] == "conflict"


def test_a_recipe_entry_is_its_recipe_and_files():
    ctrl, factory = _stack([_submission(recipe=RECIPE, files={"/a.py": "x"})])
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        row = hub_configs.link_entry(s, sub)
        recipe = hub_configs.declared_recipe(sub)
        assert row.config_hash == config_hash(recipe, {"/a.py": "x"})
        assert row.origin_kind == "hub_entry" and row.origin_ref == "entry 1"
        assert sub.config_id == row.id


def test_existing_entries_and_measurements_are_linked_once():
    rows = _finished_campaign_rows()
    ctrl, factory = _stack(rows)
    _advance(ctrl, factory)
    with factory() as s:
        for m in s.scalars(select(BaselineMeasurement)):
            m.config_id = None
        s.get(BaselineSubmission, 1).config_id = None
        s.commit()
        assert hub_configs.link_existing(s) == (1, 1)
        assert hub_configs.link_existing(s) == (0, 0), "nothing is read twice"
        m = s.scalars(select(BaselineMeasurement)).one()
        assert m.config_id == s.get(BaselineSubmission, 1).config_id


def test_an_entry_is_an_import_source():
    assert plugin.config_sources == {"hub_entry": hub_configs.hub_entry_source}
    ctrl, factory = _stack([_submission(recipe=RECIPE)])
    with factory() as s:
        found = hub_configs.hub_entry_source(s, {"id": 1})
        assert found.origin_ref == "entry 1" and found.recipe.engine == "sglang"
        with pytest.raises(ValueError, match="no Hub entry 9"):
            hub_configs.hub_entry_source(s, {"id": 9})
        with pytest.raises(ValueError, match="takes the entry's id"):
            hub_configs.hub_entry_source(s, {})


# -- a track may rank by a measure name, as well as a raw key ----------------------


def test_a_board_ranks_by_a_raw_key_or_a_measure_name():
    from types import SimpleNamespace

    from autotune_hub.board import value_of

    row = SimpleNamespace(
        metrics={"replay.output_tpm": 8000.0, "replay.input_tpm": 24000.0,
                 "replay.success_rate": 1.0},
        module_reports=None, gpu_count=2, machine_count=1, objective_value=1.0, score=0.5,
    )
    assert value_of(row, "replay.output_tpm") == 8000.0, "a raw key reads as before"
    per_card = value_of(row, "output_tpm_per_gpu")
    assert per_card == 4000.0, "a measure name is read per card of what ran"
    assert value_of(row, "no_such_measure") == 1.0, "nothing to read: the objective, as before"
