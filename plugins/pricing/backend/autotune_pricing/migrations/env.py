from app.plugin_api import migration_env

from autotune_pricing.models import PricingBase

migration_env(PricingBase.metadata, "pricing")
