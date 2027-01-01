"""Regression contracts for the public release; synthetic data only."""
import base64
import hashlib
import json
from pathlib import Path
from urllib.parse import urlparse

import pytest

from image_mcp import app, core, ledger, oauth
from test_app import BASE, PASSWORD, FakeGenerator, bearer, call, initialize, links, make_client, make_config, ok, sign_in
from test_core import b64, gif_bytes, image_bytes, request
from test_release import invoke


@pytest.mark.parametrize("bad", [{"n": True}, {"n": 1.0}, {"prompt": "x"*32001}])
def test_bad_calls_never_reserve_or_dispatch(tmp_path, bad):
    fake = FakeGenerator()
    with make_client(make_config(tmp_path), fake) as client:
        for tool, args in [
            ("generate_image", dict(prompt="test", **{k: v for k,v in bad.items() if k != "prompt"}) | bad),
            ("queue_images", {"items": [{"prompt": "test"} | bad]}),
        ]:
            assert call(client, args, bearer(PASSWORD), tool).json()["result"]["isError"]
        assert json.loads(invoke(client, "get_budget"))["used"] == 0
    assert not fake.calls


def test_canonical_dimension_wire():
    for value, expected in [("  AUTO ", "auto"), (" 1024 X1024 ", "1024x1024")]:
        req = request(size=value)
        core.validate(req)
        assert core.generation_body(req)["size"] == expected


def test_invalid_reference_format():
    ref = core.Reference(gif_bytes(32, 32, 2), "animation.gif", "image/gif")
    with pytest.raises(core.ImageError):
        core.validate(request(references=(ref,)))


