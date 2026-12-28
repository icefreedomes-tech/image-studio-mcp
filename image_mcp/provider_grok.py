"""Grok Imagine 2.0 adapter for the documented synchronous REST API.

See https://docs.x.ai/developers/model-capabilities/images/generation,
https://docs.x.ai/developers/model-capabilities/images/multi-image-editing,
and https://docs.grok.com/developers/rest-api-reference/inference/images.md.

Use private inline references and base64 responses exclusively; the adapter
does not upload files, fetch result URLs, or retry a potentially paid call.
"""
from __future__ import annotations

import base64
from fractions import Fraction

from . import core, provider_common

DEFAULT_MODEL = "grok-imagine-image-2.0"
MODELS = (DEFAULT_MODEL,)
GENERATIONS_ENDPOINT = "https://api.grok.com/v1/images/generations"
EDITS_ENDPOINT = "https://api.grok.com/v1/images/edits"
ASPECT_RATIOS = (
    "auto", "1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2",
    "9:19.5", "19.5:9", "9:20", "20:9", "1:2", "2:1", "21:9", "5:2",
)
RESOLUTIONS = ("1k", "1.5k", "2k")
QUALITIES = ("low", "medium", "auto")
FORMATS = ("png", "jpeg", "webp")
MAX_REFERENCES = 5
MAX_IMAGES = 10
MIN_REFERENCE_EDGE = 8
MIN_REFERENCE_PIXELS = 512
RATIO_WARNING_TOLERANCE = Fraction(3, 100)

# These fields do not have equivalent Grok image request options.
_UNSUPPORTED = (
    "complexity", "background", "output_compression", "moderation",
    "frame_count", "frame_duration_ms", "mask", "markup", "progress",
)


def capabilities() -> dict:
    return {
        DEFAULT_MODEL: {
            "generation": True,
            "editing": True,
            "max_references": MAX_REFERENCES,
            "max_images": MAX_IMAGES,
            "min_reference_edge": MIN_REFERENCE_EDGE,
            "min_reference_pixels": MIN_REFERENCE_PIXELS,
            "geometry": "provider-native dimensions; warn if explicit ratio deviates by more than 3%",
            "size": ["auto"],
            "aspect_ratios": list(ASPECT_RATIOS),
            "resolutions": list(RESOLUTIONS),
            "qualities": list(QUALITIES),
            "output_formats": list(FORMATS),
            "mask": False,
            "markup": False,
            "progress": False,
            "cost": "provider-reported USD ticks (10^10 ticks per USD)",
        },
    }


def _require_choice(name: str, value: str | None, allowed: tuple[str, ...]) -> None:
    if value is not None and value not in allowed:
        raise core.ImageError(f"Grok {name} must be one of {', '.join(allowed)}")


def validate(request: core.ImageRequest) -> None:
    """Fail closed before dispatch/budget reservation on incompatible options."""
    if request.model not in MODELS:
        raise core.ImageError("unsupported Grok model")
    provider_common.reject_options(request, _UNSUPPORTED)
    if getattr(request, "provider", None) not in (None, "grok"):
        raise core.ImageError("Grok request requires provider grok")
    if request.output_format not in FORMATS:
        raise core.ImageError("Grok output_format must be png, jpeg or webp")
    if not isinstance(request.size, str) or request.size.strip().lower() != "auto":
        raise core.ImageError("Grok size must be auto; use aspect_ratio and resolution")
    _require_choice("aspect_ratio", getattr(request, "aspect_ratio", None), ASPECT_RATIOS)
    _require_choice("resolution", getattr(request, "resolution", None), RESOLUTIONS)
    _require_choice("quality", request.quality, QUALITIES)
    if type(request.n) is not int or not 1 <= request.n <= MAX_IMAGES:
        raise core.ImageError("Grok n must be between 1 and 10")
    provider_common.validate_common(
        request, max_references=MAX_REFERENCES,
        min_reference_edge=MIN_REFERENCE_EDGE, min_reference_pixels=MIN_REFERENCE_PIXELS,
    )


def _inline_image(reference: core.Reference) -> dict[str, str]:
    encoded = base64.b64encode(reference.data).decode("ascii")
    return {"type": "image_url", "url": f"data:{reference.media_type};base64,{encoded}"}


def _request_body(request: core.ImageRequest) -> tuple[str, dict]:
    body = {
        "model": request.model,
        "prompt": request.prompt,
        "n": request.n,
        "response_format": "b64_json",
    }
    for field in ("aspect_ratio", "resolution", "quality"):
        value = getattr(request, field, None)
        if value is not None:
            body[field] = value
    if not request.references:
        return GENERATIONS_ENDPOINT, body
    if len(request.references) == 1:
        body["image"] = _inline_image(request.references[0])
    else:
        body["images"] = [_inline_image(reference) for reference in request.references]
    return EDITS_ENDPOINT, body


def _images(payload: dict, request: core.ImageRequest) -> tuple[core.GeneratedImage, ...]:
    data = payload.get("data")
    if not isinstance(data, list) or len(data) != request.n:
        raise core.ImageError("Grok returned an unexpected image count")
    result = []
    for item in data:
        if not isinstance(item, dict):
            raise core.ImageError("Grok returned an invalid image response")
        # Never fetch a URL or treat a moderation rejection as a successful image.
        if item.get("respect_moderation") is False:
            raise core.ImageError("Grok rejected the image")
        mime_type = item.get("mime_type")
        if mime_type is not None and mime_type not in ("image/png", "image/jpeg", "image/webp"):
            raise core.ImageError("Grok returned an unsupported image MIME type")
        raw = provider_common.decode_base64(item.get("b64_json"))
        result.append(provider_common.decode_raster(raw, request, claimed_mime=mime_type))
    return tuple(result)


def _ratio_warnings(request: core.ImageRequest, images: tuple[core.GeneratedImage, ...]) -> tuple[str, ...]:
    """Native output sizing is approximate; retain paid images and flag material ratio drift."""
    ratio = request.aspect_ratio
    if ratio is None or ratio == "auto":
        return ()
    width, height = (Fraction(part) for part in ratio.split(":"))
    expected = width / height
    warnings = []
    for index, image in enumerate(images, start=1):
        if image.width is None or image.height is None:
            continue  # Still-image decode normally guarantees dimensions.
        actual = Fraction(image.width, image.height)
        if abs(actual / expected - 1) > RATIO_WARNING_TOLERANCE:
            warnings.append(f"Grok image {index}: requested aspect ratio {ratio}, received {image.width}x{image.height} (native dimensions retained)")
    return tuple(warnings)


def generate(api_key: str, request: core.ImageRequest) -> core.Generation:
    validate(request)
    if not isinstance(api_key, str) or not api_key.strip():
        raise core.ImageError("XAI_API_KEY is not configured")
    endpoint, body = _request_body(request)
    payload, request_id = provider_common.post_json(
        endpoint, body, {"Authorization": f"Bearer {api_key}"},
    )
    if not isinstance(payload, dict):
        raise core.ImageError("Grok returned an invalid response")
    usage = provider_common.safe_usage(payload.get("usage"))
    try:
        images = _images(payload, request)
    except core.ImageError as error:
        # A paid request may already have returned authoritative usage even
        # when its raster/count/MIME contract fails; never lose that cost.
        raise core.ImageError(str(error), usage=usage) from error
    return core.Generation(images, request_id, usage, warnings=_ratio_warnings(request, images))