from app.plugin_api import migration_env

from autotune_arena.models import ArenaBase

migration_env(ArenaBase.metadata, "arena")
