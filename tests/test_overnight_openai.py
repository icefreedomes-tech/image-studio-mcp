import base64
import io
import json
import urllib.error

import pytest
from PIL import Image

from image_mcp import core

MODEL = "gpt-image-2.6-sunburst"


def request(**kwargs):
    return core.ImageRequest("synthetic image", kwargs.pop("model", MODEL), **kwargs)


def image_bytes(fmt="PNG", size=(16, 32), color=(0, 0, 0, 0), orientation=None):
    out = io.BytesIO()
    image = Image.new("RGB" if fmt == "JPEG" else "RGBA", size, color[:3] if fmt == "JPEG" else color)
    if orientation is not None:
        exif = image.getexif()
        exif[274] = orientation
        image.save(out, format=fmt, exif=exif)
    else:
        image.save(out, format=fmt)
    return out.getvalue()


def reference(data, fmt="png"):
    return core.Reference(data, "fixture." + fmt, "image/" + fmt)


def test_orientation_markup_and_stateless_json_edit():
    ref = reference(image_bytes("JPEG", orientation=6), "jpeg")
    overlay = reference(image_bytes(size=(32, 16)))
    req = request(references=(ref,), markup=overlay)
    core.validate(req)
    body, media_type = core.edit_body(req)
    assert media_type == "application/json"
    assert json.loads(body)["store"] is False
    with pytest.raises(core.ImageError, match="matching"):
        core.validate(request(references=(ref,), markup=reference(image_bytes())))


def test_output_geometry_and_preview_follow_orientation():
    data = image_bytes("JPEG", orientation=6)
    result = core._decode_raster(data, "jpeg", (32, 16), request(output_format="jpeg"))
    assert (result.width, result.height) == (32, 16)
    with Image.open(io.BytesIO(core.make_preview(result))) as preview:
        assert preview.size == (32, 16)


@pytest.mark.parametrize("background,alpha,rejected", [
    ("transparent", 255, True), ("transparent", 0, False),
    ("opaque", 0, True), ("opaque", 255, False),
])
def test_actual_alpha_contract(background, alpha, rejected):
    data = image_bytes(color=(0, 0, 0, alpha))
    if rejected:
        with pytest.raises(core.ImageError):
            core._decode_raster(data, "png", None, request(background=background))
    else:
        core._decode_raster(data, "png", None, request(background=background))


def test_declared_reference_type_must_match():
    with pytest.raises(core.ImageError, match="media type"):
        core.validate(request(references=(reference(image_bytes(), "jpeg"),)))


@pytest.mark.parametrize("fmt", ["svg", "gif"])
def test_preview_features_conservatively_restricted_to_2_6(fmt):
    with pytest.raises(core.ImageError, match="2.6"):
        core.validate(request(model="gpt-image-2.5-flare", output_format=fmt))
    core.validate(request(output_format=fmt))


