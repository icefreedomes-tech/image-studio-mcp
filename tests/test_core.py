import base64
import io

import pytest
from PIL import Image

from image_mcp import core

MODEL = "gpt-image-2.6-sunburst"
SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64"/></svg>'


def image_bytes(width: int, height: int, fmt: str = "PNG", mode: str = "RGB") -> bytes:
    out = io.BytesIO()
    Image.new(mode, (width, height)).save(out, format=fmt)
    return out.getvalue()


def gif_bytes(width: int, height: int, frames: int) -> bytes:
    out = io.BytesIO()
    shots = [Image.new("RGB", (width, height), (40 * i, 0, 0)) for i in range(frames)]
    shots[0].save(out, format="GIF", save_all=True, append_images=shots[1:], duration=100, loop=0)
    return out.getvalue()


def b64(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return base64.b64encode(data).decode()


def request(**overrides) -> core.ImageRequest:
    overrides.setdefault("prompt", "a fox")
    overrides.setdefault("model", MODEL)
    return core.ImageRequest(**overrides)


def reference(data: bytes, name: str = "a.png") -> core.Reference:
    return core.Reference(data=data, filename=name, media_type="image/png")


# --- size ---------------------------------------------------------------------


@pytest.mark.parametrize("size", ["1024x1024", "1088x1360", "3840x1280", "1024X1536", "3840x2160"])
def test_parse_size_accepts_the_grid(size):
    core.parse_size(size)


@pytest.mark.parametrize(
    "size, reason",
    [
        ("big", "WIDTHxHEIGHT"),
        ("0x1024", "positive"),
        ("1000x1024", "divisible by 16"),
        ("3856x1296", "3840"),
        ("3200x1024", "1:3"),
        ("512x512", "pixels"),
        ("3840x2400", "pixels"),
    ],
)
def test_parse_size_rejects_off_grid(size, reason):
    with pytest.raises(core.ImageError, match=reason):
        core.parse_size(size)


def test_auto_size_lets_the_model_choose():
    assert core.check_size("auto") is None
    assert core.check_size("AUTO") is None
    assert core.check_size("1536x1024") == (1536, 1024)


# --- validation ---------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"prompt": "   "}, "empty"),
        ({"model": " "}, "model"),
        ({"quality": "ultra"}, "quality"),
        ({"complexity": "extreme"}, "complexity"),
        ({"background": "glass"}, "background"),
        ({"output_format": "bmp"}, "output_format"),
        ({"moderation": "none"}, "moderation"),
        ({"n": 0}, "n must"),
        ({"n": core.MAX_IMAGES_PER_CALL + 1}, "n must"),
        ({"output_compression": 50}, "compression"),
        ({"output_format": "jpeg", "output_compression": 101}, "0 and 100"),
        ({"output_format": "jpeg", "background": "transparent"}, "transparent"),
        ({"output_format": "svg", "n": 2}, "SVG"),
        ({"output_format": "gif", "output_compression": 50}, "compression"),
        ({"frame_count": 4}, "gif"),
        ({"output_format": "gif", "frame_count": 17}, "frame_count"),
        ({"output_format": "gif", "frame_duration_ms": 10}, "frame_duration_ms"),
        ({"size": "1000x1000"}, "divisible by 16"),
    ],
)
def test_validate_refuses_bad_options_before_the_api(overrides, reason):
    with pytest.raises(core.ImageError, match=reason):
        core.validate(request(**overrides))


def test_validate_accepts_every_documented_option():
    expected = core.validate(
        request(
            size="1536x1024",
            quality="max",
            complexity="high",
            background="transparent",
            output_format="webp",
            output_compression=80,
            moderation="low",
            n=2,
        )
    )
    assert expected == (1536, 1024)
    assert core.validate(request(output_format="gif", frame_count=12, frame_duration_ms=120)) is None
    assert core.validate(request(output_format="svg")) is None


