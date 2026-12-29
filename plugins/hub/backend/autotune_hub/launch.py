"""A Hub submission or measurement as the platform's launch currency."""

from app.plugin_api import (
    LaunchConfig,
    Recipe,
)

from autotune_hub.models import BaselineMeasurement, BaselineSubmission


def launch_config_of(sub: BaselineSubmission | BaselineMeasurement) -> LaunchConfig:
    """An entry given as a recipe is read the way the platform reads every
    recipe; a flat entry is its fields."""
    if getattr(sub, "recipe", None):
        cfg = LaunchConfig.from_recipe(
            Recipe.model_validate(sub.recipe),
            model_path=sub.model_path or "",
            served_model_name=sub.served_model_name or "",
            service_port=int(getattr(sub, "service_port", 0) or 0),
            gpu_type=sub.gpu_type or "",
        )
        return cfg.model_copy(update={"extra_volumes": dict(sub.extra_volumes or {})})
    return LaunchConfig(
        engine=sub.engine or "sglang",
        image=sub.image or "",
        model_path=sub.model_path or "",
        served_model_name=sub.served_model_name or "",
        service_port=int(getattr(sub, "service_port", 0) or 0),
        engine_args=dict(sub.engine_args or {}),
        extra_env=dict(sub.extra_env or {}),
        extra_volumes=dict(sub.extra_volumes or {}),
        gpu_type=sub.gpu_type or "",
    ).normalized()
