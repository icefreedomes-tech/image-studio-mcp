"""Gemini Nano Banana adapter using the documented Interactions API.

Sources: https://ai.google.dev/gemini-api/docs/image-generation and
https://aistudio.google.com/api-reference/interactions-api/create-interaction.
Only stateless single-image requests. No provider-side file uploads or URLs.
"""

from __future__ import annotations

import base64
import re
from typing import Any

from . import core, provider_common as common

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
API_REVISION = "2026-05-20"
MODELS = ("gemini-nano-banana-3", "gemini-nano-banana-2.1")
DEFAULT_MODEL = MODELS[0]
MAX_REFERENCES = 14
# Inline JSON bodies have a 20 MB ceiling; leave headroom for base64 expansion
# and prompt/JSON metadata. Do not upload images to a remote file store.
MAX_INLINE_BYTES = 14_000_000
IMAGE_FORMATS = ("png", "jpeg", "webp")
MIME_TYPES = ("image/png", "image/jpeg", "image/webp")
THINKING = {"low": "minimal", "medium": "medium", "high": "high"}

# Independent native size tables from the official image guide, limited by
# core.MAX_EDGE and core.MAX_PIXELS. 4K/8K and wide 2K canvases are not offered.
# Each value lists exact (width, height) pairs for 1K and 2K respectively.
_NATIVE_SIZES = {
    MODELS[0]: {
        "1:1": ((1024, 1024), (2048, 2048)),
        "1:4": ((512, 2048), None),
        "1:8": ((352, 2816), None),
        "2:3": ((832, 1248), (1664, 2496)),
        "3:2": ((1248, 832), (2496, 1664)),
        "3:4": ((864, 1152), (1752, 2336)),
        "4:1": ((2048, 512), None),
        "4:3": ((1152, 864), (2336, 1752)),
        "4:5": ((895, 1120), (1817, 2272)),
        "5:4": ((1120, 895), (2272, 1817)),
        "8:1": ((2816, 352), None),
        "9:16": ((756, 1344), (1530, 2720)),
        "16:9": ((1344, 756), (2720, 1530)),
        "21:9": ((1493, 640), (3061, 1312)),
    },
    MODELS[1]: {
        "1:1": ((1024, 1024), (2048, 2048)),
        "1:4": ((512, 2048), None),
        "1:8": ((384, 3072), None),
        "2:3": ((848, 1264), (1696, 2528)),
        "3:2": ((1264, 848), (2528, 1696)),
        "3:4": ((896, 1200), (1792, 2400)),
        "4:1": ((2048, 512), None),
        "4:3": ((1200, 896), (2400, 1792)),
        "4:5": ((928, 1152), (1856, 2304)),
        "5:4": ((1152, 928), (2304, 1856)),
        "8:1": ((3072, 384), None),
        "9:16": ((768, 1376), (1536, 2752)),
        "16:9": ((1376, 768), (2752, 1536)),
        "21:9": ((1584, 672), (3168, 1344)),
    },
}
RESOLUTIONS = ("1K", "2K")


def _native_sizes(model: str) -> dict[tuple[str, str], tuple[int, int]]:
    return {
        (ratio, resolution): dimensions
        for ratio, choices in _NATIVE_SIZES[model].items()
        for resolution, dimensions in zip(RESOLUTIONS, choices)
        if dimensions is not None
        and max(dimensions) <= core.MAX_EDGE
        and dimensions[0] * dimensions[1] <= core.MAX_PIXELS
    }


