"""Generate or edit images through the OpenAI Images API and check what came back.

Supported options: size (including
`auto`), quality, complexity, background, output format (PNG, JPEG, WebP,
animated GIF, SVG), compression, moderation, several images per call, GIF
frame settings, and edits with reference images and a mask.

Options are validated here before any money is spent. Expected failures raise
`ImageError` with a message fit to show the model. Anything else is a defect
and is allowed to crash loudly.

The API key is passed in by the caller and never logged or echoed.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
import xml.etree.ElementTree as ET
import secrets
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Any, Optional, Tuple

from PIL import Image, ImageOps, UnidentifiedImageError

GENERATIONS_ENDPOINT = "https://api.openai.com/v1/images/generations"
EDITS_ENDPOINT = "https://api.openai.com/v1/images/edits"
TIMEOUT_SECONDS = 240
PREVIEW_LONGEST_SIDE = 768
PREVIEW_JPEG_QUALITY = 80

# Size rules from the image generation guide. Above 2560x1440 the API calls
# the output experimental; it is allowed but may be less consistent.
MAX_EDGE = 3840
MAX_ASPECT = 3
MIN_PIXELS = 655_360
MAX_PIXELS = 8_294_400

MODELS = tuple(f"gpt-image-{v}-{name}" for v in ("2.6", "2.5") for name in ("sunburst", "flare"))
MAX_REFERENCES = 16
MAX_REFERENCE_BYTES = 12 * 1024 * 1024
MAX_TOTAL_REFERENCE_BYTES = 48 * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
MAX_PROVIDER_BODY_BYTES = 128 * 1024 * 1024
QUALITIES = ("low", "medium", "high", "xhigh", "max", "auto")
COMPLEXITIES = ("low", "medium", "high")
BACKGROUNDS = ("transparent", "opaque", "auto")
OUTPUT_FORMATS = ("png", "jpeg", "webp", "gif", "svg")
MODERATIONS = ("auto", "low")
COMPRESSIBLE_FORMATS = ("jpeg", "webp")
TRANSPARENT_FORMATS = ("png", "webp")
# The server's own cap per call, so one request cannot burn the monthly budget.
MAX_IMAGES_PER_CALL = 10
GIF_FRAMES = (2, 16)
GIF_DEFAULT_FRAMES = 9
GIF_FRAME_MS = (20, 2000)
# Local processing limit, not a claimed provider limit.
MAX_GIF_TOTAL_PIXELS = 64_000_000
MAX_MASK_BYTES = MAX_REFERENCE_BYTES

MEDIA_TYPES = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "svg": "image/svg+xml",
}
PIL_FORMATS = {"png": "PNG", "jpeg": "JPEG", "webp": "WEBP", "gif": "GIF"}


class ImageError(Exception):
    """A failure the user should hear about, not a crash."""

    def __init__(self, message, *, usage=None, status_code=None, retryable=False):
        super().__init__(message)
        from .provider_common import safe_usage
        self.usage = safe_usage(usage)
        self.status_code = status_code
        self.retryable = retryable


@dataclass(frozen=True)
class Reference:
    """An input image for an edit, or its mask."""

    data: bytes
    filename: str
    media_type: str


@dataclass(frozen=True)
class ImageRequest:
    prompt: str
    model: str
    size: str = "auto"
    quality: Optional[str] = None
    complexity: Optional[str] = None
    background: Optional[str] = None
    output_format: str = "png"
    output_compression: Optional[int] = None
    moderation: Optional[str] = None
    n: int = 1
    frame_count: Optional[int] = None
    frame_duration_ms: Optional[int] = None
    references: Tuple[Reference, ...] = ()
    mask: Optional[Reference] = None
    markup: Optional[Reference] = None
    progress: Optional[Callable[[str], None]] = None
    provider: Optional[str] = None
    aspect_ratio: Optional[str] = None
    resolution: Optional[str] = None

    @property
    def is_edit(self) -> bool:
        return bool(self.references)


@dataclass(frozen=True)
class GeneratedImage:
    data: bytes
    extension: str
    width: Optional[int]
    height: Optional[int]

    @property
    def media_type(self) -> str:
        return MEDIA_TYPES[self.extension]


@dataclass(frozen=True)
class Generation:
    images: Tuple[GeneratedImage, ...]
    request_id: str
    usage: dict[str, Any]
    warnings: tuple[str, ...] = ()


# --- validation ---------------------------------------------------------------


def parse_size(size: str) -> tuple[int, int]:
    """The generator rejects sizes off its grid; say so before spending money."""

    try:
        width_text, _, height_text = size.lower().partition("x")
        width, height = int(width_text), int(height_text)
    except ValueError as error:
        raise ImageError(f"size must be WIDTHxHEIGHT or auto, got {size!r}") from error

    if width <= 0 or height <= 0:
        raise ImageError(f"both sides must be positive, got {width}x{height}")
    if width % 16 or height % 16:
        raise ImageError(f"both sides must be divisible by 16, got {width}x{height}")
    longest, shortest = max(width, height), min(width, height)
    if longest > MAX_EDGE:
        raise ImageError(f"longest side must not exceed {MAX_EDGE}, got {longest}")
    if longest > shortest * MAX_ASPECT:
        raise ImageError(f"aspect ratio must stay within 1:3 and 3:1, got {width}x{height}")
    pixels = width * height
    if not MIN_PIXELS <= pixels <= MAX_PIXELS:
        raise ImageError(
            f"total pixels must be between {MIN_PIXELS:,} and {MAX_PIXELS:,}, "
            f"got {pixels:,} for {width}x{height}"
        )
    return width, height


def check_size(size: str) -> tuple[int, int] | None:
    """Expected dimensions, or None when the model picks them (`auto`)."""

    if not isinstance(size, str):
        raise ImageError("size must be text")
    if size.strip().lower() == "auto":
        return None
    return parse_size(size)


def canonical_size(size: str) -> str:
    dimensions = check_size(size)
    return "auto" if dimensions is None else f"{dimensions[0]}x{dimensions[1]}"


def _choice(name: str, value: str | None, allowed: tuple[str, ...]) -> None:
    if value is not None and value not in allowed:
        raise ImageError(f"{name} must be one of {', '.join(allowed)}; got {value!r}")


def _within(name: str, value: int | None, bounds: tuple[int, int]) -> None:
    if value is not None and (type(value) is not int or not bounds[0] <= value <= bounds[1]):
        raise ImageError(f"{name} must be between {bounds[0]} and {bounds[1]}, got {value}")


def _inspect(reference: Reference, role: str) -> tuple[str, tuple[int, int], bool]:
    """Format, size and whether it has an alpha channel."""

    try:
        with Image.open(io.BytesIO(reference.data)) as image:
            if len(reference.data) > MAX_REFERENCE_BYTES or image.width * image.height > 16_000_000:
                raise ImageError(f"{role} exceeds image size limits")
            if image.format not in ("PNG", "JPEG", "WEBP") or getattr(image, "is_animated", False):
                raise ImageError(f"{role} must be a still PNG, JPEG or WebP")
            image.load()
            has_alpha = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
            if MEDIA_TYPES.get(image.format.lower()) != reference.media_type:
                raise ImageError(f"{role} declared media type does not match the image")
            return str(image.format), ImageOps.exif_transpose(image).size, has_alpha
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ImageError(f"{role} {reference.filename!r} is not a readable image") from error


def _validate_mask(request: ImageRequest) -> None:
    if request.mask is None:
        return
    if not request.references:
        raise ImageError("a mask needs at least one input image to edit")
    if len(request.mask.data) > MAX_MASK_BYTES:
        raise ImageError("the mask must be smaller than 12 MiB")
    first_format, first_size, _ = _inspect(request.references[0], "input image")
    mask_format, mask_size, mask_alpha = _inspect(request.mask, "mask")
    if mask_format != first_format:
        raise ImageError(f"the mask must have the same format as the first image ({first_format}), got {mask_format}")
    if mask_size != first_size:
        raise ImageError(
            f"the mask must be the same size as the first image ({first_size[0]}x{first_size[1]}), "
            f"got {mask_size[0]}x{mask_size[1]}"
        )
    if not mask_alpha:
        raise ImageError("the mask must have an alpha channel; transparent areas mark what to change")


def _validate_markup(request: ImageRequest) -> None:
    overlay = request.markup
    if not overlay:
        return
    if not request.references or request.mask:
        raise ImageError("markup requires references and excludes mask")
    with Image.open(io.BytesIO(overlay.data)) as image:
        if image.format != "PNG" or ImageOps.exif_transpose(image).size != _inspect(request.references[0], "image")[1]:
            raise ImageError("markup must be a PNG matching the first image")
        if image.convert("RGBA").getchannel("A").getextrema()[0] == 255:
            raise ImageError("markup must contain transparent pixels")


def validate(request: ImageRequest) -> tuple[int, int] | None:
    """Refuse anything the API would refuse; return the expected size, if fixed."""

    if not isinstance(request.prompt, str) or not request.prompt.strip() or len(request.prompt) > 32000:
        raise ImageError("prompt must not be empty and must contain at most 32000 characters")
    if request.provider not in (None, "openai") or request.aspect_ratio is not None or request.resolution is not None:
        raise ImageError('OpenAI requires its native size options and provider openai')
    _choice("model", request.model, MODELS)
    if len(request.references) > MAX_REFERENCES:
        raise ImageError("at most 16 references")
    if request.model.startswith("gpt-image-2.5") and request.complexity:
        raise ImageError("complexity requires a 2.6 model")
    if request.model.startswith("gpt-image-2.5") and request.output_format in ("svg", "gif"):
        raise ImageError("SVG and GIF require a 2.6 model in this server")
    if request.output_format == "gif" and request.mask:
        raise ImageError("GIF does not support masks")
    if request.progress and (request.is_edit or request.n != 1 or request.output_format not in ("jpeg", "png", "webp")):
        raise ImageError("progress requires a single new PNG, JPEG or WebP")
    all_refs = (*request.references, *(ref for ref in (request.mask, request.markup) if ref))
    if sum(len(ref.data) for ref in all_refs) > MAX_TOTAL_REFERENCE_BYTES:
        raise ImageError("total reference bytes exceed 48 MiB")
    for ref in all_refs:
        _inspect(ref, "input image")
    _validate_markup(request)
    _choice("quality", request.quality, QUALITIES)
    _choice("complexity", request.complexity, COMPLEXITIES)
    _choice("background", request.background, BACKGROUNDS)
    _choice("output_format", request.output_format, OUTPUT_FORMATS)
    _choice("moderation", request.moderation, MODERATIONS)
    fmt = request.output_format

    if type(request.n) is not int or not 1 <= request.n <= MAX_IMAGES_PER_CALL:
        raise ImageError(f"n must be between 1 and {MAX_IMAGES_PER_CALL}, got {request.n}")

    if request.output_compression is not None:
        if fmt not in COMPRESSIBLE_FORMATS:
            raise ImageError(f"output_compression works only with jpeg or webp, not {fmt}")
        _within("output_compression", request.output_compression, (0, 100))

    if request.background == "transparent" and fmt not in TRANSPARENT_FORMATS:
        raise ImageError(f"a transparent background needs png or webp output, not {fmt}")

    if fmt == "svg":
        if request.n != 1:
            raise ImageError("SVG output makes exactly one image per call (n=1)")

    if fmt != "gif" and (request.frame_count is not None or request.frame_duration_ms is not None):
        raise ImageError("frame_count and frame_duration_ms apply only to output_format gif")
    _within("frame_count", request.frame_count, GIF_FRAMES)
    _within("frame_duration_ms", request.frame_duration_ms, GIF_FRAME_MS)

    _validate_mask(request)
    expected = check_size(request.size)
    if fmt == "gif" and expected is not None:
        frame_count = request.frame_count or GIF_DEFAULT_FRAMES
        if expected[0] * expected[1] * frame_count * request.n > MAX_GIF_TOTAL_PIXELS:
            raise ImageError("GIF exceeds local cumulative pixel limit")
    return expected


# --- request bodies -----------------------------------------------------------

_OPTIONAL_FIELDS = (
    "quality",
    "complexity",
    "background",
    "moderation",
    "output_compression",
    "frame_count",
    "frame_duration_ms",
)


def generation_body(request: ImageRequest) -> dict[str, Any]:
    """JSON fields for the API; options left unset fall back to the API defaults."""

    body: dict[str, Any] = {
        "model": request.model,
        "prompt": request.prompt,
        "size": canonical_size(request.size),
        "n": request.n,
        "output_format": request.output_format,
    }
    for name in _OPTIONAL_FIELDS:
        value = getattr(request, name)
        if value is not None:
            body[name] = value
    if request.output_format == "gif":
        body.setdefault('frame_count', GIF_DEFAULT_FRAMES)
    return body


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")


def _inline(ref: Reference) -> dict[str, str]:
    data = base64.b64encode(ref.data).decode("ascii")
    return {"image_url": f"data:{ref.media_type};base64,{data}"}


def edit_body(request: ImageRequest) -> tuple[bytes, str]:
    """multipart/form-data for /images/edits: the same fields plus the images."""

    if request.markup:
        fields = generation_body(request)
        fields["images"] = [_inline(ref) for ref in request.references]
        fields["markup"] = _inline(request.markup)
        fields["store"] = False
        return json.dumps(fields).encode(), "application/json"

    boundary = f"image-mcp-{secrets.token_hex(16)}"
    parts: list[bytes] = []

    def add(headers: str, payload: bytes) -> None:
        parts.append(f"--{boundary}\r\n{headers}\r\n\r\n".encode("utf-8") + payload + b"\r\n")

    for name, value in generation_body(request).items():
        add(f'Content-Disposition: form-data; name="{name}"', str(value).encode("utf-8"))

    field = "image" if len(request.references) == 1 else "image[]"
    files = [(field, ref) for ref in request.references]
    if request.mask is not None:
        files.append(("mask", request.mask))
    for name, ref in files:
        add(
            f'Content-Disposition: form-data; name="{name}"; filename="{_escape(ref.filename)}"\r\n'
            f"Content-Type: {ref.media_type}",
            ref.data,
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# --- transport ----------------------------------------------------------------


def _api_error_message(error: urllib.error.HTTPError) -> str:
    """Expose status without reflecting arbitrary provider diagnostics."""
    return f"image API answered HTTP {error.code}"


def _safe_request_id(value: str) -> str:
    return value[:256] if value and value.isprintable() else ""


def read_stream(response, progress):
    if hasattr(response, "readline"):
        lines = iter(lambda: response.readline(MAX_PROVIDER_BODY_BYTES + 1), b"")
    else:
        lines = iter(response)
    total = 0
    for line in lines:
        total += len(line)
        if total > MAX_PROVIDER_BODY_BYTES:
            raise ImageError("image API stream too large")
        if not line.startswith(b"data:"):
            continue
        chunk = line[5:].strip()
        if chunk == b"[DONE]":
            break
        try:
            event = json.loads(chunk)
        except (ValueError, UnicodeError) as error:
            raise ImageError("image API returned invalid stream JSON") from error
        if not isinstance(event, dict):
            raise ImageError("image API returned unexpected stream event")
        if event.get("type") == "image_generation.partial_image":
            if not isinstance(event.get("b64_json"), str):
                raise ImageError("image API returned invalid partial image")
            progress(event["b64_json"])
        elif event.get("type") == "image_generation.completed":
            return {"data": [event], "usage": event.get("usage", {})}
        elif event.get("type") in ("error", "image_generation.failed"):
            raise ImageError("image API stream reported failure")
    raise ImageError("stream ended before completion")


def post(api_key: str, endpoint: str, body: bytes, content_type: str, progress=None) -> tuple[dict[str, Any], str]:
    http_request = urllib.request.Request(
        endpoint,
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": content_type},
        method="POST",
    )
    try:
        from .provider_common import _NoRedirect
        with urllib.request.build_opener(_NoRedirect()).open(http_request, timeout=TIMEOUT_SECONDS) as response:
            if progress:
                return read_stream(response, progress), _safe_request_id(response.headers.get("x-request-id", ""))
            raw = response.read(MAX_PROVIDER_BODY_BYTES + 1)
            if len(raw) > MAX_PROVIDER_BODY_BYTES:
                raise ImageError("image API response too large")
            request_id = _safe_request_id(response.headers.get("x-request-id", ""))
    except urllib.error.HTTPError as error:
        raise ImageError(_api_error_message(error), status_code=error.code, retryable=error.code in (429, 500, 502, 503, 504)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise ImageError("image API unreachable or timed out", retryable=True) from None

    try:
        payload = json.loads(raw)
    except ValueError as error:
        raise ImageError("image API returned something that is not JSON") from error
    if not isinstance(payload, dict):
        raise ImageError("image API returned an unexpected JSON shape")
    return payload, request_id


# --- decoding -----------------------------------------------------------------


def _decode_svg(data: bytes) -> GeneratedImage:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ImageError("image API returned SVG that is not UTF-8") from error
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)|<\?(?!xml\s)", text, re.I):
        raise ImageError("SVG must be inert XML")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise ImageError("SVG must be valid XML") from error
    namespace = "{http://www.w3.org/2000/svg}"
    safe_tags = {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
                 "defs", "linearGradient", "radialGradient", "stop", "clipPath", "mask", "pattern",
                 "symbol", "use", "text", "tspan", "title", "desc", "marker"}
    if root.tag not in ("svg", namespace + "svg"):
        raise ImageError("SVG root must be svg")
    for node in root.iter():
        if node.tag.removeprefix(namespace) not in safe_tags:
            raise ImageError("SVG contains unsupported elements")
        for key, value in node.attrib.items():
            name = key.rsplit("}", 1)[-1].lower()
            if name.startswith("on") or (name == "href" and not value.startswith("#")):
                raise ImageError("SVG contains active or external attributes")
            if name == "style" or ("url(" in value.lower() and not re.fullmatch(r"url\(#[\w.-]+\)", value)):
                raise ImageError("SVG contains unsupported styles or external references")
    return GeneratedImage(data, "svg", None, None)


def _validate_alpha(image: Image.Image, background: str | None) -> None:
    if background not in ("transparent", "opaque"):
        return
    alpha = image.convert("RGBA").getchannel("A").getextrema()[0]
    if background == "transparent" and alpha == 255:
        raise ImageError("image API returned no transparent pixels")
    if background == "opaque" and alpha < 255:
        raise ImageError("image API returned non-opaque pixels")


def _decode_raster(data: bytes, fmt: str, expected: tuple[int, int] | None, request: ImageRequest) -> GeneratedImage:
    wanted = PIL_FORMATS[fmt]
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS or max(image.size) > MAX_EDGE:
                raise ImageError("image API returned too many pixels")
            if image.format != wanted:
                raise ImageError(f"image API returned {image.format}, not {wanted}")
            size = image.size
            if fmt != "gif":
                image.load()
                size = ImageOps.exif_transpose(image).size
                _validate_alpha(image, request.background)
            frames = getattr(image, "n_frames", 1)
            if fmt == "gif":
                if not GIF_FRAMES[0] <= frames <= GIF_FRAMES[1] or frames != (request.frame_count or GIF_DEFAULT_FRAMES):
                    raise ImageError("GIF frame count differs from requested animation")
                if image.width * image.height * frames > MAX_GIF_TOTAL_PIXELS:
                    raise ImageError("GIF exceeds local cumulative pixel limit")
                for index in range(frames):
                    image.seek(index)
                    image.load()
                    _validate_alpha(image, request.background)
                    if request.frame_duration_ms and abs(image.info.get("duration", 0) - request.frame_duration_ms) >= 10:
                        raise ImageError("GIF frame duration differs from requested animation")
            else:
                if frames != 1:
                    raise ImageError("unexpected animation")
                image.load()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ImageError("image API returned an unreadable image") from error
    if expected is not None and size != expected:
        raise ImageError(f"image API returned {size[0]}x{size[1]}, asked for {expected[0]}x{expected[1]}")
    return GeneratedImage(data, fmt, size[0], size[1])


def decode_images(
    payload: dict[str, Any], request: ImageRequest, expected: tuple[int, int] | None
) -> tuple[GeneratedImage, ...]:
    """Decode and verify every image before anything is written or shown."""

    items = payload.get("data")
    if not isinstance(items, list) or not items:
        raise ImageError("image API returned no image data")

    if len(items) != request.n:
        raise ImageError("image count differs from requested n")
    images = []
    cumulative_gif_pixels = 0
    for item in items:
        encoded = item.get("b64_json") if isinstance(item, dict) else None
        if not isinstance(encoded, str) or not encoded or len(encoded) > (MAX_OUTPUT_BYTES * 4 // 3 + 4):
            raise ImageError("image API returned no image data")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ImageError("image API returned invalid base64") from error
        if not data or len(data) > MAX_OUTPUT_BYTES:
            raise ImageError("image API returned an oversized or empty image")
        if request.output_format == "svg":
            images.append(_decode_svg(data))
        else:
            if request.output_format == "gif":
                try:
                    with Image.open(io.BytesIO(data)) as animation:
                        cumulative_gif_pixels += animation.width * animation.height * animation.n_frames
                except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as error:
                    raise ImageError("image API returned an unreadable image") from error
                if cumulative_gif_pixels > MAX_GIF_TOTAL_PIXELS:
                    raise ImageError("GIF exceeds local cumulative pixel limit")
            images.append(_decode_raster(data, request.output_format, expected, request))
    return tuple(images)


def _image_usage(payload: dict) -> dict:
    from .provider_common import safe_usage

    raw = payload.get("usage")
    usage = {}
    if isinstance(raw, dict):
        # Keep pricing fields within the metadata bound even after a decode error.
        counters = ("input_tokens_details", "output_tokens", "input_tokens", "total_tokens", "output_tokens_details")
        supplied = {key: raw[key] for key in counters if key in raw}
        # A supplied but unusable counter is different from an omitted one.
        usage = dict.fromkeys(supplied)
        usage.update(safe_usage(supplied))
    if isinstance(payload.get("svg_usage"), dict):
        usage["svg_usage"] = safe_usage(payload["svg_usage"])
    usage.update(safe_usage(raw))
    return safe_usage(usage)


def generate(api_key: str, request: ImageRequest) -> Generation:
    expected = validate(request)
    if request.is_edit:
        body, content_type = edit_body(request)
        endpoint = EDITS_ENDPOINT
    else:
        body, content_type = json.dumps(generation_body(request)).encode("utf-8"), "application/json"
        endpoint = GENERATIONS_ENDPOINT
    if request.progress:
        stream_body = dict(generation_body(request), stream=True, partial_images=3)
        payload, request_id = post(api_key, endpoint, json.dumps(stream_body).encode(), content_type, request.progress)
    else:
        payload, request_id = post(api_key, endpoint, body, content_type)
    usage = _image_usage(payload)
    try:
        images = decode_images(payload, request, expected)
    except ImageError as error:
        raise ImageError(str(error), usage=usage) from error
    return Generation(images=images, request_id=request_id, usage=usage)


def minimum_storage_bytes(request: ImageRequest) -> int:
    """Conservative floor before dispatch. Exact encoded sizes are checked on save."""
    if request.output_format == "svg":
        return len(b"<svg/>")
    # Each RGB JPEG preview has SOI/EOI, two 8x8 tables and three-component frame/scan headers.
    preview_floor = 4 + 2 * (1 + 8 * 8) + 19 + 14
    # Even the shortest supported raster signature (JPEG) needs two more bytes.
    return request.n * (preview_floor + 2)


def make_preview(image: GeneratedImage) -> bytes | None:
    """A small JPEG the model can look at; SVG has no raster preview."""

    if image.extension == "svg":
        return None
    with Image.open(io.BytesIO(image.data)) as source:
        # Transparent areas turn white rather than black in the JPEG.
        frame = ImageOps.exif_transpose(source).convert("RGBA")
    preview = Image.new("RGB", frame.size, (255, 255, 255))
    preview.paste(frame, mask=frame.getchannel("A"))
    preview.thumbnail((PREVIEW_LONGEST_SIDE, PREVIEW_LONGEST_SIDE))
    out = io.BytesIO()
    preview.save(out, format="JPEG", quality=PREVIEW_JPEG_QUALITY, optimize=True)
    return out.getvalue()
