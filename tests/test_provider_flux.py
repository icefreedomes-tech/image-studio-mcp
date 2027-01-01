"""Synthetic contracts for the FLUX adapter: no real network or credentials."""
import base64
import io
import json
from dataclasses import replace
from unittest.mock import Mock, call

import pytest
from PIL import Image

from image_mcp import core, provider_flux as flux

TASK_ID = "test-task-1"
POLL = f"https://api.eu.bfl.ai/v1/get_result?id={TASK_ID}"
SAMPLE = "https://delivery.region-1.bfl.ai/generated/image.png?sig=synthetic"
KEY = "synthetic-bfl-key"


def png(width=64, height=64):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "teal").save(buffer, "PNG")
    return buffer.getvalue()


def request(**changes):
    return replace(core.ImageRequest("A simple still life", flux.DEFAULT_MODEL), **changes)


def test_validate_rejects_mismatched_provider():
    with pytest.raises(core.ImageError, match="provider"):
        flux.validate(request(provider="openai"))


def test_decode_raster_composites_transparent_rgba_onto_white_for_jpeg():
    from image_mcp import provider_common

    buf = io.BytesIO()
    Image.new("RGBA", (32, 32), (10, 200, 30, 0)).save(buf, "PNG")
    converted = provider_common.decode_raster(buf.getvalue(), request(output_format="jpeg"))
    with Image.open(io.BytesIO(converted.data)) as out:
        pixel = out.convert("RGB").getpixel((0, 0))
    assert min(pixel) >= 250, pixel


def ready(cost=2.5):
    return {"id": TASK_ID, "status": "Ready", "cost": cost, "result": {"sample": SAMPLE}}


@pytest.fixture
def provider(monkeypatch):
    # Every remote API seam is replaced before the adapter is invoked.
    post = Mock(return_value=({"id": TASK_ID, "polling_url": POLL, "cost": 123.0,
                               "input_mp": 0.25, "output_mp": 1.0}, "req"))
    poll = Mock(side_effect=[
        ({"id": TASK_ID, "status": "Pending"}, ""),
        (ready(), ""),
    ])
    download = Mock(return_value=png())
    monkeypatch.setattr(flux.common, "post_json", post)
    monkeypatch.setattr(flux.common, "get_json", poll)
    monkeypatch.setattr(flux.common, "get_image", download)
    monkeypatch.setattr(flux.time, "sleep", lambda _: None)
    return post, poll, download


def test_generate_contract(provider):
    post, poll, download = provider
    generation = flux.generate(KEY, request(size="64x64"))
    assert generation.request_id == TASK_ID
    assert len(generation.images) == 1
    assert generation.images[0].data == png()
    assert generation.images[0].width == generation.images[0].height == 64
    assert generation.usage == {"input_mp": 0.25, "output_mp": 1.0, "cost_credits": 2.5}
    headers = {"x-key": KEY, "accept": "application/json"}
    post.assert_called_once_with("https://api.bfl.ai/v1/flux-2-pro",
                                 {"prompt": "A simple still life", "output_format": "png",
                                  "width": 64, "height": 64}, headers)
    assert poll.call_args_list == [call(POLL, headers, allowed_hosts=("api.eu.bfl.ai",), timeout=30)] * 2
    download.assert_called_once_with(SAMPLE, allowed_hosts=("delivery.region-1.bfl.ai",), timeout=30)
    # Neither task URLs nor any credential are retained alongside images and cost.
    assert "example" not in repr(generation.usage)
    assert "synthetic" not in repr(generation.usage)


@pytest.mark.parametrize("model,cap", [(flux.MODELS[0], 8), (flux.MODELS[1], 4)])
def test_edit_reference_mapping(provider, model, cap):
    post, _, _ = provider
    files = tuple(core.Reference(png(64, 64), f"ref{i}.png", "image/png") for i in range(cap))
    output = flux.generate(KEY, request(model=model, references=files, output_format="jpeg"))
    assert output.images[0].extension == "jpeg"
    endpoint, body, _ = post.call_args.args
    assert endpoint == f"https://api.bfl.ai/v1/{model}"
    assert "width" not in body and "height" not in body
    for i, reference in enumerate(files, 1):
        field = "input_image" if i == 1 else f"input_image_{i}"
        assert body[field].startswith(f"data:{reference.media_type};base64,")
        assert base64.b64decode(body[field].split(',', 1)[1], validate=True) == reference.data
    with pytest.raises(core.ImageError):
        flux.validate(request(model=model, references=files + (files[0],)))


