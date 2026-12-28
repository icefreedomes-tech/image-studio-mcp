import base64
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_app import make_config, make_client, FakeGenerator, PASSWORD, bearer, call, sign_in, links
from test_core import core, image_bytes


def invoke(client, name, key=PASSWORD, **args):
    result = call(client, args, bearer(key), name).json()["result"]
    assert not result["isError"], result["content"][0]["text"]
    return result["content"][0]["text"]


def test_restart_budget(tmp_path):
    cfg = make_config(tmp_path, monthly_limit=2)
    attempts = []

    def fail(key, req):
        attempts.append(req.n)
        raise core.ImageError("timeout")

    for _ in range(3):
        with make_client(cfg, fail) as client:
            assert call(client, {"prompt": "chair"}, bearer(PASSWORD)).json()["result"]["isError"]
    assert attempts == [1, 1]


def test_atomic_limit(tmp_path):
    from image_mcp.ledger import Ledger
    ledger = Ledger(tmp_path, 10)

    def try_one(i):
        try:
            return ledger.reserve("default", 1, {})[1]
        except ValueError:
            return None

    with ThreadPoolExecutor(16) as pool:
        results = list(pool.map(try_one, range(40)))
    assert results.count(None) == 30
    assert results.count(True) == 1


def test_profile_history(tmp_path):
    fake = FakeGenerator()
    with make_client(make_config(tmp_path), fake) as client:
        invoke(client, "generate_image", prompt="chair", profile="draft", project="demo")
        assert fake.calls[0].quality == "low"
        assert "sunburst" in invoke(client, "list_models")
        assert "product_studio" in invoke(client, "list_profiles")
        assert "chair" in invoke(client, "get_history", project="demo")
        assert "attempt" in invoke(client, "get_usage", project="demo")
        assert "remaining" in invoke(client, "get_budget")


def test_upload_edit_storage(tmp_path):
    fake = FakeGenerator()
    with make_client(make_config(tmp_path), fake) as client:
        def upload(mode):
            return invoke(client, "upload_image", data=base64.b64encode(image_bytes(40, 40, mode=mode)).decode())
        name = upload("RGB")
        overlay = upload("RGBA")
        assert "40" in invoke(client, "get_image_info", image=name)
        invoke(client, "edit_image", images=[name], markup=overlay, prompt="chair")
        assert fake.calls[0].markup
        assert "bytes" in invoke(client, "get_storage")
        invoke(client, "delete_image", image=name, confirm=True)
        assert call(client, {"image": name}, bearer(PASSWORD), "get_image_info").json()["result"]["isError"]


def test_queue(tmp_path):
    fake = FakeGenerator()
    with make_client(make_config(tmp_path), fake) as client:
        job = invoke(client, "queue_images", items=[{"prompt": "a"}, {"prompt": "b"}])
        for _ in range(60):
            status = invoke(client, "get_job", job=job)
            if "completed" in status:
                break
            time.sleep(.05)
        assert "completed" in status and len(fake.calls) == 2


def test_revoke(tmp_path):
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        token = sign_in(client)["access_token"]
        invoke(client, "revoke_sessions", confirm=True)
        assert call(client, {}, bearer(token), "get_usage").status_code == 401


def test_cost():
    from image_mcp.ledger import estimate
    assert estimate("gpt-image-2.6-flare", {"input_tokens_details": {"text_tokens": 2, "image_tokens": 5},
                                            "output_tokens": 10}) == .00035
    assert estimate("gpt-image-2.5-flare", {}) is None

def test_project_keys(tmp_path, monkeypatch):
    import hashlib
    digest = hashlib.sha256(("test-key-" * 5).encode()).hexdigest()
    monkeypatch.setenv("PROJECT_KEY_HASHES", json.dumps({"demo": digest}))
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        key = "test-key-" * 5
        invoke(client, "generate_image", key, project="demo", prompt="chair")
        for tool, args in [("get_history", {"project": "other"}), ("revoke_sessions", {"confirm": True})]:
            assert call(client, args, bearer(key), tool).json()["result"]["isError"]
        invoke(client, "revoke_project_keys", project="demo", confirm=True)
        assert call(client, {}, bearer(key), "list_models").status_code == 401


def test_stream():
    seen = []
    data = b64_data = base64.b64encode(image_bytes(40, 40)).decode()
    events = [("data: "+json.dumps(dict(type="image_generation."+kind, b64_json=data))).encode()
              for kind in ("partial_image", "completed")]
    result = core.read_stream(events, seen.append)
    assert seen == [data] and result["data"][0]["b64_json"] == b64_data


def test_warning(tmp_path):
    with make_client(make_config(tmp_path, monthly_limit=5), FakeGenerator()) as client:
        assert "80%" in invoke(client, "generate_image", prompt="x", n=4)
        assert "80%" not in invoke(client, "generate_image", prompt="y")


def test_bad_import(tmp_path):
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        assert call(client, {"data": "bad"}, bearer(PASSWORD), "upload_image").json()["result"]["isError"]


@pytest.mark.parametrize("item", [{"prompt": "x", "n": 1.5}, {"prompt": "x", "images": []}])
def test_bad_queue(tmp_path, item):
    fake = FakeGenerator()
    with make_client(make_config(tmp_path), fake) as client:
        assert call(client, {"items": [item]}, bearer(PASSWORD), "queue_images").json()["result"]["isError"]
    assert fake.calls == []


def test_empty_edit(tmp_path):
    fake = FakeGenerator()
    with make_client(make_config(tmp_path), fake) as client:
        assert call(client, {"images": [], "prompt": "x"}, bearer(PASSWORD), "edit_image").json()["result"]["isError"]
    assert not fake.calls