def test_edit_specific_rules():
    ref = reference(image_bytes(64, 64))
    with pytest.raises(core.ImageError, match="SVG"):
        core.validate(request(output_format="svg", references=(ref,)))
    with pytest.raises(core.ImageError, match="mask"):
        core.validate(request(mask=reference(image_bytes(64, 64, mode="RGBA"))))


def test_mask_must_match_the_first_image_and_carry_alpha():
    ref = reference(image_bytes(64, 64))
    core.validate(request(references=(ref,), mask=reference(image_bytes(64, 64, mode="RGBA"), "m.png")))
    with pytest.raises(core.ImageError, match="same size"):
        core.validate(request(references=(ref,), mask=reference(image_bytes(32, 32, mode="RGBA"), "m.png")))
    with pytest.raises(core.ImageError, match="alpha"):
        core.validate(request(references=(ref,), mask=reference(image_bytes(64, 64), "m.png")))
    with pytest.raises(core.ImageError, match="same format"):
        jpeg = core.Reference(image_bytes(64, 64, "JPEG"), "a.jpeg", "image/jpeg")
        core.validate(request(references=(jpeg,), mask=reference(image_bytes(64, 64, mode="RGBA"), "m.png")))


# --- request bodies -----------------------------------------------------------


def test_generation_body_sends_only_what_was_chosen():
    plain = core.generation_body(request())
    assert plain == {"model": MODEL, "prompt": "a fox", "size": "auto", "n": 1, "output_format": "png"}

    full = core.generation_body(
        request(
            size="1536x1024",
            quality="high",
            complexity="low",
            background="opaque",
            moderation="low",
            output_format="jpeg",
            output_compression=70,
            n=2,
        )
    )
    assert full == {
        "model": MODEL,
        "prompt": "a fox",
        "size": "1536x1024",
        "n": 2,
        "output_format": "jpeg",
        "quality": "high",
        "complexity": "low",
        "background": "opaque",
        "moderation": "low",
        "output_compression": 70,
    }

    gif = core.generation_body(request(output_format="gif", frame_count=6, frame_duration_ms=150))
    assert gif["frame_count"] == 6 and gif["frame_duration_ms"] == 150


def test_edit_body_is_multipart_with_images_and_mask():
    body, content_type = core.edit_body(
        request(
            references=(reference(b"PNGDATA1", "a.png"), reference(b"PNGDATA2", "b.png")),
            mask=reference(b"MASKDATA", "m.png"),
            quality="high",
        )
    )
    assert content_type.startswith("multipart/form-data; boundary=")
    text = body.decode("latin-1")
    assert 'name="image[]"; filename="a.png"' in text
    assert 'name="image[]"; filename="b.png"' in text
    assert 'name="mask"; filename="m.png"' in text
    assert f'name="model"\r\n\r\n{MODEL}\r\n' in text
    assert 'name="quality"\r\n\r\nhigh\r\n' in text
    assert b"PNGDATA1" in body and b"MASKDATA" in body


def test_single_reference_uses_the_plain_image_field():
    body, _ = core.edit_body(request(references=(reference(b"ONE", "a.png"),)))
    assert 'name="image"; filename="a.png"' in body.decode("latin-1")


# --- decoding -----------------------------------------------------------------


def test_decode_checks_format_and_size_for_each_image():
    payload = {"data": [{"b64_json": b64(image_bytes(32, 48))}, {"b64_json": b64(image_bytes(32, 48))}]}
    images = core.decode_images(payload, request(n=2), (32, 48))
    assert [(i.extension, i.width, i.height) for i in images] == [("png", 32, 48)] * 2

    with pytest.raises(core.ImageError, match="asked for"):
        core.decode_images({"data": [{"b64_json": b64(image_bytes(32, 32))}]}, request(), (32, 48))
    with pytest.raises(core.ImageError, match="not PNG"):
        core.decode_images({"data": [{"b64_json": b64(image_bytes(32, 48, "JPEG"))}]}, request(), (32, 48))
    with pytest.raises(core.ImageError, match="no image data"):
        core.decode_images({"data": []}, request(), (32, 48))
    with pytest.raises(core.ImageError, match="base64"):
        core.decode_images({"data": [{"b64_json": "!!!"}]}, request(), (32, 48))
    with pytest.raises(core.ImageError, match="unreadable"):
        core.decode_images({"data": [{"b64_json": b64(b"nope")}]}, request(), (32, 48))