def capabilities() -> dict[str, Any]:
    models = {}
    for model in MODELS:
        sizes = _native_sizes(model)
        models[model] = {
            "generate": True,
            "edit": True,
            "max_images": 1,
            "max_references": MAX_REFERENCES,
            "max_inline_reference_bytes": MAX_INLINE_BYTES,
            "output_formats": list(IMAGE_FORMATS),
            "complexity": list(THINKING),
            "background": list(core.BACKGROUNDS) if model == DEFAULT_MODEL else [],
            "native_sizes": {
                f"{ratio}/{resolution}": f"{width}x{height}"
                for (ratio, resolution), (width, height) in sizes.items()
            },
            "aspect_ratios": list(dict.fromkeys(ratio for ratio, _ in sizes)),
            "resolutions": list(RESOLUTIONS),
            "size_auto": True,
            "default_resolution_if_ratio_selected": "1K",
            "mask": False,
            "markup": False,
            "progress": False,
            "billing": "unpriced; usage recorded",
        }
    return {"provider": "gemini", "default_model": DEFAULT_MODEL, "models": models}


def _geometry(request: core.ImageRequest) -> tuple[str | None, str | None, tuple[int, int] | None]:
    sizes = _native_sizes(request.model)
    ratio = getattr(request, "aspect_ratio", None)
    resolution = getattr(request, "resolution", None)
    if ratio is not None and (not isinstance(ratio, str) or ratio not in _NATIVE_SIZES[request.model]):
        raise core.ImageError("Gemini aspect_ratio is not supported by this model")
    if resolution is not None and (not isinstance(resolution, str) or resolution not in RESOLUTIONS):
        raise core.ImageError("Gemini resolution must be 1K or 2K within the service limits")
    if not isinstance(request.size, str):
        raise core.ImageError("Gemini size must be auto or a documented native WIDTHxHEIGHT")
    if request.size.strip().lower() != "auto":
        match = re.fullmatch(r"([0-9]{1,5})[xX]([0-9]{1,5})", request.size.strip())
        if not match:
            raise core.ImageError("Gemini size must be auto or a documented native WIDTHxHEIGHT")
        dimensions = tuple(map(int, match.groups()))
        native = next((key for key, value in sizes.items() if value == dimensions), None)
        if native is None:
            raise core.ImageError("Gemini size is not a supported native size; use aspect_ratio and resolution")
        if (ratio is not None and ratio != native[0]) or (resolution is not None and resolution != native[1]):
            raise core.ImageError("Gemini size conflicts with aspect_ratio or resolution")
        return native[0], native[1], dimensions
    if ratio is None:
        if resolution is not None:
            raise core.ImageError("Gemini resolution requires aspect_ratio to keep geometry explicit")
        return None, None, None
    resolution = resolution or "1K"
    dimensions = sizes.get((ratio, resolution))
    if dimensions is None:
        raise core.ImageError("Gemini aspect_ratio and resolution exceed the service image limits")
    return ratio, resolution, dimensions


def _raster_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate(request: core.ImageRequest) -> None:
    if request.model not in MODELS:
        raise core.ImageError("unsupported Gemini image model")
    if getattr(request, "provider", None) not in (None, "gemini"):
        raise core.ImageError("Gemini model and provider disagree")
    common.validate_common(request, MAX_REFERENCES)
    common.reject_options(request, ("quality", "moderation", "mask", "markup", "progress",
                                    "frame_count", "frame_duration_ms", "output_compression"))
    if request.n != 1:
        raise core.ImageError("Gemini generates one image per request; use a queue for more")
    if request.output_format not in IMAGE_FORMATS:
        raise core.ImageError("Gemini output_format must be PNG, JPEG or WebP")
    if request.complexity is not None and (not isinstance(request.complexity, str) or request.complexity not in THINKING):
        raise core.ImageError("Gemini complexity must be low, medium or high")
    if request.background is not None:
        if request.model != DEFAULT_MODEL or request.background not in core.BACKGROUNDS:
            raise core.ImageError("Gemini background requires Nano Banana 3")
        if request.background == "transparent" and request.output_format == "jpeg":
            raise core.ImageError("Gemini transparent background needs PNG or WebP output")
    if sum(len(ref.data) for ref in request.references) > MAX_INLINE_BYTES:
        raise core.ImageError("Gemini inline references exceed 14 MB combined")
    for ref in request.references:
        if ref.media_type not in MIME_TYPES or _raster_mime(ref.data) != ref.media_type:
            raise core.ImageError("Gemini reference MIME type does not match image content")
    _geometry(request)