@pytest.mark.parametrize("changes", [
    {"model": "flux-unknown"}, {"prompt": ""}, {"prompt": "x" * 32001},
    {"n": 2}, {"n": True}, {"n": 0}, {"size": "64x65"}, {"size": "63x64"},
    {"size": "4096x1024"}, {"size": "3840x3840"}, {"size": "auto;bad"},
    {"size": None}, {"size": "9" * 10000 + "x64"}, {"output_format": "svg"},
    {"output_format": "gif"}, {"quality": "high"}, {"complexity": "low"},
    {"background": "transparent"}, {"output_compression": 90}, {"moderation": "auto"},
    {"frame_count": 2}, {"frame_duration_ms": 100}, {"aspect_ratio": "1:1"},
    {"resolution": "2K"}, {"progress": lambda _: None},
    {"references": (core.Reference(b"bad", "bad.png", "image/png"),)},
    {"references": (core.Reference(b"x" * (core.MAX_REFERENCE_BYTES + 1), "large.png", "image/png"),)},
])
def test_bad_options_rejected_before_provider_paid_request(provider, changes):
    post, poll, download = provider
    with pytest.raises(core.ImageError):
        flux.generate(KEY, request(**changes))
    post.assert_not_called()
    poll.assert_not_called()
    download.assert_not_called()


def test_mask_and_markup_rejected_before_paid_request(provider):
    post, _, _ = provider
    reference = core.Reference(png(), "mask.png", "image/png")
    for option in ("mask", "markup"):
        with pytest.raises(core.ImageError):
            flux.generate(KEY, request(**{option: reference}))
    post.assert_not_called()


@pytest.mark.parametrize("meta", [
    {"id": TASK_ID}, {"id": ""}, {"id": 123, "polling_url": POLL},
    {"id": TASK_ID, "polling_url": "http://api.bfl.ai/v1/get_result?id=test-task-1"},
    {"id": TASK_ID, "polling_url": "https://unknown.example/v1/get_result?id=test-task-1"},
    {"id": TASK_ID, "polling_url": "https://api.bfl.ai.example/v1/get_result?id=test-task-1"},
    {"id": TASK_ID, "polling_url": "https://api.bfl.ai@unknown.example/v1/get_result?id=test-task-1"},
    {"id": TASK_ID, "polling_url": "https://api.bfl.ai/v1/other?id=test-task-1"},
    {"id": TASK_ID, "polling_url": "https://api.bfl.ai/v1/get_result?id=other-task"},
    {"id": TASK_ID, "polling_url": POLL + "&id=other-task"},
    {"id": TASK_ID, "polling_url": POLL + "#fragment"},
])
def test_invalid_polling_url_never_followed(provider, meta):
    post, poll, download = provider
    post.return_value = (meta, "")
    with pytest.raises(core.ImageError):
        flux.generate(KEY, request())
    assert post.call_count == 1
    poll.assert_not_called()
    download.assert_not_called()


@pytest.mark.parametrize("url", [
    "http://delivery.bfl.ai/file", "https://delivery.bfl.ai.example/file",
    "https://delivery.region.bfl.ai@evil.example/file",
    "https://delivery.bfl.ai:8443/file", "https://delivery.bfl.ai/\nfile",
    "https://delivery.bfl.ai", "https://api.bfl.ai/file",
    "https://delivery.region.bfl.ai/file#fragment", None,
])
def test_invalid_delivery_url_never_downloaded(provider, url):
    post, poll, download = provider
    value = ready()
    value["result"]["sample"] = url
    poll.side_effect = [(value, "")]
    with pytest.raises(core.ImageError) as caught:
        flux.generate(KEY, request())
    assert KEY not in str(caught.value)
    assert post.call_count == 1
    download.assert_not_called()


@pytest.mark.parametrize("status", ["Error", "Failed", "Request Moderated", "Content Moderated",
                                    "Task not found", "No Card Generated", "unexpected", [], None])
