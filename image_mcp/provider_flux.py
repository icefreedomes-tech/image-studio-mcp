"""Black Forest Labs FLUX.2 adapter for stable image generation/editing.

API contracts:
https://docs.bfl.ai/api-reference/models/generate-or-edit-an-image-with-flux2-%5Bpro%5D
https://docs.bfl.ai/api-reference/models/generate-or-edit-an-image-with-flux2-%5Bklein%5D-9b
https://docs.bfl.ai/api-reference/utility/get-result
https://docs.us.bfl.ai/api_integration/integration_guidelines
https://docs.bfl.ai/cookbook/video_start_from_images

Submit once, poll the documented result URL, then fetch the image immediately.
Signed delivery URLs expire; never persist or expose them to MCP clients.
"""
from __future__ import annotations

import base64
import math
import re
import time
from urllib.parse import parse_qs, urlsplit

from . import core, provider_common as common

MODELS = ("flux-2-pro", "flux-2-klein-9b")
DEFAULT_MODEL = MODELS[0]
_MAX_REFERENCES = {MODELS[0]: 8, MODELS[1]: 4}
_API_BASE = "https://api.bfl.ai/v1"
_POLL_HOST = re.compile(r"api(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?\.bfl\.ai")
_DELIVERY_HOST = re.compile(r"delivery(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?\.bfl\.ai")
_TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,256}")
MAX_PIXELS = 4 * 1024 * 1024
POLL_TIMEOUT = 120
POLL_INTERVAL = 1.0
MAX_POLLS = 120
DELIVERY_TIMEOUT = 60
MAX_DOWNLOAD_ATTEMPTS = 3
_PENDING = {"Pending", "Reasoning", "Generating"}
_FAILED = {"Task not found", "Request Moderated", "Content Moderated", "No Card Generated", "Error", "Failed"}
_UNSUPPORTED = ("quality", "complexity", "background", "output_compression", "moderation",
                "frame_count", "frame_duration_ms", "mask", "markup", "progress",
                "aspect_ratio", "resolution")


def capabilities() -> dict:
    return {
        "provider": "flux", "default_model": DEFAULT_MODEL,
        "models": {model: {"max_references": limit, "generation": True, "editing": True,
                           "n": 1, "output_formats": ["png", "jpeg", "webp"],
                           "size": "auto or WIDTHxHEIGHT, sides divisible by 16, "
                                   "at least 64px and at most 3840px, up to 4,194,304 pixels",
                           "unsupported": list(_UNSUPPORTED)}
                   for model, limit in _MAX_REFERENCES.items()},
    }


def _dimensions(size: str) -> tuple[int, int] | None:
    if isinstance(size, str) and size.strip().lower() == "auto":
        return None
    match = re.fullmatch(r"(\d{1,4})[xX](\d{1,4})", size.strip()) if isinstance(size, str) else None
    if not match:
        raise core.ImageError("FLUX size must be auto or WIDTHxHEIGHT")
    width, height = (int(value) for value in match.groups())
    if (min(width, height) < 64 or max(width, height) > core.MAX_EDGE
            or width % 16 or height % 16 or width * height > MAX_PIXELS):
        raise core.ImageError("FLUX size exceeds the studio dimension limits")
    return width, height


def validate(request: core.ImageRequest) -> None:
    if request.model not in MODELS:
        raise core.ImageError("unsupported FLUX model")
    if getattr(request, "provider", None) not in (None, "flux"):
        raise core.ImageError("FLUX model and provider disagree")
    common.validate_common(request, max_references=_MAX_REFERENCES[request.model])
    common.reject_options(request, _UNSUPPORTED)
    if request.n != 1:
        raise core.ImageError("FLUX supports one image per request; use a batch for multiple images")
    _dimensions(request.size)


def _body(request: core.ImageRequest, dimensions: tuple[int, int] | None) -> dict:
    payload = {"prompt": request.prompt, "output_format": request.output_format}
    if dimensions is not None:
        payload.update(width=dimensions[0], height=dimensions[1])
    for index, reference in enumerate(request.references, start=1):
        field = "input_image" if index == 1 else f"input_image_{index}"
        encoded = base64.b64encode(reference.data).decode("ascii")
        payload[field] = f"data:{reference.media_type};base64,{encoded}"
    return payload


