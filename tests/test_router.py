"""MCP boundary tests: one selector, one provider key, shared private ledger."""
import base64
import json
import time
from dataclasses import replace

import pytest

from image_mcp import core, provider_common, provider_flux, provider_gemini, provider_grok
from image_mcp.app import Config, ConfigError
from image_mcp.ledger import estimate, Ledger
from image_mcp.router import Router, default_model
from test_app import PASSWORD, FakeGenerator, bearer, call, fake_image, make_client, make_config, links
from test_release import invoke


def as_json(client, name, **args):
    return json.loads(invoke(client, name, **args))


def error(client, name="generate_image", **args):
    result = call(client, args, bearer(PASSWORD), name).json()["result"]
    assert result["isError"], result
    return result["content"][0]["text"]


@pytest.fixture
def routed(monkeypatch, tmp_path):
    calls = []
    image = fake_image("png", 1024, 1024, False)
    encoded = base64.b64encode(image.data).decode()
    def post(endpoint, payload, headers):
        calls.append((endpoint, payload, headers))
        if endpoint == provider_gemini.ENDPOINT:
            assert headers["x-goog-api-key"] == "gemini-synthetic"
            assert headers["Api-Revision"] == provider_gemini.API_REVISION
            return {"status": "completed", "id": "gemini-test", "steps": [{"type": "model_output", "content": [{"type": "image", "mime_type": "image/png", "data": encoded}]}], "usage": {"total_tokens": 30}}, "g1"
        if endpoint in (provider_grok.GENERATIONS_ENDPOINT, provider_grok.EDITS_ENDPOINT):
            assert headers["Authorization"] == "Bearer grok-synthetic"
            return {"data": [{"b64_json": encoded, "respect_moderation": True} for _ in range(payload["n"])], "usage": {"cost_in_usd_ticks": 250000000}}, "x1"
        if endpoint == "https://api.bfl.ai/v1/flux-2-pro":
            assert headers["x-key"] == "flux-synthetic"
            return {"id": "task-one", "polling_url": "https://api.bfl.ai/v1/get_result?id=task-one"}, "f1"
        raise AssertionError("unexpected provider endpoint")
    def poll(endpoint, headers, allowed_hosts, timeout=30):
        assert headers["x-key"] == "flux-synthetic"
        assert endpoint == "https://api.bfl.ai/v1/get_result?id=task-one"
        assert tuple(allowed_hosts) == ("api.bfl.ai",)
        return {"id": "task-one", "status": "Ready", "cost": 4, "result": {"sample": "https://delivery.bfl.ai/synthetic"}}, "f2"
    def download(endpoint, allowed_hosts, timeout=30):
        assert endpoint == "https://delivery.bfl.ai/synthetic" and tuple(allowed_hosts) == ("delivery.bfl.ai",)
        return image.data
    monkeypatch.setattr(provider_common, "post_json", post)
    monkeypatch.setattr(provider_common, "get_json", poll)
    monkeypatch.setattr(provider_common, "get_image", download)
    monkeypatch.setattr(provider_flux, "POLL_INTERVAL", 0)
    config = make_config(tmp_path, gemini_api_key="gemini-synthetic", xai_api_key="grok-synthetic", bfl_api_key="flux-synthetic")
    fake = FakeGenerator()
    with make_client(config, fake) as client:
        yield client, calls, fake, config, encoded


