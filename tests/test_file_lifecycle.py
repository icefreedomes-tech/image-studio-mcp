"""Filesystem failures, exact capacity and original links through the real MCP tools."""
import base64
from dataclasses import replace
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from image_mcp.app import build_app
from image_mcp.ledger import Ledger
from test_app import PASSWORD, FakeGenerator, bearer, call, fake_image, links, make_client, make_config, ok
from test_release import invoke
from test_router import as_json, error


@pytest.mark.parametrize("failure", [".png", ".jpg", "ledger"])
def test_failed_delete_can_finish_after_restart(tmp_path, monkeypatch, failure):
    cfg = make_config(tmp_path)
    fake = FakeGenerator()
    with make_client(cfg, fake) as client:
        url, = links(ok(call(client, {"prompt": "studio", "project": "one"}, bearer(PASSWORD))))
        history = as_json(client, "get_history", project="one")
        original = cfg.image_dir / url.split("/")[-1]
        unlink = Path.unlink

        def fail_file(path, *args, **kwargs):
            if path.parent == cfg.image_dir and path.suffix == failure:
                raise PermissionError("test file busy")
            return unlink(path, *args, **kwargs)

        def fail_database(*args):
            raise OSError("test database busy")

        with monkeypatch.context() as fault:
            fault.setattr(Path, "unlink", fail_file)
            if failure == "ledger":
                fault.setattr(Ledger, "forget", fail_database)
            error(client, "delete_image", project="one", image=url, confirm=True)

    with make_client(cfg, fake) as client:
        error(client, "delete_image", project="two", image=url, confirm=True)
        error(client, "delete_image", project="one", image=url, confirm=False)
        storage = as_json(client, "get_storage", project="one")
        assert storage["originals"] == 1
        assert storage["bytes"] == sum(p.stat().st_size for p in cfg.image_dir.iterdir())
        invoke(client, "delete_image", project="one", image=url, confirm=True)
        assert not original.exists() and not original.with_suffix(".jpg").exists()
        assert as_json(client, "get_storage", project="one")["originals"] == 0
        assert as_json(client, "get_history", project="one") == history
        assert as_json(client, "get_budget")["used"] == 1


def test_storage_exact_fit_then_no_room_to_dispatch(tmp_path):
    fake = FakeGenerator()
    with make_client(make_config(tmp_path / "measure"), fake) as client:
        invoke(client, "generate_image", prompt="measure")
        pair = as_json(client, "get_storage")["bytes"]

    for spare in (0, 1, 128):
        cfg = make_config(tmp_path / str(spare), storage_limit_bytes=pair + spare)
        fake = FakeGenerator()
        with make_client(cfg, fake) as client:
            invoke(client, "generate_image", prompt="fits")
            assert as_json(client, "get_storage")["bytes"] == pair
            error(client, "generate_image", prompt="impossible")
            assert len(fake.calls) == as_json(client, "get_budget")["used"] == 1


@pytest.mark.parametrize("fmt", ["png", "jpeg", "webp", "svg", "gif"])
def test_impossible_output_never_reserves(tmp_path, fmt):
    cfg = make_config(tmp_path, storage_limit_bytes=1)
    fake = FakeGenerator()
    with make_client(cfg, fake) as client:
        error(client, "generate_image", prompt="impossible", output_format=fmt)
        assert not fake.calls
        assert as_json(client, "get_budget")["used"] == 0


def test_public_origin_change_rebases_results_but_never_input(tmp_path):
    cfg = make_config(tmp_path)
    fake = FakeGenerator()
    with make_client(cfg, fake) as client:
        src = base64.b64encode(fake_image("png", 64, 64, False).data).decode()
        invoke(client, "upload_image", data=src)
        invoke(client, "generate_image", prompt="catalog", n=2)
        old = as_json(client, "get_history")
    moved = replace(cfg, public_base_url="https://new.example.test")
    with TestClient(build_app(moved, fake), base_url=moved.public_base_url) as client:
        current = as_json(client, "get_history")
        for before, after in zip(old, current, strict=True):
            original_links = before["result"]["images"]
            expected = [s.replace(cfg.public_base_url, moved.public_base_url) for s in original_links]
            assert after["result"]["images"] == expected
            for url in expected:
                info = as_json(client, "get_image_info", image=url)
                assert info["result"]["images"] == expected
                assert client.get(url, headers=bearer(PASSWORD)).status_code == 200
            error(client, "edit_image", images=original_links, prompt="old address")
        assert as_json(client, "get_budget")["used"] == 2
    with make_client(cfg, fake) as client:
        assert as_json(client, "get_history") == old