def _url(value):
    """Only parse clean, unambiguous HTTPS URLs; never echo provider URLs."""
    if not isinstance(value, str) or not value or len(value) > 16384:
        raise core.ImageError("FLUX returned an invalid URL")
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise core.ImageError("FLUX returned an invalid URL")
    try:
        parts = urlsplit(value)
        if (parts.scheme != "https" or not parts.hostname or parts.netloc != parts.hostname
                or parts.fragment):
            raise ValueError
        return parts
    except ValueError as exc:
        raise core.ImageError("FLUX returned an invalid URL") from exc


def _poll_url(meta: dict) -> tuple[str, str, str]:
    task_id = meta.get("id")
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        raise core.ImageError("FLUX response missing a valid task ID")
    url = meta.get("polling_url")
    parts = _url(url)
    try:
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise core.ImageError("FLUX returned an invalid polling URL") from exc
    if (not _POLL_HOST.fullmatch(parts.hostname) or parts.path != "/v1/get_result"
            or query != {"id": [task_id]}):
        raise core.ImageError("FLUX returned an unsupported polling URL")
    return task_id, url, parts.hostname


def _poll_ready(url: str, host: str, task_id: str, headers: dict) -> dict:
    deadline = time.monotonic() + POLL_TIMEOUT
    for _ in range(MAX_POLLS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(POLL_INTERVAL, remaining))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            state, _ = common.get_json(url, headers, allowed_hosts=(host,), timeout=min(remaining, 30))
        except core.ImageError as error:
            if not getattr(error, "retryable", False):
                raise
            continue  # GET only; the paid submission is never repeated.
        if state.get("id") != task_id:
            raise core.ImageError("FLUX polling returned another task ID")
        status = state.get("status")
        # A terminal reply already received is useful even if the read ended late.
        if status == "Ready" or (isinstance(status, str) and status in _FAILED):
            return state
        if not isinstance(status, str) or status not in _PENDING:
            raise core.ImageError("FLUX returned an unknown task status")
    raise core.ImageError("FLUX result timed out; request was submitted once, not retried")


def _sample(state: dict) -> bytes:
    result = state.get("result")
    url = result.get("sample") if isinstance(result, dict) else None
    parts = _url(url)
    if not _DELIVERY_HOST.fullmatch(parts.hostname) or not parts.path or parts.path == "/":
        raise core.ImageError("FLUX returned an unsupported delivery URL")
    # No API key or other authorization headers when downloading the public signed result.
    deadline = time.monotonic() + DELIVERY_TIMEOUT
    for attempt in range(MAX_DOWNLOAD_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            return common.get_image(url, allowed_hosts=(parts.hostname,), timeout=min(remaining, 30))
        except core.ImageError as error:
            if not getattr(error, "retryable", False) or attempt + 1 == MAX_DOWNLOAD_ATTEMPTS:
                raise
            time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
    raise core.ImageError("FLUX delivery read timed out")


def _valid_number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _usage(meta: dict, state: dict) -> dict:
    """Only final settled credits count as known cost; initial cost can be an estimate."""
    usage = {}
    for key in ("input_mp", "output_mp"):
        value = meta.get(key)
        if _valid_number(value):
            usage[key] = value
    value = state.get("cost")
    if _valid_number(value):
        usage["cost_credits"] = value
    return usage


def generate(api_key: str, request: core.ImageRequest) -> core.Generation:
    validate(request)
    if not isinstance(api_key, str) or not api_key.strip():
        raise core.ImageError("BFL_API_KEY is not configured")
    dimensions = _dimensions(request.size)
    headers = {"x-key": api_key, "accept": "application/json"}
    meta, _ = common.post_json(f"{_API_BASE}/{request.model}", _body(request, dimensions), headers)
    task_id, url, host = _poll_url(meta)
    state = _poll_ready(url, host, task_id, headers)
    usage = _usage(meta, state)
    if state["status"] != "Ready":
        raise core.ImageError(f"FLUX generation stopped: {state['status']}", usage=usage)
    try:
        image = common.decode_raster(_sample(state), request, expected=dimensions)
        if image.width * image.height > MAX_PIXELS:
            raise core.ImageError("FLUX output exceeds the studio pixel limit")
    except core.ImageError as error:
        raise core.ImageError(f"FLUX generation completed but output could not be retrieved: {error}", usage=usage) from error
    return core.Generation((image,), task_id, usage)
