"""Grok contract tests use only synthetic images and mocked HTTP."""
import base64
import io
import json

import pytest
from PIL import Image

from image_mcp import core, provider_grok as grok


def picture(fmt="PNG", color=(0, 0, 0), size=(32, 24)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=fmt)
    return buffer.getvalue()


def reference(fmt="PNG", color=(0, 0, 0)):
    ext = "jpeg" if fmt == "JPEG" else fmt.lower()
    return core.Reference(picture(fmt, color), f"ref.{ext}", f"image/{ext}")


def request(**changes):
    return core.ImageRequest(**{
        "prompt": "Synthetic picture",
        "model": grok.DEFAULT_MODEL,
        **changes,
    })


def response(images, *, usage=None):
    return {
        "data": [
            {
                "b64_json": base64.b64encode(image).decode("ascii"),
                # MIME left out intentionally; not every response includes it.
            }
            for image in images
        ],
        "usage": usage,
    }


def mocked_response(monkeypatch, payload):
    calls = []

    def post(endpoint, body, headers):
        calls.append((endpoint, body, headers))
        return payload, "synthetic-grok-request"

    monkeypatch.setattr(grok.provider_common, "post_json", post)
    return calls


def test_capabilities_json_serializable():
    caps = json.loads(json.dumps(grok.capabilities()))[grok.DEFAULT_MODEL]
    assert caps["max_images"] == 10 and caps["max_references"] == 5
    assert caps["progress"] is False
    assert "1.5k" in caps["resolutions"]
    assert caps["qualities"] == ["low", "medium", "auto"]


def test_generation_requests_native_fields_and_base64(monkeypatch):
    usage = {"cost_in_usd_ticks": 1200000000, "input_tokens": None}
    calls = mocked_response(monkeypatch, response([picture("JPEG"), picture("JPEG")], usage=usage))
    generated = grok.generate("synthetic-key", request(
        n=2, aspect_ratio="3:2", resolution="2k", quality="medium", output_format="png",
    ))
    assert calls == [(
        "https://api.grok.com/v1/images/generations",
        {"model": "grok-imagine-image-2.0", "prompt": "Synthetic picture", "n": 2,
         "response_format": "b64_json", "aspect_ratio": "3:2", "resolution": "2k",
         "quality": "medium"},
        {"Authorization": "Bearer synthetic-key"},
    )]
    assert generated.usage == usage
    assert generated.request_id == "synthetic-grok-request"
    assert len(generated.images) == 2
    for image in generated.images:
        assert image.extension == "png"
        assert (image.width, image.height) == (32, 24)
        with Image.open(io.BytesIO(image.data)) as decoded:
            assert decoded.format == "PNG"


@pytest.mark.parametrize("count", [1, 2, 5])
def test_edit_reference_order_and_singular_plural(monkeypatch, count):
    refs = tuple(reference(color=(i, 0, 0)) for i in range(count))
    calls = mocked_response(monkeypatch, response([picture()], usage={}))
    grok.generate("synthetic-key", request(references=refs, resolution="1.5k"))
    endpoint, body, _ = calls[0]
    assert endpoint == "https://api.grok.com/v1/images/edits"
    assert ("image" in body, "images" in body) == (count == 1, count != 1)
    images = [body["image"]] if count == 1 else body["images"]
    assert len(images) == count
    for image, ref in zip(images, refs):
        assert image["type"] == "image_url"
        assert image["url"].startswith("data:image/png;base64,")
        assert base64.b64decode(image["url"].split(",", 1)[1]) == ref.data
    # Leave ratio and quality omitted to use the provider's edit defaults.
    assert "aspect_ratio" not in body and "quality" not in body
    assert body["resolution"] == "1.5k"


@pytest.mark.parametrize("overrides", [
    {"model": "other-model"},
    {"size": "1024x1024"},
    {"aspect_ratio": "5:4"},
    {"resolution": "4k"},
    {"quality": "high"},
    {"n": 0}, {"n": 11}, {"n": True},
    {"output_format": "svg"}, {"output_format": "gif"},
    {"output_compression": 20},
    {"complexity": "low"},
    {"background": "transparent"},
    {"moderation": "low"},
    {"mask": reference()},
    {"markup": reference()},
    {"frame_count": 2},
    {"frame_duration_ms": 100},
    {"progress": lambda _: None},
    {"provider": "openai"},
    {"references": tuple(reference() for _ in range(6))},
    {"references": (core.Reference(b"not an image", "bad.png", "image/png"),)},
    {"references": (core.Reference(picture(), "wrong.jpeg", "image/jpeg"),)},
])
def test_invalid_options_stop_before_provider(monkeypatch, overrides):
    calls = mocked_response(monkeypatch, response([picture()]))
    with pytest.raises(core.ImageError):
        grok.generate("synthetic-key", request(**overrides))
    assert not calls


def test_reference_bytes_limit_before_provider(monkeypatch):
    monkeypatch.setattr(core, "MAX_REFERENCE_BYTES", 20)
    calls = mocked_response(monkeypatch, response([picture()]))
    with pytest.raises(core.ImageError):
        grok.generate("synthetic-key", request(references=(reference(),)))
    assert not calls


