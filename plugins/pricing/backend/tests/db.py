"""A test database holds the platform's tables and the plugin's, with the
Hub's tables and the rows its migrations seed."""

from app.db.base import Base
from autotune_hub.public import create_tables

from autotune_pricing.models import PricingBase


def create_all(bind) -> None:
    Base.metadata.create_all(bind)
    create_tables(bind)
    PricingBase.metadata.create_all(bind)
