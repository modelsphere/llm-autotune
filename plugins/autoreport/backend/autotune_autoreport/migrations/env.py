from app.plugin_api import migration_env

from autotune_autoreport.models import AutoreportBase

migration_env(AutoreportBase.metadata, "autoreport")
