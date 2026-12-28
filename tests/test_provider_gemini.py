"""Gemini provider contract tests; no network or private data."""
import base64
import io
import json
from dataclasses import replace

import pytest
from PIL import Image

from image_mcp import core, provider_gemini as gemini


def raster(size=(1024, 1024), fmt="PNG", mode="RGB"):
    buffer = io.BytesIO()
    Image.new(mode, size).save(buffer, fmt)
    return buffer.getvalue()


def reference(size=(32, 32), fmt="PNG", media="image/png"):
    return core.Reference(raster(size, fmt), "synthetic.png", media)


def req(**kwargs):
    return core.ImageRequest(prompt="a synthetic square", model=gemini.DEFAULT_MODEL, **kwargs)


def output(data, mime="image/png"):
    return {"type": "image", "mime_type": mime, "data": base64.b64encode(data).decode("ascii")}


def completed(*parts, before=(), **kwargs):
    return {
        "id": "test-interaction",
        "status": "completed",
        "steps": [*before, {"type": "model_output", "content": list(parts)}],
        "usage": {"total_input_tokens": 15, "total_output_tokens": 1120},
        **kwargs,
    }


def mock_response(monkeypatch, response):
    calls = []

    def post(endpoint, payload, headers):
        calls.append((endpoint, payload, headers))
        return response, "test-http"

    monkeypatch.setattr(gemini.common, "post_json", post)
    return calls


def test_generate_contract_and_private_storage(monkeypatch):
    raw = raster((1344, 756))
    # Thought images are not final outputs.
    calls = mock_response(monkeypatch, completed(
        output(raw),
        before=({"type": "thought", "content": [output(raw)]},),
    ))
    result = gemini.generate("synthetic-key", req(aspect_ratio="16:9", resolution="1K", complexity="low"))
    assert len(calls) == 1
    endpoint, body, headers = calls[0]
    assert endpoint == "https://generativelanguage.googleapis.com/v1beta/interactions"
    assert headers == {"x-goog-api-key": "synthetic-key", "Api-Revision": "2026-05-20"}
    assert body["store"] is False
    assert "synthetic-key" not in json.dumps(body)
    assert body["response_format"] == {"type": "image", "mime_type": "image/png",
                                       "aspect_ratio": "16:9", "image_size": "1K"}
    assert body["generation_config"] == {"thinking_level": "minimal"}
    assert result.images[0].data == raw
    assert result.images[0].width == 1344
    assert result.request_id == "test-interaction"
    assert result.usage["total_output_tokens"] == 1120


def test_edit_reference_images_are_inline_and_ordered(monkeypatch):
    refs = (reference(), reference((24, 24), fmt="JPEG", media="image/jpeg"))
    calls = mock_response(monkeypatch, completed(output(raster())))
    result = gemini.generate("synthetic-key", req(references=refs, size="1024x1024"))
    inputs = calls[0][1]["input"]
    assert inputs[0] == {"type": "text", "text": "a synthetic square"}
    for content, ref in zip(inputs[1:], refs):
        assert content == {"type": "image", "mime_type": ref.media_type,
                           "data": base64.b64encode(ref.data).decode("ascii")}
        assert "uri" not in content
    assert result.images[0].width == 1024


def test_webp_transparency_is_native_png_then_converted(monkeypatch):
    raw = raster(mode="RGBA")
    calls = mock_response(monkeypatch, completed(output(raw)))
    result = gemini.generate("synthetic-key", req(output_format="webp", background="transparent"))
    assert calls[0][1]["response_format"] == {
        "type": "image", "mime_type": "image/png", "background": "transparent",
    }
    with Image.open(io.BytesIO(result.images[0].data)) as image:
        assert image.format == "WEBP"
        assert "A" in image.getbands()


