"""Regression checks for changes missed by the original release suite."""
import asyncio
import base64
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from image_mcp import app, core, provider_gemini
from image_mcp.jobs import Queue
from image_mcp.ledger import Ledger
from image_mcp.router import Router
from test_app import FakeGenerator, fake_image, make_client, make_config
from test_release import invoke
from test_router import as_json, routed


@pytest.mark.parametrize("provider,model", [
    ("openai", "gpt-image-2.5-flare"),
    ("gemini", "gemini-nano-banana-2.1"),
    ("flux", "flux-2-klein-9b"),
])
def test_provider_alone_keeps_configured_model(provider, model):
    router = Router({provider: "fixture"}, model)
    assert router.resolve(provider=provider) == router.resolve(model=model) == (provider, model)


def test_explicit_choices_override_profile(routed):
    client, _, fake, *_ = routed
    invoke(client, "generate_image", prompt="draft", profile="draft", quality="medium")
    assert fake.calls[0].quality == "medium"
    assert fake.calls[0].model == "gpt-image-2.6-flare"
    assert as_json(client, "get_history")[0]["settings"]["quality"] == "medium"


def test_cancel_during_first_item_stops_second(monkeypatch):
    from image_mcp import jobs
    monkeypatch.setattr(jobs, "access", lambda project: True)
    state = {"status": "queued", "project": "demo", "results": []}
    sent = []

    async def run(prepare, project, job):
        sent.append(prepare())
        if len(sent) == 1:
            job["status"] = "cancelled"
        return [SimpleNamespace(text="first result")]

    queue = Queue(lambda project, prompt: prompt, run, validate=lambda request: None)
    asyncio.run(queue.process(state, [{"prompt": "first"}, {"prompt": "second"}], False))
    assert sent == ["first"]
    assert state["status"] == "cancelled" and state["results"] == ["first result"]


def test_each_ledger_connection_enforces_references(tmp_path):
    ledger = Ledger(tmp_path, 10)
    for _ in range(2):
        with ledger.db() as db:
            assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            for table, field in (("events", "project"), ("files", "event")):
                fk, = db.execute(f"PRAGMA foreign_key_list({table})")
                assert (fk["from"], fk["on_delete"]) == (field, "RESTRICT")
                indexes = db.execute(f"PRAGMA index_list({table})").fetchall()
                assert any(db.execute(f"PRAGMA index_info({idx['name']})").fetchone()["name"] == field
                           for idx in indexes)
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                db.execute("INSERT INTO files(name, event) VALUES ('missing.png', 99)")


def test_gemini_sizes_match_published_tables():
    # https://ai.google.dev/gemini-api/docs/image-generation, 1K and 2K within the service edge limit.
    expected = json.loads(Path(__file__).with_name("gemini_sizes.json").read_text(encoding="utf-8"))
    actual = provider_gemini.capabilities()["models"]
    assert {model: entry["native_sizes"] for model, entry in actual.items()} == expected


def test_delete_removes_only_selected_preview(tmp_path):
    cfg = make_config(tmp_path)
    with make_client(cfg, FakeGenerator()) as client:
        invoke(client, "generate_image", prompt="two", n=2)
        urls = as_json(client, "get_history")[0]["result"]["images"]
        first, second = [cfg.image_dir / url.split("/")[-1] for url in urls]
        assert first.with_suffix(".jpg").is_file()
        invoke(client, "delete_image", image=urls[0], confirm=True)
        assert set(cfg.image_dir.iterdir()) == {second, second.with_suffix(".jpg")}


def test_gemini_limits_reads_before_loading_references(routed, monkeypatch):
    client, _, _, cfg, encoded = routed
    url = invoke(client, "upload_image", data=encoded)
    size = (cfg.image_dir / url.split("/")[-1]).stat().st_size
    read = app.load_reference
    observed = []

    def recording(config, link, role, max_bytes):
        observed.append(max_bytes)
        return read(config, link, role, max_bytes)

    monkeypatch.setattr(app, "load_reference", recording)
    invoke(client, "edit_image", provider="gemini", images=[url, url], prompt="match")
    assert observed == [14_000_000, 14_000_000 - size]


def test_priced_summary_matches_history_and_usage(routed):
    client, *_ = routed
    summary = invoke(client, "generate_image", provider="grok", prompt="catalog")
    assert "Estimated USD: 0.025000" in summary
    assert as_json(client, "get_history")[0]["estimated_usd"] == .025
    assert as_json(client, "get_usage")["estimated_usd"] == .025


def test_partial_is_visible_only_while_running(tmp_path):
    started, release = threading.Event(), threading.Event()
    image = fake_image("png", 48, 48, False)

    def stream(key, request):
        request.progress(base64.b64encode(image.data).decode())
        started.set()
        assert release.wait(8)
        return core.Generation((image,), "test", {})

    with make_client(make_config(tmp_path), stream) as client:
        job = invoke(client, "queue_images", items=[{"prompt": "progress"}], progress=True)
        try:
            assert started.wait(5)
            state = as_json(client, "get_job", job=job)
            assert state["status"] == "running" and base64.b64decode(state["partial_jpeg"]).startswith(b"\xff\xd8")
        finally:
            release.set()
        for _ in range(100):
            state = as_json(client, "get_job", job=job)
            if state["status"] != "running":
                break
            time.sleep(.025)
        assert state["status"] == "completed" and "partial_jpeg" not in state
