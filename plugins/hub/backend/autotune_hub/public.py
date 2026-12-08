"""What another plugin may import from the Hub, and nothing else.

A plugin that `requires` the Hub (pricing does) imports from here only; the
rest of `autotune_hub` can change in any release of the Hub. The same rule as
the platform's `app.plugin_api`, one level up.
"""

from autotune_hub.api.tracks import _rank_rules as rank_rules
from autotune_hub.board import rank
from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineTrack,
    BaselineTrackStatus,
    HubBase,
)
from autotune_hub.schemas import TrackScenario


def create_tables(bind) -> None:
    """The Hub's tables with the rows its migrations seed (track templates,
    hub_005; recipe rules, hub_008): a test database for a plugin that
    requires the Hub. `bind` is an Engine or a Connection."""
    from autotune_hub.models import RecipeRule, TrackTemplate
    from autotune_hub.recipe_rules import seed_rows
    from autotune_hub.templates import seed_templates

    HubBase.metadata.create_all(bind)
    if hasattr(bind, "begin") and not hasattr(bind, "execute"):  # an Engine
        with bind.begin() as conn:
            conn.execute(TrackTemplate.__table__.insert(), seed_templates())
            conn.execute(RecipeRule.__table__.insert(), seed_rows())
    else:
        bind.execute(TrackTemplate.__table__.insert(), seed_templates())
        bind.execute(RecipeRule.__table__.insert(), seed_rows())

__all__ = [
    "BaselineMeasurement",
    "BaselineSubmission",
    "BaselineTrack",
    "BaselineTrackStatus",
    "HubBase",
    "TrackScenario",
    "create_tables",
    "rank",
    "rank_rules",
]
