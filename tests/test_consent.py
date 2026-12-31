"""Ordinary owner consent and cancellation through the public OAuth endpoints."""

from urllib.parse import parse_qs, urlparse

from test_app import CALLBACK, FakeGenerator, bearer, initialize, make_client, make_config, register, sign_in, start_login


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
