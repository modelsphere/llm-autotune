from app.plugin_api import migration_env

from autotune_hub.models import HubBase

migration_env(HubBase.metadata, "hub")
