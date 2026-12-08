"""A test database holds the platform's tables and the plugin's, with the
track templates seeded as migration hub_005 seeds them and the recipe rules
as hub_008 does."""

from app.db.base import Base

from autotune_hub.public import create_tables


def create_all(bind) -> None:
    Base.metadata.create_all(bind)
    create_tables(bind)
