from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from autotune_hub.images import resolve_track_image


@pytest.fixture
def track():
    return SimpleNamespace(allow_custom_image=True, images=[{"image": "base", "engine": "sglang"}])


def test_changed_custom_image_requires_engine_or_command(track):
    old = SimpleNamespace(image="old", engine="sglang")
    assert resolve_track_image(track, "old", previous=old) == ("old", "sglang")
    for previous in (None, old):
        with pytest.raises(HTTPException) as error:
            resolve_track_image(track, "new", previous=previous)
        assert error.value.status_code == 422
        assert resolve_track_image(track, "new", parsed={"engine": "vllm"}, previous=previous) == (
            "new",
            "vllm",
        )
        with pytest.raises(HTTPException):
            resolve_track_image(
                track, "new", engine="sglang", parsed={"engine": "vllm"}, previous=previous
            )


def test_restricted_track_rechecks_previous_and_recipe_images(track):
    old = SimpleNamespace(image="custom", engine="vllm")
    assert resolve_track_image(track, old.image, recipe=old) == (old.image, old.engine)
    track.allow_custom_image = False
    for fields in ({"previous": old}, {"recipe": old}, {"engine": "vllm"}):
        with pytest.raises(HTTPException) as error:
            resolve_track_image(track, old.image, **fields)
        assert error.value.status_code == 422
    assert resolve_track_image(track, "base", previous=old) == ("base", "sglang")
    with pytest.raises(HTTPException):
        resolve_track_image(track, "base", recipe=old)


def test_weights_image_of_defers_empty_list_fallback_to_core_driver(track):
    from autotune_hub.weights import image_of

    assert image_of(track) == "base"
    track.images = []
    # Core's K8sDriver resolves per-cluster weights_probe_image when image is "".
    assert image_of(track) == ""
    track.images = [{"image": " "}, {"image": "preferred"}]
    assert image_of(track) == "preferred"
