"""Price only coherent image usage from the provider."""
import base64

import pytest

from image_mcp import core
from test_app import fake_image, make_client, make_config
from test_release import invoke
from test_router import as_json


@pytest.mark.parametrize("changes", [
    {"input_tokens": 5000, "total_tokens": 5020},
    {"total_tokens": 900},
    {"total_tokens": "unknown"},
    {"input_tokens": 12.0},
    {"input_tokens": False},
    {"output_tokens_details": "unknown"},
    {"output_tokens_details": {"text_tokens": 5, "image_tokens": 20}},
])
def test_conflicting_usage_keeps_image_unpriced(tmp_path, monkeypatch, changes):
    raw = fake_image("png", 48, 48, False).data
    item = {"b64_json": base64.b64encode(raw).decode()}
    usage = {"input_tokens": 12, "input_tokens_details": {"text_tokens": 10, "image_tokens": 2},
             "output_tokens": 20, "total_tokens": 32, **changes}
    monkeypatch.setattr(core, "post", lambda *args: ({"data": [item], "usage": usage}, "fixture"))
    with make_client(make_config(tmp_path), core.generate) as client:
        summary = invoke(client, "generate_image", prompt="catalog")
        assert "Image ready" in summary and "Estimated USD" not in summary
        row, = as_json(client, "get_history")
        assert row["status"] == "done" and row["estimated_usd"] is None
        totals = as_json(client, "get_usage")
        assert totals["attempted_images"] == totals["unpriced_calls"] == 1
        assert totals["estimated_usd"] is None
        assert totals["by_provider"]["openai"]["estimated_usd"] is None


@pytest.mark.parametrize("total,expected", [(900, None), (32, .000666)])
def test_decode_error_preserves_late_pricing_counters(tmp_path, monkeypatch, total, expected):
    from test_router import error

    usage = {"input_tokens_details": {"text_tokens": 10, "image_tokens": 2}, "output_tokens": 20,
             **{f"extra{i}": i for i in range(62)}, "total_tokens": total}
    monkeypatch.setattr(core, "post", lambda *args: ({"data": [], "usage": usage}, "fixture"))
    with make_client(make_config(tmp_path), core.generate) as client:
        error(client, "generate_image", prompt="catalog")
        row, = as_json(client, "get_history")
        assert row["status"] == "failed" and row["estimated_usd"] == expected
        assert row["result"]["usage"]["total_tokens"] == total
        assert len(row["result"]["usage"]) <= 64
        assert as_json(client, "get_usage")["unpriced_calls"] == int(expected is None)
