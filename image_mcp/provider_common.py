"""Shared, bounded HTTP and raster contracts for explicitly selected providers."""
from __future__ import annotations

import base64
import binascii
import io
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageOps, UnidentifiedImageError

from . import core


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_url(endpoint: str, allowed_hosts: tuple[str, ...]) -> None:
    try:
        if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 16384 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in endpoint):
            raise ValueError
        parsed = urllib.parse.urlsplit(endpoint)
        if (parsed.scheme != "https" or parsed.hostname not in allowed_hosts
                or parsed.port not in (None, 443) or parsed.username is not None
                or parsed.password is not None or parsed.fragment or "\\" in endpoint):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise core.ImageError("provider returned an unsupported HTTPS endpoint") from exc


def _read(endpoint, headers, *, data=None, allowed_hosts, limit, timeout=core.TIMEOUT_SECONDS):
    _check_url(endpoint, allowed_hosts)
    request = urllib.request.Request(endpoint, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise core.ImageError("provider response exceeds the size limit")
            request_id = response.headers.get("x-request-id", "") or ""
            return raw, request_id[:256] if request_id.isprintable() else ""
    except urllib.error.HTTPError as exc:
        raise core.ImageError(f"provider request failed (HTTP {exc.code})", status_code=exc.code, retryable=exc.code in (429, 500, 502, 503, 504)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise core.ImageError("provider request failed or timed out", retryable=True) from None


def _json(raw):
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise core.ImageError("provider returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise core.ImageError("provider returned an unexpected JSON shape")
    return payload


def post_json(endpoint, payload, headers):
    # POST destinations are constants selected by adapters, never model input.
    data = json.dumps(payload, allow_nan=False).encode()
    if len(data) > 70 * 1024**2:
        raise core.ImageError('provider request exceeds the size limit')
    raw, request_id = _read(endpoint, {**headers, "Content-Type": "application/json"},
                            data=data,
                            allowed_hosts=("generativelanguage.googleapis.com", "api.grok.com", "api.x.ai", "api.bfl.ai"),
                            limit=core.MAX_PROVIDER_BODY_BYTES)
    return _json(raw), request_id


def get_json(endpoint, headers, allowed_hosts, timeout=30):
    raw, request_id = _read(endpoint, headers, allowed_hosts=tuple(allowed_hosts),
                            limit=1024**2, timeout=timeout)
    return _json(raw), request_id


def get_image(endpoint, allowed_hosts, timeout=30):
    raw, _ = _read(endpoint, {}, allowed_hosts=tuple(allowed_hosts), limit=core.MAX_OUTPUT_BYTES, timeout=timeout)
    return raw


def validate_common(request: core.ImageRequest, max_references: int, min_reference_edge=0, min_reference_pixels=0) -> None:
    if not isinstance(request.prompt, str) or not request.prompt.strip() or len(request.prompt) > 32000:
        raise core.ImageError("prompt must contain 1-32000 characters")
    if type(request.n) is not int or not 1 <= request.n <= core.MAX_IMAGES_PER_CALL:
        raise core.ImageError("n must be between 1 and 10")
    if request.output_format not in ("png", "jpeg", "webp"):
        raise core.ImageError("this provider supports still PNG, JPEG or WebP output only")
    if len(request.references) > max_references:
        raise core.ImageError(f"at most {max_references} reference images for this model")
    if sum(len(ref.data) for ref in request.references) > core.MAX_TOTAL_REFERENCE_BYTES:
        raise core.ImageError("total reference bytes exceed 48 MiB")
    for ref in request.references:
        native, dimensions, _ = core._inspect(ref, "input image")
        if min(dimensions) < min_reference_edge or dimensions[0] * dimensions[1] < min_reference_pixels:
            raise core.ImageError('input image is below provider minimum dimensions')
        if core.MEDIA_TYPES.get(native.lower()) != ref.media_type:
            raise core.ImageError("reference image media type does not match actual image")


def reject_options(request, names):
    for name in names:
        if getattr(request, name, None) is not None:
            raise core.ImageError(f"{name} is not supported by this provider/model")


def decode_base64(value):
    if not isinstance(value, str) or not value or len(value) > core.MAX_OUTPUT_BYTES * 4 // 3 + 4:
        raise core.ImageError("provider returned missing or oversized base64 image")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise core.ImageError("provider returned invalid base64 image") from exc
    if not data or len(data) > core.MAX_OUTPUT_BYTES:
        raise core.ImageError("provider returned missing or oversized image")
    return data


def decode_raster(data: bytes, request: core.ImageRequest, expected=None, claimed_mime=None) -> core.GeneratedImage:
    if not isinstance(data, bytes) or not data or len(data) > core.MAX_OUTPUT_BYTES:
        raise core.ImageError("provider returned missing or oversized image")
    fmt = request.output_format
    if fmt not in ("png", "jpeg", "webp"):
        raise core.ImageError("unsupported output format")
    try:
        with Image.open(io.BytesIO(data)) as image:
            if (image.format not in ("PNG", "JPEG", "WEBP") or getattr(image, "n_frames", 1) != 1
                    or image.width * image.height > core.MAX_PIXELS or max(image.size) > core.MAX_EDGE):
                raise core.ImageError("provider returned unsupported image format or dimensions")
            if claimed_mime is not None and core.MEDIA_TYPES.get(image.format.lower()) != claimed_mime:
                raise core.ImageError("provider image MIME declaration does not match actual image")
            image.load()
            alpha = "A" in image.getbands() or "transparency" in image.info
            alpha_min = image.convert("RGBA").getchannel("A").getextrema()[0] if alpha else 255
            if request.background == "transparent" and alpha_min == 255:
                raise core.ImageError("provider output is not actually transparent")
            if request.background == "opaque" and alpha_min < 255:
                raise core.ImageError("provider output is not actually opaque")
            if image.format != core.PIL_FORMATS[fmt]:
                if request.background == "transparent" and fmt == "jpeg":
                    raise core.ImageError("transparent background cannot be converted to JPEG")
                buffer = io.BytesIO()
                oriented = ImageOps.exif_transpose(image)
                if alpha and fmt == "jpeg":
                    rgba = oriented.convert("RGBA")
                    normalized = Image.new("RGB", rgba.size, (255, 255, 255))
                    normalized.paste(rgba, mask=rgba.getchannel("A"))
                else:
                    normalized = oriented.convert("RGBA" if alpha and fmt != "jpeg" else "RGB")
                normalized.info.clear()
                normalized.save(buffer, format=core.PIL_FORMATS[fmt])
                data = buffer.getvalue()
                if len(data) > core.MAX_OUTPUT_BYTES:
                    raise core.ImageError("converted image exceeds the size limit")
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise core.ImageError("provider returned an unreadable raster image") from exc
    return core._decode_raster(data, fmt, expected, request)


def safe_usage(value, depth=0):
    """Keep bounded numeric usage metadata, never arbitrary provider strings or URLs."""
    if not isinstance(value, dict) or depth > 3:
        return {}
    result = {}
    for key, item in list(value.items())[:64]:
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", key):
            continue
        if isinstance(item, dict):
            result[key] = safe_usage(item, depth + 1)
        elif item is None or (type(item) in (int, float) and abs(item) <= 10**18 and math.isfinite(item)):
            result[key] = item
    return result