def test_four_providers_route_without_key_or_prompt_leak_and_costs(routed):
    client, calls, fake, cfg, _ = routed
    providers = as_json(client, "list_providers")
    assert set(providers) == {"openai", "gemini", "grok", "flux"}
    assert all(value["configured"] for value in providers.values())
    assert all(set(value["models"]) == set(value["capabilities"]) for value in providers.values())
    assert "synthetic" not in json.dumps(providers)
    assert len(as_json(client, "list_models")) == 9
    invoke(client, "generate_image", prompt="first")
    invoke(client, "generate_image", prompt="second", provider="gemini", aspect_ratio="1:1", resolution="1K")
    invoke(client, "generate_image", prompt="third", model=provider_grok.DEFAULT_MODEL, n=2)
    invoke(client, "generate_image", prompt="fourth", provider="flux", size="1024x1024")
    assert len(fake.calls) == 1 and fake.calls[0].model == core.MODELS[0]
    assert [entry[0] for entry in calls] == [provider_gemini.ENDPOINT, provider_grok.GENERATIONS_ENDPOINT, "https://api.bfl.ai/v1/flux-2-pro"]
    budget = as_json(client, "get_budget")
    assert budget["used"] == 5
    usage = as_json(client, "get_usage")
    assert usage["attempted_images"] == 5 and usage["unpriced_calls"] == 2
    assert usage["estimated_usd"] == pytest.approx(.065)
    assert usage["by_provider"]["grok"]["attempted_images"] == 2
    assert usage["by_provider"]["gemini"]["unpriced_calls"] == 1
    assert {row["settings"]["provider"] for row in as_json(client, "get_history")} == set(providers)


@pytest.mark.parametrize("args", [
    {"provider": "gemini", "model": provider_grok.DEFAULT_MODEL},
    {"provider": "bad"}, {"model": "unknown"}, {"provider": "gemini", "n": 2},
    {"provider": "flux", "profile": "draft"}, {"provider": "openai", "aspect_ratio": "1:1"},
    {"provider": "grok", "size": "1024x1024"}, {"provider": "flux", "size": "10x20"},
])
def test_invalid_choice_never_dispatches_or_reserves(routed, args):
    client, calls, fake, _, _ = routed
    error(client, prompt="test", **args)
    assert calls == [] and fake.calls == [] and as_json(client, "get_budget")["used"] == 0


def test_mixed_queue_preflight_and_shared_reference(routed):
    client, calls, fake, _, encoded = routed
    ref = invoke(client, "upload_image", data=encoded, project="catalog")
    assert as_json(client, "get_budget")["used"] == 0
    error(client, "queue_images", project="catalog", items=[{"prompt": "valid", "provider": "grok"}, {"prompt": "invalid", "provider": "gemini", "n": 2}])
    assert calls == [] and as_json(client, "get_budget")["used"] == 0
    error(client, "queue_images", progress=True, items=[{"prompt": "invalid progress", "provider": "flux"}])
    job = invoke(client, "queue_images", project="catalog", items=[
        {"prompt": "first edit", "provider": "gemini", "images": [ref]},
        {"prompt": "second edit", "provider": "grok", "images": [ref]},
        {"prompt": "third edit", "provider": "flux", "images": [ref]}])
    for _ in range(80):
        state = as_json(client, "get_job", job=job)
        if state["status"] in ("completed", "failed"):
            break
        time.sleep(.025)
    assert state["status"] == "completed", state
    assert len(state["results"]) == 3 and as_json(client, "get_budget")["used"] == 3
    assert calls[0][1]["input"][1]["data"]
    assert calls[1][0] == provider_grok.EDITS_ENDPOINT and "image" in calls[1][1]
    assert "input_image" in calls[2][1]
    assert not fake.calls
    assert len(as_json(client, "get_history", project="catalog")) == 4
    error(client, "edit_image", provider="grok", project="other", images=[ref], prompt="private")
    assert len(calls) == 3


def test_failure_is_counted_once_no_fallback(routed, monkeypatch):
    client, calls, fake, _, _ = routed
    def fail(endpoint, payload, headers):
        calls.append(endpoint)
        raise core.ImageError("provider timed out")
    monkeypatch.setattr(provider_common, "post_json", fail)
    assert "timed out" in error(client, provider="gemini", prompt="test")
    assert calls == [provider_gemini.ENDPOINT] and not fake.calls
    assert as_json(client, "get_budget")["used"] == 1
    assert as_json(client, "get_usage")["unpriced_calls"] == 1
    assert as_json(client, "get_history")[0]["status"] == "failed"


