"""Free cards on a machine, isolated from the database."""

from app.control.orchestrator.packing import free_indices


def test_free_indices_are_the_cards_no_live_run_holds():
    assert free_indices(8, {0, 1, 4}) == [2, 3, 5, 6, 7]
    assert free_indices(4, {0, 1, 2, 3}) == []
