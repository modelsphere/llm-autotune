"""The plugin's own settings, read from the same AUTOTUNE_ environment as the
platform's. The admin's settings on the page win over these; these fill what
the page leaves empty, so a deployment can ship a model and key as secrets."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class AutoreportSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AUTOTUNE_AUTOREPORT_", env_file=".env",
                                      extra="ignore")

    # Any OpenAI-compatible endpoint (…/v1), or "mock".
    llm_url: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    # Jobs writing at once; more wait their turn.
    max_running: int = 2


@lru_cache
def get_autoreport_settings() -> AutoreportSettings:
    return AutoreportSettings()