@pytest.mark.parametrize("output,data,options", [
    ("svg", b"<?xml version='1.0'?><svg", {}),
    ("svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>', {}),
    ("gif", gif_bytes(32, 32, 2), {"frame_count": 4}),
    ("png", image_bytes(32, 32), {"background": "transparent"}),
])
def test_output_contract(output, data, options):
    with pytest.raises(core.ImageError):
        core.decode_images({"data": [{"b64_json": b64(data)}]}, request(output_format=output, **options), None)


def test_refresh_reuse_revokes_family_not_other_grants(tmp_path):
    cfg = make_config(tmp_path)
    fake = FakeGenerator()
    with make_client(cfg, fake) as client:
        grant = sign_in(client)
        other = sign_in(client)
        form = {
            "grant_type": "refresh_token",
            "refresh_token": grant["refresh_token"],
            "client_id": grant["client"]["client_id"],
            "client_secret": grant["client"]["client_secret"],
        }
        fresh = client.post("/token", data=form).json()
    with make_client(cfg, fake) as client:
        assert client.post("/token", data=form).status_code == 400
        assert initialize(client, bearer(fresh["access_token"])).status_code == 401
        assert initialize(client, bearer(other["access_token"])).status_code == 200
        assert client.post("/token", data=form | {"refresh_token": fresh["refresh_token"]}).status_code == 400


def test_failed_batch_has_no_files(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    original = app.save_image
    saved = []
    def fail_second(directory, image, preview):
        if saved:
            raise OSError("synthetic delivery error")
        result = original(directory, image, preview)
        saved.append(result)
        return result
    monkeypatch.setattr(app, "save_image", fail_second)
    with make_client(cfg, FakeGenerator()) as client:
        assert call(client, {"prompt": "test", "n": 2}, bearer(PASSWORD)).json()["result"]["isError"]
        assert list(cfg.image_dir.glob("*")) == []
        assert json.loads(invoke(client, "get_budget"))["used"] == 2


def test_previous_month_and_free_uploads_do_not_inflate_current_usage(tmp_path):
    accounting = ledger.Ledger(tmp_path, 5)
    previous, _ = accounting.reserve("one", 4, {})
    with accounting.db() as db:
        db.execute("UPDATE events SET created='2000-01-01 00:00:00' WHERE id=?", (previous,))
    upload, _ = accounting.reserve("one", 0, {"upload": True})
    accounting.finish(upload, {})
    assert accounting.budget()["used"] == 0
    assert accounting.usage("one")["calls"] == 0
    accounting.reserve("one", 2, {})
    assert accounting.budget()["remaining"] == 3
    assert accounting.usage("one")["calls"] == 1


@pytest.mark.parametrize("model", core.MODELS)
def test_current_tariffs_all_models(model):
    assert ledger.estimate(model, {"input_tokens_details": {"text_tokens": 1_000_000, "image_tokens": 1_000_000},
                                   "output_tokens": 1_000_000}) == 43


def test_links_are_private_by_default(tmp_path, monkeypatch):
    secret = "project-key-" * 5
    monkeypatch.setenv("PROJECT_KEY_HASHES", json.dumps({"demo": hashlib.sha256(secret.encode()).hexdigest()}))
    cfg = make_config(tmp_path)
    with make_client(cfg, FakeGenerator()) as client:
        url, = links(ok(call(client, {"prompt": "test", "project": "demo"}, bearer(PASSWORD))))
        path = urlparse(url).path
        assert client.get(path).status_code == 404
        assert client.get(path, headers=bearer(secret)).status_code == 200
        assert client.get(path, headers=bearer(PASSWORD)).headers["cache-control"] == "private, no-store"


def test_legacy_public_links_explicit_opt_in(tmp_path):
    from dataclasses import replace
    cfg = replace(make_config(tmp_path), public_links=True)
    with make_client(cfg, FakeGenerator()) as client:
        url, = links(ok(call(client, {"prompt": "test"}, bearer(PASSWORD))))
        response = client.get(urlparse(url).path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"


def test_storage_cap_does_not_leave_partial_images(tmp_path):
    from dataclasses import replace
    cfg = replace(make_config(tmp_path), storage_limit_bytes=500)
    with make_client(cfg, FakeGenerator()) as client:
        assert call(client, {"prompt": "test"}, bearer(PASSWORD)).json()["result"]["isError"]
        assert not list(cfg.image_dir.glob("*"))
        assert json.loads(invoke(client, "get_budget"))["used"] == 1


def test_body_limit_is_enforced_before_rpc(tmp_path):
    from dataclasses import replace
    cfg = replace(make_config(tmp_path), max_body_bytes=512)
    with make_client(cfg, FakeGenerator()) as client:
        result = client.post("/mcp", headers=bearer(PASSWORD), content="x" * 513)
        assert result.status_code == 413


def test_interrupted_attempt_remains_charged(tmp_path):
    book = ledger.Ledger(tmp_path, 5)
    book.reserve("one", 2, {})
    book.recover()
    assert book.history("one", 1, 0)[0]["status"] == "interrupted"
    assert book.budget()["remaining"] == 3

def test_pending_recovery_preserves_legacy_and_committed(tmp_path):
    cfg = make_config(tmp_path)
    book = ledger.Ledger(cfg.data_dir, 5)
    image = core.GeneratedImage(image_bytes(32, 32), "png", 32, 32)
    orphan = app.save_image(cfg.image_dir, image, None)
    committed = app.save_image(cfg.image_dir, image, None)
    unrelated = cfg.image_dir / "legacy.png"
    unrelated.write_bytes(image.data)
    event, _ = book.reserve("one", 0, {})
    book.finish(event, {}, [committed + ".png"])
    app.recover_pending(cfg.image_dir, book)
    assert not (cfg.image_dir / (orphan + ".png")).exists()
    assert (cfg.image_dir / (committed + ".png")).exists()
    assert unrelated.exists()
    assert not list(cfg.image_dir.glob(".pending-*"))


def test_database_finish_failure_discards_uncommitted_files(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    original = ledger.Ledger.finish
    def fail_commit(self, event, result, names=(), cost=None, status="done"):
        if names:
            raise OSError("synthetic database failure before commit")
        return original(self, event, result, names, cost, status)
    monkeypatch.setattr(ledger.Ledger, "finish", fail_commit)
    with make_client(cfg, FakeGenerator()) as client:
        assert call(client, {"prompt": "test"}, bearer(PASSWORD)).json()["result"]["isError"]
        assert not list(cfg.image_dir.glob("*"))
        assert json.loads(invoke(client, "get_budget"))["used"] == 1


@pytest.mark.parametrize("raw", [
    "not-json",
    "[]",
    '{"Invalid":"' + "a" * 64 + '"}',
    '{"demo":"not-a-digest"}',
    json.dumps({"demo": hashlib.sha256(PASSWORD.encode()).hexdigest()}),
    json.dumps({"a": "b" * 64, "c": "b" * 64}),
])
def test_config_from_env_rejects_invalid_project_key_hashes(tmp_path, raw):
    with pytest.raises(app.ConfigError, match="PROJECT_KEY_HASHES"):
        app.Config.from_env({
            "IMAGE_MCP_TOKEN": PASSWORD,
            "OPENAI_API_KEY": "sk-synthetic",
            "DATA_DIR": str(tmp_path),
            "PROJECT_KEY_HASHES": raw,
        })


def test_config_from_env_passes_project_key_hashes_without_global_env(tmp_path, monkeypatch):
    secret = "isolated-project-secret-0123456789"
    digest = hashlib.sha256(secret.encode()).hexdigest()
    monkeypatch.setenv("PROJECT_KEY_HASHES", "{}")
    cfg = app.Config.from_env({
        "IMAGE_MCP_TOKEN": PASSWORD,
        "OPENAI_API_KEY": "sk-synthetic",
        "DATA_DIR": str(tmp_path),
        "PUBLIC_BASE_URL": BASE,
        "PROJECT_KEY_HASHES": json.dumps({"isolated": digest}),
    })
    with make_client(cfg, FakeGenerator()) as client:
        assert json.loads(invoke(client, "get_storage", key=secret, project="isolated"))["originals"] == 0


def test_invalid_non_paid_and_queue_inputs_return_clear_tool_errors(tmp_path):
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        bad_project = call(client, {"project": "default", "items": [{"prompt": "x", "project": "other"}]}, bearer(PASSWORD), "queue_images").json()["result"]
        assert bad_project["isError"] and "project" in bad_project["content"][0]["text"].lower()

        missing_prompt = call(client, {"project": "default", "items": [{}]}, bearer(PASSWORD), "queue_images").json()["result"]
        assert missing_prompt["isError"] and "prompt" in missing_prompt["content"][0]["text"].lower()

        bad_item_type = call(client, {"project": "default", "items": ["not-a-dict"]}, bearer(PASSWORD), "queue_images").json()["result"]
        assert bad_item_type["isError"] and "dictionary" in bad_item_type["content"][0]["text"].lower()

        unknown_key = call(client, {"project": "nonexistent", "confirm": True}, bearer(PASSWORD), "revoke_project_keys").json()["result"]
        assert unknown_key["isError"] and "no configured" in unknown_key["content"][0]["text"].lower()

        bad_upload = call(client, {"data": base64.b64encode(b"not-an-image").decode()}, bearer(PASSWORD), "upload_image").json()["result"]
        assert bad_upload["isError"] and "readable" in bad_upload["content"][0]["text"].lower()

        unknown_get = call(client, {"job": "missing"}, bearer(PASSWORD), "get_job").json()["result"]
        assert unknown_get["isError"] and "unknown job" in unknown_get["content"][0]["text"].lower()

        unknown_cancel = call(client, {"job": "missing"}, bearer(PASSWORD), "cancel_job").json()["result"]
        assert unknown_cancel["isError"] and "unknown job" in unknown_cancel["content"][0]["text"].lower()


def test_non_mcp_endpoints_enforce_64kib_body_limit(tmp_path):
    from dataclasses import replace

    cfg = replace(make_config(tmp_path), max_body_bytes=20 * 1024**2)
    with make_client(cfg, FakeGenerator()) as client:
        for path in ("/login", "/register"):
            result = client.post(path, content="x=" + ("a" * 66_000), headers={"Content-Type": "application/x-www-form-urlencoded"})
            assert result.status_code == 413, path


def test_chunked_body_limit_without_content_length(tmp_path):
    import asyncio
    from dataclasses import replace
    import httpx2

    async def scenario():
        cfg = replace(make_config(tmp_path), max_body_bytes=512)
        starlette_app = app.build_app(cfg, FakeGenerator())
        transport = httpx2.ASGITransport(app=starlette_app)

        async def chunks(size):
            yield b"a" * (size // 2)
            yield b"b" * (size - size // 2 + 1)

        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as client:
            r_mcp = await client.post("/mcp", headers=bearer(PASSWORD), content=chunks(512))
            assert r_mcp.status_code == 413
            r_login = await client.post("/login", content=chunks(65_536))
            assert r_login.status_code == 413

    asyncio.run(scenario())


def test_admission_rejects_when_max_pending_reached():
    import asyncio
    from image_mcp.admission import Admission

    async def scenario():
        gate = Admission(limit=1, max_pending=2)
        started, release = asyncio.Event(), asyncio.Event()

        async def hold(abandoned):
            started.set()
            await release.wait()
            return "ok"

        first = asyncio.create_task(gate.run(hold))
        await started.wait()
        second = asyncio.create_task(gate.run(hold))
        third = None
        try:
            for _ in range(50):
                if gate.pending == 2:
                    break
                await asyncio.sleep(0)
            assert gate.pending == 2
            third = asyncio.create_task(gate.run(hold))
            try:
                await asyncio.wait_for(asyncio.shield(third), timeout=0.5)
            except ValueError as error:
                assert "busy" in str(error)
            except TimeoutError:
                third.cancel()
                pytest.fail("Admission accepted a caller past max_pending instead of rejecting immediately")
            else:
                pytest.fail("Admission accepted a caller past max_pending instead of rejecting immediately")
            release.set()
            assert await asyncio.gather(first, second) == ["ok", "ok"]
            assert gate.pending == 0
        finally:
            release.set()
            pending_tasks = [t for t in (first, second, third) if t is not None]
            await asyncio.gather(*pending_tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_queue_prepare_rejects_non_dict_item_and_provider_rejects_non_json_keys(tmp_path):
    from image_mcp.jobs import Queue

    queue = Queue(lambda project, **kw: kw, lambda *a: None)
    with pytest.raises(ValueError, match="object"):
        queue.prepare("default", "not-a-dict", False, {})
    with pytest.raises(ValueError, match="PROJECT_KEY_HASHES"):
        oauth.SingleUserOAuthProvider(PASSWORD, tmp_path / "oauth.json", BASE, project_keys={"demo": object()})  # type: ignore[dict-item]