def test_svg_edit_uses_actual_edit_endpoint(monkeypatch):
    usage = {"input_tokens": 4, "private_note": "dummy"}
    svg_usage = {"output_tokens": 7, "private_note": "dummy"}
    data = base64.b64encode(b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>').decode()
    def fake_post(key, endpoint, body, content_type):
        assert endpoint == core.EDITS_ENDPOINT
        return {"data": [{"b64_json": data}], "usage": usage, "svg_usage": svg_usage}, "req_test"
    monkeypatch.setattr(core, "post", fake_post)
    result = core.generate("synthetic", request(output_format="svg", references=(reference(image_bytes()),)))
    assert result.images[0].extension == "svg"
    assert result.usage == {"input_tokens": 4, "svg_usage": {"output_tokens": 7}}


def test_decode_failure_still_reports_sanitized_usage(monkeypatch):
    monkeypatch.setattr(core, "post", lambda *_: ({"data": [], "usage": {"total_tokens": 7, "diagnostic": "dummy"}}, "req_test"))
    with pytest.raises(core.ImageError) as failure:
        core.generate("synthetic", request())
    assert failure.value.usage == {"total_tokens": 7}


def test_error_message_does_not_reflect_untrusted_diagnostic():
    error = urllib.error.HTTPError(core.GENERATIONS_ENDPOINT, 429, "dummy", {}, io.BytesIO(b'{"error":{"message":"dummy"}}'))
    assert "dummy" not in core._api_error_message(error)
    assert "429" in core._api_error_message(error)


def test_local_gif_pixel_limit_preflight_and_response(monkeypatch):
    with pytest.raises(core.ImageError, match="cumulative"):
        core.validate(request(output_format="gif", size="3840x2160", frame_count=16))
    out = io.BytesIO()
    frames = [Image.new("RGB", (16, 32), color) for color in ("red", "green", "blue")]
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=100)
    monkeypatch.setattr(core, "MAX_GIF_TOTAL_PIXELS", 1000)
    with pytest.raises(core.ImageError, match="cumulative"):
        core._decode_raster(out.getvalue(), "gif", None, request(output_format="gif", frame_count=3))

@pytest.mark.parametrize("event", [b"data: not json", b"data: []", b'data: {"type":"error","message":"dummy"}'])
def test_stream_invalid_event_never_reflects_raw_diagnostics(event):
    with pytest.raises(core.ImageError) as failure:
        core.read_stream([event], lambda _: None)
    assert "dummy" not in str(failure.value)


def test_openai_transport_uses_no_redirect_and_sanitizes_errors(monkeypatch):
    from image_mcp import provider_common

    class FakeOpener:
        def open(self, request, timeout):
            assert request.full_url == core.GENERATIONS_ENDPOINT
            raise urllib.error.HTTPError(request.full_url, 429, "dummy", {}, io.BytesIO(b"dummy"))

    def fake_builder(handler):
        assert isinstance(handler, provider_common._NoRedirect)
        return FakeOpener()

    monkeypatch.setattr(core.urllib.request, "build_opener", fake_builder)
    with pytest.raises(core.ImageError) as exc:
        core.post("synthetic", core.GENERATIONS_ENDPOINT, b"{}", "application/json")
    assert exc.value.status_code == 429 and exc.value.retryable
    assert "dummy" not in str(exc.value)


def test_gif_local_bound_sums_actual_frames_across_multiple_outputs(monkeypatch):
    out = io.BytesIO()
    frames = [Image.new("RGB", (16, 16), color) for color in ("red", "green", "blue")]
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=100)
    encoded = base64.b64encode(out.getvalue()).decode()
    monkeypatch.setattr(core, "MAX_GIF_TOTAL_PIXELS", 1000)
    core.decode_images({"data": [{"b64_json": encoded}]}, request(output_format="gif", frame_count=3), None)
    with pytest.raises(core.ImageError, match="cumulative"):
        core.decode_images({"data": [{"b64_json": encoded}] * 2}, request(output_format="gif", n=2, frame_count=3), None)


def test_omitted_gif_count_is_documented_default_preflight_and_wire():
    with pytest.raises(core.ImageError, match="cumulative"):
        core.validate(request(output_format="gif", size="3840x2160"))
    assert core.generation_body(request(output_format="gif"))["frame_count"] == 9
    assert core.validate(request(output_format="gif", size="1024x1024")) == (1024, 1024)
    out = io.BytesIO()
    frames = [Image.new("RGB", (16,16), (i*23, i*11, i*13)) for i in range(9)]
    frames[0].save(out,format="GIF",save_all=True,append_images=frames[1:],duration=200)
    decoded = core._decode_raster(out.getvalue(),"gif",None,request(output_format="gif"))
    assert decoded.extension == "gif"
    with pytest.raises(core.ImageError,match="frame count"):
        core._decode_raster(out.getvalue(),"gif",None,request(output_format="gif",frame_count=4))