@pytest.mark.parametrize("payload", [
    {"data": []},
    {"data": [{"url": "https://example.invalid/never-fetch"}]},
    {"data": [{"b64_json": "invalid!"}]},
    {"data": [{"b64_json": "eA=="}]},
    {"data": [{"b64_json": base64.b64encode(picture()).decode(), "mime_type": "image/svg+xml"}]},
    {"data": [{"b64_json": base64.b64encode(picture()).decode(), "respect_moderation": False}]},
    {"data": [None]},
    response([picture(), picture()]),
])
def test_invalid_provider_response_fails_without_retry(monkeypatch, payload):
    calls = mocked_response(monkeypatch, payload)
    with pytest.raises(core.ImageError):
        grok.generate("synthetic-key", request())
    assert len(calls) == 1


def test_missing_cost_is_not_reported_as_zero(monkeypatch):
    calls = mocked_response(monkeypatch, response([picture()]))
    output = grok.generate("synthetic-key", request())
    assert output.usage == {}
    assert len(calls) == 1


def test_missing_credential_does_not_dispatch(monkeypatch):
    calls = mocked_response(monkeypatch, response([picture()]))
    with pytest.raises(core.ImageError, match="XAI_API_KEY"):
        grok.generate("", request())
    assert not calls

@pytest.mark.parametrize("ratio,size,warning", [
    ("16:9", (160, 90), False),
    ("16:9", (163, 90), False),
    ("16:9", (170, 90), True),
    ("9:19.5", (90, 195), False),
    ("1:1", (200, 190), True),
    ("1:1", (103, 100), False),
    ("1:1", (104, 100), True),
    ("auto", (160, 90), False),
    (None, (160, 90), False),
])
def test_native_ratio_warning_does_not_discard_or_resize(monkeypatch, ratio, size, warning):
    calls = mocked_response(monkeypatch, response([picture(size=size)], usage={"cost_in_usd_ticks":400000000}))
    output = grok.generate("synthetic-key", request(aspect_ratio=ratio))
    assert len(calls) == 1 and len(output.images) == 1
    assert (output.images[0].width, output.images[0].height) == size
    assert bool(output.warnings) == warning
    if warning:
        assert ratio in output.warnings[0] and f"{size[0]}x{size[1]}" in output.warnings[0]


def test_native_mime_mismatch_rejected_before_conversion_and_keeps_cost(monkeypatch):
    payload = response([picture("PNG")], usage={"cost_in_usd_ticks":800000000,"provider_echo":"not a numeric usage field"})
    payload["data"][0]["mime_type"] = "image/jpeg"
    calls = mocked_response(monkeypatch, payload)
    with pytest.raises(core.ImageError) as failed:
        grok.generate("synthetic-key", request(output_format="jpeg"))
    assert len(calls) == 1
    assert failed.value.usage == {"cost_in_usd_ticks":800000000}


def test_response_count_failure_retains_sanitized_cost(monkeypatch):
    calls = mocked_response(monkeypatch, {"data":[],"usage":{"cost_in_usd_ticks":400000000,"unknown":"not public metadata"}})
    with pytest.raises(core.ImageError) as failed:
        grok.generate("synthetic-key", request())
    assert len(calls) == 1 and failed.value.usage == {"cost_in_usd_ticks":400000000}


@pytest.mark.parametrize("size", [(7, 100), (16, 31)])
def test_documented_minimum_reference_size_rejected_before_provider(monkeypatch, size):
    ref = core.Reference(picture(size=size), "ref.png", "image/png")
    calls = mocked_response(monkeypatch, response([picture()]))
    with pytest.raises(core.ImageError):
        grok.generate("synthetic-key", request(references=(ref,)))
    assert not calls


def test_documented_minimum_reference_size_accepted(monkeypatch):
    ref = core.Reference(picture(size=(16,32)), "ref.png", "image/png")
    calls = mocked_response(monkeypatch, response([picture()]))
    assert grok.generate("synthetic-key", request(references=(ref,))).images
    assert len(calls) == 1


def test_native_matching_mime_still_allows_requested_local_conversion(monkeypatch):
    payload = response([picture("JPEG")])
    payload["data"][0]["mime_type"] = "image/jpeg"
    calls = mocked_response(monkeypatch, payload)
    generated = grok.generate("synthetic-key", request(output_format="png"))
    assert len(calls) == 1 and generated.images[0].extension == "png"
    with Image.open(io.BytesIO(generated.images[0].data)) as image:
        assert image.format == "PNG"


def test_native_ratio_warnings_preserve_image_order_in_batch(monkeypatch):
    calls = mocked_response(monkeypatch, response([picture(size=(160,90)), picture(size=(90,160)), picture(size=(320,180))]))
    generated = grok.generate("synthetic-key", request(n=3, aspect_ratio="16:9"))
    assert len(calls) == 1
    assert [(image.width,image.height) for image in generated.images] == [(160,90),(90,160),(320,180)]
    assert len(generated.warnings) == 1 and "image 2" in generated.warnings[0]