@pytest.mark.parametrize("overrides", [
    {"quality": "high"}, {"n": 2}, {"n": 0}, {"moderation": "low"},
    {"output_format": "webp", "output_compression": 80},
    {"size": "1536x1024"}, {"size": "4096x4096"},
    {"aspect_ratio": "4:1", "resolution": "2K"},
    {"aspect_ratio": "1:1", "resolution": "4K"},
    {"aspect_ratio": "unknown"}, {"resolution": "2K"},
    {"size": "1024x1024", "aspect_ratio": "16:9"},
    {"size": "1024x1024", "resolution": "2K"},
    {"output_format": "svg"}, {"output_format": "gif"},
    {"mask": reference()}, {"markup": reference()},
    {"progress": lambda _: None},
    {"background": "transparent", "output_format": "jpeg"},
    {"provider": "openai"}, {"complexity": "unsupported"},
])
def test_unsuitable_parameters_rejected_before_provider(monkeypatch, overrides):
    calls = mock_response(monkeypatch, completed(output(raster())))
    with pytest.raises(core.ImageError):
        gemini.generate("synthetic-key", req(**overrides))
    assert calls == []


def test_old_model_rejects_background(monkeypatch):
    calls = mock_response(monkeypatch, completed(output(raster())))
    request = replace(req(background="opaque"), model=gemini.MODELS[1])
    with pytest.raises(core.ImageError):
        gemini.generate("synthetic-key", request)
    assert calls == []


def test_native_size_for_second_model(monkeypatch):
    calls = mock_response(monkeypatch, completed(output(raster((1376, 768)))))
    request = replace(req(size="1376x768"), model=gemini.MODELS[1])
    result = gemini.generate("synthetic-key", request)
    assert calls[0][1]["response_format"]["aspect_ratio"] == "16:9"
    assert result.images[0].width == 1376


def test_reference_mime_and_count(monkeypatch):
    calls = mock_response(monkeypatch, completed(output(raster())))
    for references in ((reference(media="image/jpeg"),), (reference(),) * 15):
        with pytest.raises(core.ImageError):
            gemini.generate("synthetic-key", req(references=references))
    assert calls == []


def test_inline_reference_limit(monkeypatch):
    monkeypatch.setattr(gemini, "MAX_INLINE_BYTES", 1)
    calls = mock_response(monkeypatch, completed(output(raster())))
    with pytest.raises(core.ImageError, match="14 MB"):
        gemini.generate("synthetic-key", req(references=(reference(),)))
    assert calls == []


@pytest.mark.parametrize("bad_response", [
    {"status": "failed", "steps": []},
    {"status": "completed", "steps": "invalid"},
    completed({"type": "text", "text": "no image"}),
    completed({"type": "image", "mime_type": "image/png", "uri": "https://invalid.example/image"}),
    completed({"type": "image", "mime_type": "image/png", "data": "not-base64"}),
    completed(output(b"not an image")),
    completed(output(raster(), "image/jpeg")),
    completed(output(raster()), output(raster())),
])
def test_malformed_provider_results(monkeypatch, bad_response):
    calls = mock_response(monkeypatch, bad_response)
    with pytest.raises(core.ImageError):
        gemini.generate("synthetic-key", req())
    assert len(calls) == 1


def test_wrong_dimensions_rejected(monkeypatch):
    mock_response(monkeypatch, completed(output(raster((1024, 1024)))))
    with pytest.raises(core.ImageError):
        gemini.generate("synthetic-key", req(aspect_ratio="16:9"))


def test_capabilities_json_and_dimensions():
    capability = json.loads(json.dumps(gemini.capabilities()))
    assert capability["default_model"] == gemini.DEFAULT_MODEL
    assert set(capability["models"]) == set(gemini.MODELS)
    for model, detail in capability["models"].items():
        assert detail["max_images"] == 1
        for native in detail["native_sizes"].values():
            width, height = map(int, native.split("x"))
            assert max(width, height) <= core.MAX_EDGE
            assert width * height <= core.MAX_PIXELS
            gemini.validate(replace(req(size=native), model=model))
