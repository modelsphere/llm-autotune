"""A Hub entry given as a recipe.

A recipe is a model-catalog variant's serving part: the chart, the image and
the chart values. An entry given as one keeps the document as written: the
hidden campaign launches it unchanged and a catalog export publishes it
unchanged. The Hub adds nothing to it; what the recipe leaves out, the chart's
defaults fill.

The flat fields (engine, image, flags, env, cards, nodes) are read off the
recipe for the board, the queue and placement — through the platform's own
reading of a recipe (LaunchConfig.from_recipe), the same one a campaign's
anchor, its production and its winners go through. They describe the recipe;
they are never edited apart from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.plugin_api import (
    LaunchConfig,
    NotARecipe,
    Recipe,
    cards_used,
    parse_recipe,
    recipe_pod_gpus,
    recipe_problems,
    recipe_shape,
)
from fastapi import HTTPException, status


@dataclass
class EntryRecipe:
    recipe: Recipe
    engine: str
    # repository:tag as the recipe writes it (a pinned tag carries its
    # digest): what a track's verified list names.
    image: str
    served_name: str
    # The engine flags, for the board: `extraArgs`, or read off a
    # `commandOverride` script (then `scripted`, and never edited).
    engine_args: dict[str, Any]
    extra_env: dict[str, str]
    # Cards per pod, and pods: a leader/worker group is `nodes` pods.
    gpus_per_node: int
    nodes: int
    scripted: bool = False


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail)


def _split_image(reference: str) -> tuple[str, str]:
    """repository, tag from `repo[:tag][@digest]`; a registry port survives.
    A digest stays on the tag: the charts render `<repository>:<tag>`, so a
    tag of `v1@sha256:…` is how a recipe pins one."""
    ref, at, digest = (reference or "").strip().partition("@")
    slash, colon = ref.rfind("/"), ref.rfind(":")
    repository, tag = (ref[:colon], ref[colon + 1 :]) if colon > slash else (ref, "")
    return repository, f"{tag}{at}{digest}" if digest else tag


def image_ref(recipe: Recipe) -> str:
    """repository:tag, as a track's verified list names an image."""
    return _image_ref(recipe)


def _image_ref(recipe: Recipe) -> str:
    image = recipe.values.get("image") or {}
    repository, tag = image.get("repository") or "", image.get("tag") or ""
    return f"{repository}:{tag}" if tag else repository


def read(
    source: str | dict[str, Any],
    *,
    image: str = "",
    served_name: str = "",
) -> EntryRecipe:
    """The entry a recipe makes, or 422 with what is wrong with it.

    `image` replaces the recipe's (a track names its verified images; a
    catalog variant names a public one). `served_name` fills in a recipe that
    names none; a recipe's own served name is kept, since clients call the
    model by it and the run is benchmarked by it."""
    try:
        recipe = parse_recipe(source).recipe
    except NotARecipe as exc:
        raise _unprocessable(f"recipe: {exc}") from exc
    if recipe.topology == "pd":
        raise _unprocessable(
            "recipe: a prefill/decode (pd) recipe is not a Hub entry yet; the Hub places "
            "one pod or one leader/worker group. Tune it in a campaign instead"
        )
    if image.strip() and image.strip() != _image_ref(recipe):
        repository, tag = _split_image(image)
        recipe.values["image"] = {"repository": repository, "tag": tag}
        recipe.image_digest = ""  # it belonged to the image replaced
    if not recipe.served_name and served_name:
        recipe.values.setdefault("model", {})["name"] = served_name
    scripted = recipe.values.get("commandOverride") is not None
    flags = LaunchConfig.from_recipe(recipe).engine_args
    model = recipe.values.setdefault("model", {})
    if "gpus" not in model and not recipe_pod_gpus(recipe):
        # A recipe that leaves model.gpus to the chart's default asks for what
        # its flags span; the pod must request it, so it is written down. An
        # explicit 0 is kept: the cards are then named under resources.
        model["gpus"] = str(max(1, cards_used(flags)))
    problems = recipe_problems(recipe)
    if problems:
        raise _unprocessable(f"recipe: {problems[0]['message']}")
    shape = recipe_shape(recipe)
    read = LaunchConfig.from_recipe(recipe)
    return EntryRecipe(
        recipe=recipe,
        engine=recipe.engine,
        image=_image_ref(recipe),
        served_name=recipe.served_name,
        engine_args=dict(read.engine_args),
        extra_env=dict(read.extra_env),
        gpus_per_node=shape.max_pod_gpus,
        nodes=max(1, shape.pods if shape.topology == "lws" else 1),
        scripted=scripted,
    )