def _body(request: core.ImageRequest) -> tuple[dict[str, Any], tuple[int, int] | None]:
    ratio, resolution, expected = _geometry(request)
    response_format = {
        "type": "image",
        "delivery": "inline",
        "mime_type": "image/jpeg" if request.output_format == "jpeg" else "image/png",
    }
    if ratio is not None:
        response_format["aspect_ratio"] = ratio
        response_format["image_size"] = resolution
    if request.background is not None:
        response_format["background"] = request.background
    inputs = [{"type": "text", "text": request.prompt}]
    inputs.extend({
        "type": "image",
        "mime_type": ref.media_type,
        "data": base64.b64encode(ref.data).decode("ascii"),
    } for ref in request.references)
    body = {"model": request.model, "input": inputs, "response_format": response_format, "store": False}
    if request.complexity is not None:
        body["generation_config"] = {"thinking_level": THINKING[request.complexity]}
    return body, expected


# Preserve only documented counters and complete, recognized modality breakdowns.
# Never infer a partial price from malformed or unknown provider metadata.
_USAGE_COUNTERS = (
    "total_input_tokens", "initial_input_tokens", "total_cached_tokens",
    "total_output_tokens", "total_tool_use_tokens", "total_thought_tokens", "total_tokens",
)
_USAGE_BREAKDOWNS = (
    "input_tokens_by_modality", "output_tokens_by_modality",
    "cached_tokens_by_modality", "tool_use_tokens_by_modality",
)
_MODALITIES = ("text", "image", "audio", "video", "document")


def _valid_count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 10**18


def _modality_counts(rows: Any) -> dict[str, int] | None:
    if not isinstance(rows, list) or len(rows) > len(_MODALITIES):
        return None
    counts: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        modality, count = row.get("modality"), row.get("tokens")
        if (not isinstance(modality, str) or modality not in _MODALITIES
                or modality in counts or not _valid_count(count)):
            return None
        counts[modality] = count
    return counts


def _usage(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result = {key: value[key] for key in _USAGE_COUNTERS if _valid_count(value.get(key))}
    for key in _USAGE_BREAKDOWNS:
        counts = _modality_counts(value.get(key))
        if counts is not None:
            result[key] = counts
    return result

def _output_image(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("status") != "completed" or not isinstance(payload.get("steps"), list):
        raise core.ImageError("Gemini did not complete the image request")
    images = []
    for step in payload["steps"]:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        parts = step.get("content")
        if not isinstance(parts, list):
            raise core.ImageError("Gemini returned malformed model output")
        images.extend(part for part in parts if isinstance(part, dict) and part.get("type") == "image")
    if len(images) != 1:
        raise core.ImageError("Gemini did not return exactly one final image")
    return images[0]


def generate(api_key: str, request: core.ImageRequest) -> core.Generation:
    validate(request)
    if not isinstance(api_key, str) or not api_key or "\r" in api_key or "\n" in api_key:
        raise core.ImageError("Gemini API key is not configured")
    body, expected = _body(request)
    payload, request_id = common.post_json(
        ENDPOINT,
        body,
        {"x-goog-api-key": api_key, "Api-Revision": API_REVISION},
    )
    usage = _usage(payload.get("usage"))
    try:
        output = _output_image(payload)
        mime = output.get("mime_type")
        data = common.decode_base64(output.get("data"))
        actual_mime = _raster_mime(data)
        if (actual_mime not in ("image/png", "image/jpeg")
                or ("mime_type" in output and mime != actual_mime)):
            raise core.ImageError("Gemini returned an invalid image MIME type")
        image = common.decode_raster(data, request, expected)
    except core.ImageError as exc:
        raise core.ImageError(str(exc), usage=usage) from exc
    interaction_id = payload.get("id")
    return core.Generation(
        images=(image,),
        request_id=interaction_id if isinstance(interaction_id, str) and interaction_id.isprintable() and len(interaction_id) <= 256 else request_id,
        usage=usage,
    )
