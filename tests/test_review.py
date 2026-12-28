import asyncio
import hashlib
import json
import threading
import time
from datetime import datetime, timezone

import pytest
from test_app import make_client, make_config, FakeGenerator, call, bearer, PASSWORD, links, ok
from test_release import invoke


def test_progress(tmp_path):
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        job = invoke(client, "queue_images", items=[{"prompt": "new"}], progress=True)
        assert job


def test_seed(tmp_path):
    cfg = make_config(tmp_path, monthly_limit=1)
    cfg.image_dir.mkdir(parents=True)
    name = datetime.now(timezone.utc).strftime("%Y%m%d-") + "a"*32
    for ext in (".png", ".jpg"):
        (cfg.image_dir / (name+ext)).write_bytes(b"synthetic")
    for _ in range(2):
        with make_client(cfg, FakeGenerator()) as client:
            assert json.loads(invoke(client, "get_budget"))["used"] == 1


def test_cross_project(tmp_path):
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        url, = links(ok(call(client, {"prompt": "x", "project": "one"}, bearer(PASSWORD))))
        result = call(client, {"images": [url], "project": "two", "prompt": "x"}, bearer(PASSWORD), "edit_image")
        assert result.json()["result"]["isError"]
        assert url.split("/")[-1] not in invoke(client, "get_history", project="two")


@pytest.mark.parametrize("action", ["cancel", "revoke"])
def test_waiting_job(tmp_path, monkeypatch, action):
    from concurrent.futures import ThreadPoolExecutor
    key = "test-key-"*5
    monkeypatch.setenv("PROJECT_KEY_HASHES", json.dumps({"demo": hashlib.sha256(key.encode()).hexdigest()}))
    gate = threading.Event()
    started = threading.Barrier(3)
    calls = []

    def blocked(api_key, req):
        calls.append(req.prompt)
        if req.prompt == "blocking":
            started.wait(timeout=6)
            gate.wait(timeout=6)
        return FakeGenerator()(api_key, req)

    with make_client(make_config(tmp_path), blocked) as client, ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(invoke, client, "generate_image", prompt="blocking") for _ in range(2)]
        started.wait(timeout=6)
        job = invoke(client, "queue_images", key, project="demo", items=[{"prompt": "target"}])
        for _ in range(50):
            if "running" in invoke(client, "get_job", job=job):
                break
            time.sleep(.02)
        if action == "cancel":
            invoke(client, "cancel_job", job=job)
        else:
            invoke(client, "revoke_project_keys", project="demo", confirm=True)
        gate.set()
        for f in futures:
            f.result()
        time.sleep(.2)
        assert "target" not in calls


def test_disabled_key_survives_oauth_cleanup(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    key = "test-key-"*5
    monkeypatch.setenv("PROJECT_KEY_HASHES", json.dumps({"demo": hashlib.sha256(key.encode()).hexdigest()}))
    with make_client(cfg, FakeGenerator()) as client:
        invoke(client, "revoke_project_keys", project="demo", confirm=True)
        cfg.oauth_state_file.unlink()
    with make_client(cfg, FakeGenerator()) as client:
        assert call(client, {}, bearer(key), "list_models").status_code == 401


def test_volume_guard():
    from image_mcp.app import Config, ConfigError
    with pytest.raises(ConfigError):
        Config.from_env(dict(RAILWAY_VOLUME_MOUNT_PATH="/data", DATA_DIR="data",
                             IMAGE_MCP_TOKEN="x"*40, OPENAI_API_KEY="test"))


def test_docs():
    from pathlib import Path
    from image_mcp.jobs import PROFILES
    from image_mcp.ledger import DEFAULT_LIMIT
    root = Path(__file__).parents[1]
    docs = (root / "README.md").read_text(encoding="utf-8")
    assert all(p in docs for p in PROFILES)
    assert f"MONTHLY_LIMIT={DEFAULT_LIMIT}" in (root / ".env.example").read_text()


def test_independent_budget_oracle(tmp_path):
    from image_mcp.ledger import Ledger
    from random import Random
    rng = Random(42)
    for cap in range(1, 17):
        expected = 0
        for step in range(12):
            ledger = Ledger(tmp_path / str(cap), cap)
            n = rng.randint(1, 5)
            if expected + n <= cap:
                event, _ = ledger.reserve("default", n, {})
                ledger.finish(event, {}, status="failed" if step % 2 else "done")
                expected += n
            else:
                with pytest.raises(ValueError):
                    ledger.reserve("default", n, {})
            assert ledger.budget()["remaining"] == cap - expected


def test_release_health(tmp_path):
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        assert client.get("/health").headers["x-image-mcp-version"] == "3"
        response = client.post("/mcp", headers={**__import__("test_app").MCP_HEADERS, **bearer(PASSWORD)},
                               json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tools = response.json()["result"]["tools"]
        assert len(tools) == 17
        assert all(t["name"] in open("README.md", encoding="utf-8").read() for t in tools)
