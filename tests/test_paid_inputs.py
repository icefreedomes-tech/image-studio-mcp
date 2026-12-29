"""Validate intent at the MCP boundary before spending or sending a reference."""
import base64

import pytest

from test_app import MCP_HEADERS, PASSWORD, bearer, fake_image
from test_release import invoke
from test_router import as_json, error, routed


@pytest.mark.parametrize("tool", ["edit_image", "generate_image", "queue_images"])
def test_unknown_arguments_never_choose_default_provider(routed, tool):
    client, calls, fake, _, encoded = routed
    src = invoke(client, "upload_image", data=encoded)
    args = {"prompt": "revise"}
    if tool != "generate_image":
        args["images"] = [src]
    if tool == "queue_images":
        args = {"items": [args]}
    error(client, tool, provder="gemini", **args)
    assert not calls and not fake.calls
    assert as_json(client, "get_budget")["used"] == 0


def test_queue_tells_caller_why_preflight_failed(routed):
    client, calls, fake, *_ = routed
    message = error(client, "queue_images", items=[{"prompt": "revise", "images": None}])
    assert "images" in message and "null" in message
    assert not calls and not fake.calls


@pytest.mark.parametrize("role", ["mask", "markup"])
def test_edit_provenance_records_only_filename(routed, role):
    client, _, _, _, encoded = routed
    src = invoke(client, "upload_image", data=encoded)
    data = base64.b64encode(fake_image("png", 1024, 1024, True).data).decode()
    overlay = invoke(client, "upload_image", data=data)
    invoke(client, "edit_image", images=[src], prompt="fix", **{role: overlay})
    event = as_json(client, "get_history", limit=1)[0]
    info = as_json(client, "get_image_info", image=event["result"]["images"][0])
    settings = event["settings"]
    assert settings == info["settings"]
    assert settings["images"] == [src.split("/")[-1]]
    assert settings[role] == overlay.split("/")[-1]
    assert data not in str(settings)


@pytest.mark.parametrize("field", ["provider", "model", "mask", "markup", "profile"])
def test_text_null_is_not_an_omitted_selector_or_link(routed, field):
    client, calls, fake, _, encoded = routed
    src = invoke(client, "upload_image", data=encoded)
    error(client, "edit_image", images=[src], prompt="fix", **{field: "null"})
    assert not calls and not fake.calls
    assert as_json(client, "get_budget")["used"] == 0


def test_paid_schemas_forbid_extras(routed):
    client, *_ = routed
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    tools = client.post("/mcp", headers={**MCP_HEADERS, **bearer(PASSWORD)}, json=body).json()["result"]["tools"]
    schemas = {tool["name"]: tool["inputSchema"] for tool in tools}
    for name in ("generate_image", "edit_image", "queue_images"):
        assert schemas[name].get("additionalProperties") is False


@pytest.mark.parametrize("invalid", [
    {"images": None}, {"n": None}, {"mask": False}, {"mask": ""}, {"markup": "  "}, {"profile": ""},
])
def test_bad_item_rejects_whole_batch_before_spending(routed, invalid):
    client, calls, fake, _, encoded = routed
    src = invoke(client, "upload_image", data=encoded)
    item = {"prompt": "revise", "images": [src], **invalid}
    error(client, "queue_images", items=[{"prompt": "first"}, item])
    error(client, "edit_image", **item)
    assert not calls and not fake.calls
    assert as_json(client, "get_budget")["used"] == 0


def test_generate_rejects_edit_only_input(routed):
    client, calls, fake, _, encoded = routed
    src = invoke(client, "upload_image", data=encoded)
    error(client, "generate_image", images=[src], prompt="fix")
    assert not fake.calls and not calls
    assert as_json(client, "get_budget")["used"] == 0