def test_terminal_or_invalid_status_no_download_no_retry(provider, status):
    post, poll, download = provider
    poll.side_effect = [({"id": TASK_ID, "status": status, "details": "PRIVATE"}, "")]
    with pytest.raises(core.ImageError) as caught:
        flux.generate(KEY, request())
    assert "PRIVATE" not in str(caught.value)
    assert post.call_count == poll.call_count == 1
    download.assert_not_called()


def test_returned_regional_cluster_is_used_without_host_rewriting(provider):
    post, poll, _ = provider
    cluster_url = f"https://api.us1.bfl.ai/v1/get_result?id={TASK_ID}"
    post.return_value = ({"id": TASK_ID, "polling_url": cluster_url}, "")
    flux.generate(KEY, request())
    assert all(item.args[0] == cluster_url and item.kwargs["allowed_hosts"] == ("api.us1.bfl.ai",)
               for item in poll.call_args_list)

def test_polling_requires_same_task_id(provider):
    post, poll, download = provider
    poll.side_effect = [({"id": "other-task", "status": "Ready", "result": {"sample": SAMPLE}}, "")]
    with pytest.raises(core.ImageError):
        flux.generate(KEY, request())
    assert post.call_count == 1
    download.assert_not_called()


def test_poll_count_is_bounded_even_if_clock_stalls(provider, monkeypatch):
    post, poll, download = provider
    poll.side_effect = None
    poll.return_value = ({"id": TASK_ID, "status": "Generating"}, "")
    monkeypatch.setattr(flux, "MAX_POLLS", 3)
    with pytest.raises(core.ImageError, match="timed out"):
        flux.generate(KEY, request())
    assert post.call_count == 1
    assert poll.call_count == 3
    download.assert_not_called()


@pytest.mark.parametrize("value", [None, -1, True, "2", float("nan"), float("inf"), 10 ** 400])
def test_missing_or_invalid_cost_is_unpriced_not_estimated(provider, value):
    _, poll, _ = provider
    poll.side_effect = [(ready(value), "")]
    assert "cost_credits" not in flux.generate(KEY, request()).usage


def test_zero_settled_cost_is_valid(provider):
    _, poll, _ = provider
    poll.side_effect = [(ready(0), "")]
    assert flux.generate(KEY, request()).usage["cost_credits"] == 0


@pytest.mark.parametrize("image", [b"invalid raster", png(64, 80)])
def test_invalid_or_wrong_dimensions_fail_without_resubmit(provider, image):
    post, _, download = provider
    download.return_value = image
    with pytest.raises(core.ImageError):
        flux.generate(KEY, request(size="64x64"))
    assert post.call_count == 1


def test_capabilities_json_serializable():
    capabilities = flux.capabilities()
    json.dumps(capabilities)
    assert set(capabilities["models"]) == set(flux.MODELS)
    assert capabilities["default_model"] == flux.DEFAULT_MODEL


@pytest.mark.parametrize("kind, extension, mime", [("JPEG", "jpg", "image/jpeg"), ("WEBP", "webp", "image/webp"), ("PNG", "png", "image/png")])
def test_data_uri_reference_preserves_actual_mime(provider, kind, extension, mime):
    post, _, _ = provider
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "teal").save(buffer, kind)
    reference = core.Reference(buffer.getvalue(), f"ref.{extension}", mime)
    flux.generate(KEY, request(references=(reference,)))
    encoded = post.call_args.args[1]["input_image"]
    assert encoded == f"data:{mime};base64," + base64.b64encode(reference.data).decode("ascii")


@pytest.mark.parametrize("failure", ["invalid-raster", "wrong-dimensions", "download-error", "bad-url"])
def test_settled_credit_survives_output_failure(provider, failure):
    post, poll, download = provider
    if failure == "invalid-raster":
        download.return_value = b"bad image"
    elif failure == "wrong-dimensions":
        download.return_value = png(64, 80)
    elif failure == "download-error":
        download.side_effect = core.ImageError("provider request failed")
    else:
        value = ready()
        value["result"]["sample"] = None
        poll.side_effect = [(value, "")]
    with pytest.raises(core.ImageError) as caught:
        flux.generate(KEY, request(size="64x64"))
    assert caught.value.usage == {"input_mp": 0.25, "output_mp": 1.0, "cost_credits": 2.5}
    assert post.call_count == 1
    assert KEY not in str(caught.value) and SAMPLE not in str(caught.value)


