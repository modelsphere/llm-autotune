"""A test database holds the platform's tables and the plugin's."""

from app.db.base import Base

from autotune_autoreport.models import AutoreportBase


def create_all(bind) -> None:
    Base.metadata.create_all(bind)
    AutoreportBase.metadata.create_all(bind)
