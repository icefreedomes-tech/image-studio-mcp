"""What a client learns before it invokes any tool."""

from test_app import MCP_HEADERS, PASSWORD, FakeGenerator, bearer, make_client, make_config


def test_discovery_describes_effects_and_external_calls(tmp_path):
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        response = client.post(
            "/mcp", headers={**MCP_HEADERS, **bearer(PASSWORD)},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    tools = {t["name"]: t for t in response.json()["result"]["tools"]}
    read = {
        "list_profiles", "list_models", "list_providers", "get_job", "get_image_info",
        "get_image_preview", "get_storage", "get_history", "get_usage", "get_budget",
    }
    paid = {"generate_image", "edit_image", "queue_images"}
    destructive = {"cancel_job", "delete_image", "revoke_sessions", "revoke_project_keys"}
    assert tools.keys() == read | paid | destructive | {"upload_image"}
    for name, tool in tools.items():
        hints = tool.get("annotations", {})
        assert hints.get("readOnlyHint") is (name in read), name
        assert hints.get("openWorldHint") is (name in paid), name
        if name not in read:
            assert hints["destructiveHint"] is (name in destructive or name in paid), name
            assert hints["idempotentHint"] is (name in {"cancel_job", "delete_image", "revoke_project_keys"}), name
        description = tool["description"].lower()
        if name in paid:
            assert all(word in description for word in ("paid", "provider", "history", "attempt")), name
        if "confirm" in tool["inputSchema"]["properties"]:
            assert "confirm" in description, name
        if name.startswith("revoke_"):
            assert "owner" in description, name
    assert "accounting" in tools["delete_image"]["description"].lower()
    assert "storage" in tools["upload_image"]["description"].lower()
    assert "original" in tools["edit_image"]["description"].lower()
