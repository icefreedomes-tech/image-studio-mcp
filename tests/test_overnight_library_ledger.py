"""Independent, synthetic regression cases for the preview and usage contracts."""
import base64
import hashlib
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from PIL import Image

from image_mcp import core, library
from image_mcp.ledger import Ledger
from test_app import PASSWORD, FakeGenerator, bearer, call, make_client, make_config, links, ok
from test_release import invoke


def preview(client, key, original, project):
    result = call(client, {"image": original, "project": project}, bearer(key), "get_image_preview").json()["result"]
    assert not result["isError"], result
    attachment, = [part for part in result["content"] if part["type"] == "image"]
    assert attachment["mimeType"] == "image/jpeg"
    data = base64.b64decode(attachment["data"], validate=True)
    with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
        image.load()
        assert max(image.size) <= core.PREVIEW_LONGEST_SIDE
    return data


def test_preview_private_direct_and_queued(tmp_path, monkeypatch):
    a_key, b_key = "a-synthetic-project-key", "b-synthetic-project-key"
    monkeypatch.setenv("PROJECT_KEY_HASHES", json.dumps({
        "alpha": hashlib.sha256(a_key.encode()).hexdigest(),
        "beta": hashlib.sha256(b_key.encode()).hexdigest(),
    }))
    config = make_config(tmp_path)
    with make_client(config, FakeGenerator()) as client:
        first, = links(ok(call(client, {"prompt": "direct", "project": "alpha"}, bearer(a_key))))
        data = preview(client, a_key, first, "alpha")
        assert data == preview(client, PASSWORD, first, "alpha")
        for key, project in [(b_key, "alpha"), (b_key, "beta"), (PASSWORD, "beta")]:
            denied = call(client, {"image": first, "project": project}, bearer(key), "get_image_preview").json()["result"]
            assert denied["isError"] and all(part["type"] != "image" for part in denied["content"])
        assert client.get(first).status_code == 404
        assert call(client, {"image": first, "project": "alpha"}, None, "get_image_preview").status_code == 401
        job = invoke(client, "queue_images", a_key, project="alpha", items=[{"prompt": "queued"}])
        for _ in range(80):
            state = json.loads(invoke(client, "get_job", a_key, job=job))
            if state["status"] in {"completed", "failed"}:
                break
            time.sleep(.025)
        assert state["status"] == "completed", state
        history = json.loads(invoke(client, "get_history", a_key, project="alpha"))
        second, = history[0]["result"]["images"]
        assert preview(client, a_key, second, "alpha")
        assert json.loads(invoke(client, "get_budget"))["used"] == 2
        invoke(client, "delete_image", a_key, image=second, confirm=True, project="alpha")
        deleted = call(client, {"image": second, "project": "alpha"}, bearer(a_key), "get_image_preview").json()["result"]
        assert deleted["isError"]


def test_preview_absent_svg_corrupt_and_excess(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    with make_client(config, FakeGenerator()) as client:
        svg, = links(ok(call(client, {"prompt": "svg", "output_format": "svg"}, bearer(PASSWORD))))
        result = call(client, {"image": svg}, bearer(PASSWORD), "get_image_preview").json()["result"]
        assert result["isError"]
        original, = links(ok(call(client, {"prompt": "png"}, bearer(PASSWORD))))
        path = (config.image_dir / original.rsplit("/", 1)[-1]).with_suffix(".jpg")
        path.unlink()
        assert call(client, {"image": original}, bearer(PASSWORD), "get_image_preview").json()["result"]["isError"]
        path.write_bytes(b"not a jpeg")
        assert call(client, {"image": original}, bearer(PASSWORD), "get_image_preview").json()["result"]["isError"]
        monkeypatch.setattr(library, "MAX_PREVIEW_BYTES", 8)
        path.write_bytes(b"123456789")
        assert call(client, {"image": original}, bearer(PASSWORD), "get_image_preview").json()["result"]["isError"]


def test_usage_single_snapshot_contract(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path, 100)
    legacy, _ = ledger.reserve("alpha", 2, {})
    ledger.finish(legacy, {}, cost=.25)
    routed, _ = ledger.reserve("alpha", 1, {"provider": "gemini"})
    ledger.finish(routed, {}, status="failed")
    hidden, _ = ledger.reserve("beta", 3, {"provider": "grok"})
    ledger.finish(hidden, {}, cost=.5)
    upload, _ = ledger.reserve("alpha", 0, {"upload": True})
    ledger.finish(upload, {}, cost=0)
    before = ledger.db
    select_count = []

    class ConnectionSpy:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, query, args=()):
            if query.lstrip().upper().startswith("SELECT"):
                select_count.append(query)
            return self.conn.execute(query, args)

    @contextmanager
    def wrapped():
        with before() as database:
            yield ConnectionSpy(database)

    monkeypatch.setattr(ledger, "db", wrapped)
    result = ledger.usage("alpha")
    assert len(select_count) == 1
    assert result == {"calls": 2, "attempted_images": 3, "estimated_usd": .25, "unpriced_calls": 1,
                      "by_provider": {"gemini": {"calls": 1, "attempted_images": 1,
                                                 "estimated_usd": None, "unpriced_calls": 1},
                                      "openai": {"calls": 1, "attempted_images": 2,
                                                 "estimated_usd": .25, "unpriced_calls": 0}}}
    assert ledger.usage("empty") == {"calls": 0, "attempted_images": 0, "estimated_usd": 0,
                                     "unpriced_calls": 0, "by_provider": {}}


def test_usage_consistent_during_reservation_and_settlement(tmp_path):
    ledger = Ledger(tmp_path, 100)

    def writer():
        for index in range(30):
            provider = "flux" if index % 2 else "grok"
            event, _ = ledger.reserve("alpha", 1, {"provider": provider})
            ledger.finish(event, {}, cost=.125)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(writer)
        for _ in range(35):
            result = ledger.usage("alpha")
            groups = tuple(result["by_provider"].values())
            for key in ("calls", "attempted_images", "unpriced_calls"):
                assert result[key] == sum(group[key] for group in groups)
            expected = sum(group["estimated_usd"] or 0 for group in groups)
            if result["calls"] and result["unpriced_calls"] == result["calls"]:
                assert result["estimated_usd"] is None
            else:
                assert result["estimated_usd"] == pytest.approx(expected)
        future.result()
    final = ledger.usage("alpha")
    assert final["calls"] == final["attempted_images"] == 30
    assert final["unpriced_calls"] == 0 and final["estimated_usd"] == pytest.approx(3.75)