def test_non_openai_only_configuration(tmp_path):
    env = {"IMAGE_MCP_TOKEN": PASSWORD, "GEMINI_API_KEY": "gemini-synthetic", "DATA_DIR": str(tmp_path), "PUBLIC_BASE_URL": "https://example.test"}
    config = Config.from_env(env)
    assert config.model == provider_gemini.DEFAULT_MODEL and not config.openai_api_key
    assert "gemini-synthetic" not in repr(config)
    with pytest.raises(ConfigError):
        Config.from_env({**env, "IMAGE_MODEL": core.MODELS[0]})
    with pytest.raises(ConfigError):
        Config.from_env({**env, "GEMINI_API_KEY": "fake\nheader"})
    with make_client(config, FakeGenerator()) as client:
        assert as_json(client, "list_models") == list(provider_gemini.MODELS)
        assert as_json(client, 'list_profiles') == {}
        error(client, provider="openai", prompt="test")
        assert as_json(client, "get_budget")["used"] == 0


@pytest.mark.parametrize("value", [None,True,-1,1.5,"100"])
def test_unknown_cost_not_free(value):
    assert estimate(provider_grok.DEFAULT_MODEL, {"cost_in_usd_ticks": value}) is None
    assert estimate(provider_gemini.DEFAULT_MODEL, {"cost_in_usd_ticks": 100}) is None


@pytest.mark.parametrize("url", ["http://api.bfl.ai/x", "https://api.bfl.ai.evil.example/x", "https://user@api.bfl.ai/x", "https://api.bfl.ai:8443/x", "https://127.0.0.1/x", "https://api.bfl.ai/x#frag"])
def test_shared_transport_rejects_untrusted_urls_without_network(monkeypatch, url):
    monkeypatch.setattr(provider_common.urllib.request, "build_opener", lambda *a: pytest.fail("must reject before network"))
    with pytest.raises(core.ImageError):
        provider_common.get_json(url, {"x-key":"synthetic"}, ("api.bfl.ai",))


def test_exhaustive_selector_matrix():
    # Independent model catalogue and expected provider priority, not the router registry.
    oracle = {"openai": ("gpt-image-2.6-sunburst", "gpt-image-2.6-flare", "gpt-image-2.5-sunburst", "gpt-image-2.5-flare"),
              "gemini": ("gemini-nano-banana-3", "gemini-nano-banana-2.1"),
              "grok": ("grok-imagine-image-2.0",), "flux": ("flux-2-pro", "flux-2-klein-9b")}
    names = list(oracle)
    checked = 0
    for mask in range(1, 16):
        keys = {name: "synthetic" if mask & (1 << index) else "" for index, name in enumerate(names)}
        default = next(name for name in names if keys[name])
        assert default_model(keys) == oracle[default][0]
        router = Router(keys, default_model(keys))
        assert router.resolve() == (default, oracle[default][0])
        for expected, models in oracle.items():
            for model in models:
                for selected in [None, *names]:
                    if keys[expected] and selected in (None, expected):
                        assert router.resolve(selected, model) == (expected, model)
                    else:
                        with pytest.raises(core.ImageError):
                            router.resolve(selected, model)
                    checked += 1
    assert checked == 675


def test_metadata_and_unknown_total(tmp_path):
    assert provider_common.safe_usage({"total_tokens": 9, "details": {"image_tokens": 3, "url": "secret"}, "echo": "secret", "negative": -1}) == {"total_tokens": 9, "details": {"image_tokens": 3}, "negative": -1}
    assert estimate("grok-imagine-unknown", {"cost_in_usd_ticks": 100}) is None
    assert estimate("flux-unknown", {"cost_credits": 9}) is None
    ledger = Ledger(tmp_path, 10)
    event, _ = ledger.reserve("demo", 1, {"provider": "gemini"})
    ledger.finish(event, {}, status="failed")
    summary = ledger.usage("demo")
    assert summary["estimated_usd"] is None and summary["unpriced_calls"] == 1
    assert summary["by_provider"]["gemini"]["estimated_usd"] is None


def test_provider_transport_disallows_redirect():
    # Synthetic redirect request: opener refuses instead of following with credentials.
    handler = provider_common._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/x") is None