def test_auto_size_accepts_whatever_the_model_chose():
    images = core.decode_images({"data": [{"b64_json": b64(image_bytes(40, 24))}]}, request(), None)
    assert (images[0].width, images[0].height) == (40, 24)


@pytest.mark.parametrize(
    "fmt, pil, extension, media_type",
    [("jpeg", "JPEG", "jpeg", "image/jpeg"), ("webp", "WEBP", "webp", "image/webp")],
)
def test_decode_other_raster_formats(fmt, pil, extension, media_type):
    payload = {"data": [{"b64_json": b64(image_bytes(32, 32, pil))}]}
    image = core.decode_images(payload, request(output_format=fmt), None)[0]
    assert (image.extension, image.media_type) == (extension, media_type)


def test_decode_gif_keeps_the_animation():
    payload = {"data": [{"b64_json": b64(gif_bytes(32, 32, 4))}]}
    gif = core.decode_images(payload, request(output_format="gif"), None)[0]
    assert gif.extension == "gif"
    with Image.open(io.BytesIO(gif.data)) as animation:
        assert animation.n_frames == 4


def test_decode_svg_returns_vector_text():
    svg = core.decode_images({"data": [{"b64_json": b64(SVG)}]}, request(output_format="svg"), None)[0]
    assert (svg.extension, svg.media_type) == ("svg", "image/svg+xml")
    assert svg.data.startswith(b"<svg")
    assert svg.width is None and svg.height is None
    with pytest.raises(core.ImageError, match="SVG"):
        core.decode_images({"data": [{"b64_json": b64("not a picture")}]}, request(output_format="svg"), None)


def test_preview_is_a_jpeg_for_rasters_and_absent_for_svg():
    png = core.GeneratedImage(image_bytes(2000, 1000), "png", 2000, 1000)
    with Image.open(io.BytesIO(core.make_preview(png))) as preview:
        assert preview.format == "JPEG"
        assert max(preview.size) == core.PREVIEW_LONGEST_SIDE

    gif = core.GeneratedImage(gif_bytes(64, 64, 3), "gif", 64, 64)
    with Image.open(io.BytesIO(core.make_preview(gif))) as preview:
        assert preview.format == "JPEG"

    assert core.make_preview(core.GeneratedImage(SVG.encode(), "svg", None, None)) is None


def test_generate_refuses_bad_requests_before_calling_the_api(monkeypatch):
    def no_network(*_):
        raise AssertionError("the API must not be called")

    monkeypatch.setattr(core, "post", no_network)
    with pytest.raises(core.ImageError, match="empty"):
        core.generate("sk", request(prompt="   "))
    with pytest.raises(core.ImageError, match="quality"):
        core.generate("sk", request(quality="ultra"))


def test_generate_picks_the_endpoint_by_references(monkeypatch):
    seen = []

    def fake_post(api_key, endpoint, body, content_type):
        seen.append((endpoint, content_type.split(";")[0]))
        return {"data": [{"b64_json": b64(image_bytes(32, 32))}], "usage": {"total_tokens": 5}}, "req_1"

    monkeypatch.setattr(core, "post", fake_post)
    generation = core.generate("sk", request())
    assert generation.request_id == "req_1" and generation.usage == {"total_tokens": 5}
    core.generate("sk", request(references=(reference(image_bytes(32, 32)),)))
    assert seen == [
        (core.GENERATIONS_ENDPOINT, "application/json"),
        (core.EDITS_ENDPOINT, "multipart/form-data"),
    ]