@pytest.mark.parametrize("status", ["Error", "Content Moderated", "Request Moderated"])
def test_terminal_settled_credit_survives_failure(provider, status):
    post, poll, download = provider
    poll.side_effect = [({"id": TASK_ID, "status": status, "cost": 0.5}, "")]
    with pytest.raises(core.ImageError) as caught:
        flux.generate(KEY, request())
    assert caught.value.usage["cost_credits"] == 0.5
    assert post.call_count == poll.call_count == 1
    download.assert_not_called()


def test_poll_deadline_shortens_network_timeout_and_accepts_completed_result(provider, monkeypatch):
    post, poll, download = provider
    monkeypatch.setattr(flux, "POLL_TIMEOUT", 2.0)
    # Start at t=0, 0 before sleeping, then 1s remains after the interval.
    clock = iter((0.0, 0.0, 1.0, 2.1, 2.1))
    monkeypatch.setattr(flux.time, "monotonic", lambda: next(clock, 2.1))
    poll.side_effect = [(ready(), "")]
    result = flux.generate(KEY, request())
    assert result.usage["cost_credits"] == 2.5
    poll.assert_called_once_with(POLL, {"x-key": KEY, "accept": "application/json"},
                                 allowed_hosts=("api.eu.bfl.ai",), timeout=1.0)
    assert post.call_count == download.call_count == 1


def test_poll_does_not_start_new_get_after_deadline(provider, monkeypatch):
    post, poll, download = provider
    monkeypatch.setattr(flux, "POLL_TIMEOUT", 2.0)
    clock = iter((0.0, 0.0, 1.0, 2.1, 2.1))
    monkeypatch.setattr(flux.time, "monotonic", lambda: next(clock, 2.1))
    poll.side_effect = [({"id": TASK_ID, "status": "Generating"}, "")]
    with pytest.raises(core.ImageError, match="timed out"):
        flux.generate(KEY, request())
    assert post.call_count == poll.call_count == 1
    download.assert_not_called()


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504, None])
def test_retryable_poll_error_retries_get_not_submission(provider, status):
    post, poll, download = provider
    poll.side_effect = [core.ImageError("transient", status_code=status, retryable=True),
                        (ready(), "")]
    result = flux.generate(KEY, request())
    assert result.usage["cost_credits"] == 2.5
    assert post.call_count == download.call_count == 1 and poll.call_count == 2


def test_nonretryable_poll_error_aborts_without_duplicate_submission(provider):
    post, poll, download = provider
    poll.side_effect = core.ImageError("forbidden", status_code=403, retryable=False)
    with pytest.raises(core.ImageError, match="forbidden"):
        flux.generate(KEY, request())
    assert post.call_count == poll.call_count == 1
    download.assert_not_called()


def test_retryable_delivery_error_retries_get_only(provider):
    post, poll, download = provider
    download.side_effect = [core.ImageError("temporary", status_code=503, retryable=True), png()]
    generation = flux.generate(KEY, request())
    assert generation.usage["cost_credits"] == 2.5
    assert post.call_count == 1 and download.call_count == 2
    for item in download.call_args_list:
        assert item.args == (SAMPLE,) and item.kwargs["allowed_hosts"] == ("delivery.region-1.bfl.ai",)
        assert 0 < item.kwargs["timeout"] <= 30


def test_delivery_retry_bound_preserves_cost_on_final_failure(provider):
    post, poll, download = provider
    download.side_effect = core.ImageError("temporary", status_code=503, retryable=True)
    with pytest.raises(core.ImageError) as caught:
        flux.generate(KEY, request())
    assert caught.value.usage["cost_credits"] == 2.5
    assert post.call_count == 1 and download.call_count == flux.MAX_DOWNLOAD_ATTEMPTS


def test_retryable_poll_error_still_obeys_poll_limit(provider, monkeypatch):
    post, poll, download = provider
    monkeypatch.setattr(flux, "MAX_POLLS", 3)
    poll.side_effect = core.ImageError("temporary", status_code=503, retryable=True)
    with pytest.raises(core.ImageError, match="timed out"):
        flux.generate(KEY, request())
    assert post.call_count == 1 and poll.call_count == 3
    download.assert_not_called()
