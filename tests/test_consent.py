"""Ordinary owner consent and cancellation through the public OAuth endpoints."""

import asyncio
from urllib.parse import parse_qs, urlparse

import httpx2

from image_mcp import app as app_mod, oauth
from test_app import BASE, CALLBACK, PASSWORD, FakeGenerator, bearer, initialize, make_client, make_config, register, sign_in, start_login


def test_owner_consent_discloses_access_before_sign_in(tmp_path):
    generator = FakeGenerator()
    with make_client(make_config(tmp_path), generator) as client:
        request, _ = start_login(client, register(client))
        page = client.get("/login", params={"request": request})
        assert page.status_code == 200
        text = page.text.lower()
        for disclosure in (
            "owner access to all projects", "90 days", "history", "prompts", "originals",
            "previews", "usage", "budget", "storage", "upload", "generate images",
            "edit", "provider", "charges", "queue", "cancel", "delete", "revoke",
            "sessions", "project keys", "client can confirm these actions itself", "allow owner access",
        ):
            assert disclosure in text
        token = sign_in(client)["access_token"]
        assert initialize(client, bearer(token)).status_code == 200
        assert generator.calls == []


def test_decline_returns_to_client_without_password_or_grant(tmp_path):
    generator = FakeGenerator()
    with make_client(make_config(tmp_path), generator) as client:
        request, _ = start_login(client, register(client))
        page = client.get("/login", params={"request": request})
        result = client.post("/login", data={"request": request, "decision": "deny"})
        assert result.status_code == 302
        callback = urlparse(result.headers["location"])
        assert callback._replace(query="").geturl() == CALLBACK
        assert parse_qs(callback.query) == {"error": ["access_denied"], "state": ["xyz"]}
        assert client.get("/login", params={"request": request}).status_code == 400
        deny_form = page.text.split("</form>")[1]
        assert "name=decision value=deny" in deny_form and "name=password" not in deny_form
        assert sign_in(client)["access_token"]
        assert generator.calls == []


def test_concurrent_wrong_logins_lock_out_before_sleep(tmp_path, monkeypatch):
    async def scenario():
        locked_sleeping = asyncio.Event()
        release_sleep = asyncio.Event()
        sleeps = 0
        real_sleep = oauth.asyncio.sleep

        async def gated_sleep(_delay):
            nonlocal sleeps
            sleeps += 1
            if sleeps == oauth.MAX_LOGIN_ATTEMPTS:
                locked_sleeping.set()
            await release_sleep.wait()

        monkeypatch.setattr(oauth.asyncio, "sleep", gated_sleep)
        starlette_app = app_mod.build_app(make_config(tmp_path), FakeGenerator())
        transport = httpx2.ASGITransport(app=starlette_app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as client:
            reg = await client.post("/register", json={
                "client_name": "ConcurrencyProbe",
                "redirect_uris": [CALLBACK],
                "token_endpoint_auth_method": "none",
            })
            assert reg.status_code == 201
            cid = reg.json()["client_id"]
            auth = await client.get("/authorize", params={
                "response_type": "code",
                "client_id": cid,
                "redirect_uri": CALLBACK,
                "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                "code_challenge_method": "S256",
                "state": "race",
                "resource": f"{BASE}/mcp",
            }, follow_redirects=False)
            request_id = parse_qs(urlparse(auth.headers["location"]).query)["request"][0]

            wrong_tasks = [
                asyncio.create_task(client.post("/login", data={"request": request_id, "password": f"wrong-{i}"}, follow_redirects=False))
                for i in range(12)
            ]
            # Wait deterministically until MAX_LOGIN_ATTEMPTS wrong guesses enter sleep.
            await asyncio.wait_for(locked_sleeping.wait(), timeout=5)
            real = await client.post("/login", data={"request": request_id, "password": PASSWORD}, follow_redirects=False)
            release_sleep.set()
            wrong = await asyncio.gather(*wrong_tasks)
            statuses = [r.status_code for r in wrong]
            assert real.status_code == 400, f"correct password bypassed lockout: {real.status_code} {real.headers}"
            assert statuses.count(401) == oauth.MAX_LOGIN_ATTEMPTS - 1
            assert statuses.count(403) == 1
            assert statuses.count(400) == 12 - oauth.MAX_LOGIN_ATTEMPTS
            assert real_sleep is not None

    asyncio.run(scenario())


def test_concurrent_valid_logins_issue_single_code(tmp_path):
    async def scenario():
        starlette_app = app_mod.build_app(make_config(tmp_path), FakeGenerator())
        transport = httpx2.ASGITransport(app=starlette_app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as client:
            reg = await client.post("/register", json={
                "client_name": "DoubleSubmit",
                "redirect_uris": [CALLBACK],
                "token_endpoint_auth_method": "none",
            })
            cid = reg.json()["client_id"]
            auth = await client.get("/authorize", params={
                "response_type": "code",
                "client_id": cid,
                "redirect_uri": CALLBACK,
                "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                "code_challenge_method": "S256",
                "state": "single-use",
                "resource": f"{BASE}/mcp",
            }, follow_redirects=False)
            request_id = parse_qs(urlparse(auth.headers["location"]).query)["request"][0]
            first, second = await asyncio.gather(
                client.post("/login", data={"request": request_id, "password": PASSWORD}, follow_redirects=False),
                client.post("/login", data={"request": request_id, "password": PASSWORD}, follow_redirects=False),
            )
            assert sorted([first.status_code, second.status_code]) == [302, 400]

    asyncio.run(scenario())
