import base64
import hashlib
import io
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from PIL import Image
from starlette.testclient import TestClient

from image_mcp import core, oauth
from image_mcp.app import Config, ConfigError, build_app

PASSWORD = "p" * 40
BASE = "https://example.test"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64"/></svg>'
PIL_FORMATS = {"png": "PNG", "jpeg": "JPEG", "webp": "WEBP", "gif": "GIF"}


def fake_image(output_format: str, width: int, height: int, transparent: bool) -> core.GeneratedImage:
    if output_format == "svg":
        return core.GeneratedImage(SVG, "svg", None, None)
    mode = "RGBA" if transparent else "RGB"
    out = io.BytesIO()
    Image.new(mode, (width, height), (200, 80, 40, 128)[: len(mode)]).save(out, format=PIL_FORMATS[output_format])
    return core.GeneratedImage(out.getvalue(), output_format, width, height)


class FakeGenerator:
    def __init__(self) -> None:
        self.calls: list[core.ImageRequest] = []

    def __call__(self, api_key: str, request: core.ImageRequest) -> core.Generation:
        assert api_key == "sk-test"
        self.calls.append(request)
        width, height = core.validate(request) or (1024, 1024)
        transparent = request.background == "transparent"
        images = tuple(
            fake_image(request.output_format, width, height, transparent) for _ in range(request.n)
        )
        return core.Generation(images, "req_test", {})


def make_config(tmp_path: Path, **overrides) -> Config:
    values = dict(
        token=PASSWORD,
        openai_api_key="sk-test",
        data_dir=tmp_path / "data",
        public_base_url=BASE,
        monthly_limit=30,
    )
    values.update(overrides)
    return Config(**values)


def make_client(config: Config, generator) -> TestClient:
    return TestClient(build_app(config, generator), base_url=BASE, follow_redirects=False)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def call(client: TestClient, arguments: dict, headers: dict | None = None, tool: str = "generate_image"):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    return client.post("/mcp", json=body, headers={**MCP_HEADERS, **(headers or {})})


def initialize(client: TestClient, headers: dict | None = None):
    body = {
        "jsonrpc": "2.0",
        "id": 0,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    return client.post("/mcp", json=body, headers={**MCP_HEADERS, **(headers or {})})


def register(client: TestClient) -> dict:
    response = client.post(
        "/register",
        json={
            "redirect_uris": [CALLBACK],
            "client_name": "Claude",
            "token_endpoint_auth_method": "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def start_login(client: TestClient, registered: dict) -> tuple[str, str]:
    """Run /authorize and return (login request id, PKCE verifier)."""

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": registered["client_id"],
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
        },
    )
    assert response.status_code == 302, response.text
    location = urlparse(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == f"{BASE}/login"
    return parse_qs(location.query)["request"][0], verifier


def sign_in(client: TestClient) -> dict:
    """The whole claude.ai flow; returns the token response."""

    registered = register(client)
    request_id, verifier = start_login(client, registered)
    page = client.get("/login", params={"request": request_id})
    assert page.status_code == 200 and "Connect Claude" in page.text
    assert page.headers["x-frame-options"] == "DENY"

    response = client.post("/login", data={"request": request_id, "password": PASSWORD})
    assert response.status_code == 302
    redirect = urlparse(response.headers["location"])
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == CALLBACK
    query = parse_qs(redirect.query)
    assert query["state"] == ["xyz"]

    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": CALLBACK,
            "code_verifier": verifier,
            "client_id": registered["client_id"],
            "client_secret": registered["client_secret"],
        },
    )
    assert token.status_code == 200, token.text
    return {**token.json(), "client": registered, "code": query["code"][0], "verifier": verifier}


@pytest.fixture
def generator():
    return FakeGenerator()


@pytest.fixture
def client(tmp_path, generator):
    with make_client(make_config(tmp_path), generator) as test_client:
        yield test_client


# --- discovery and access ---------------------------------------------------


def test_metadata_points_claude_at_this_server(client):
    resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == f"{BASE}/mcp"
    assert resource["authorization_servers"] == [BASE]

    server = client.get("/.well-known/oauth-authorization-server").json()
    assert server["registration_endpoint"] == f"{BASE}/register"
    assert server["authorization_endpoint"] == f"{BASE}/authorize"
    assert "S256" in server["code_challenge_methods_supported"]


@pytest.mark.parametrize("headers", [None, bearer("wrong"), {"Authorization": f"Basic {PASSWORD}"}])
def test_mcp_without_a_valid_token_is_401_and_spends_nothing(client, generator, headers):
    response = initialize(client, headers)
    assert response.status_code == 401
    assert "resource_metadata" in response.headers["www-authenticate"]
    assert call(client, {"prompt": "a cat"}, headers).status_code == 401
    assert generator.calls == []


def test_password_works_as_a_bearer_token(client):
    assert initialize(client, bearer(PASSWORD)).status_code == 200


def test_full_oauth_flow_gives_a_working_token(client, generator):
    tokens = sign_in(client)
    assert initialize(client, bearer(tokens["access_token"])).status_code == 200
    result = call(client, {"prompt": "a fox"}, bearer(tokens["access_token"])).json()["result"]
    assert result["isError"] is False
    assert len(generator.calls) == 1


def test_authorization_code_is_single_use(client):
    tokens = sign_in(client)
    replay = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": tokens["code"],
            "redirect_uri": CALLBACK,
            "code_verifier": tokens["verifier"],
            "client_id": tokens["client"]["client_id"],
            "client_secret": tokens["client"]["client_secret"],
        },
    )
    assert replay.status_code == 400


def test_refresh_rotates_and_old_refresh_token_dies(client):
    tokens = sign_in(client)
    form = {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": tokens["client"]["client_id"],
        "client_secret": tokens["client"]["client_secret"],
    }
    refreshed = client.post("/token", data=form)
    assert refreshed.status_code == 200
    assert initialize(client, bearer(refreshed.json()["access_token"])).status_code == 200
    assert client.post("/token", data=form).status_code == 400


def test_tokens_survive_a_restart_and_are_stored_hashed(tmp_path, generator):
    config = make_config(tmp_path)
    with make_client(config, generator) as client:
        tokens = sign_in(client)
    stored = config.oauth_state_file.read_text(encoding="utf-8")
    assert tokens["access_token"] not in stored
    assert tokens["refresh_token"] not in stored
    with make_client(config, generator) as client:
        assert initialize(client, bearer(tokens["access_token"])).status_code == 200


def test_wrong_password_gives_no_code_and_locks_after_five(client, monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(oauth.asyncio, "sleep", no_sleep)
    request_id, _ = start_login(client, register(client))
    for _ in range(oauth.MAX_LOGIN_ATTEMPTS - 1):
        response = client.post("/login", data={"request": request_id, "password": "nope"})
        assert response.status_code == 401
        assert "location" not in response.headers
    assert client.post("/login", data={"request": request_id, "password": "nope"}).status_code == 403
    # The request is gone, so even the right password cannot finish it now.
    assert client.post("/login", data={"request": request_id, "password": PASSWORD}).status_code == 400


def test_unknown_login_request_is_refused(client):
    assert client.get("/login", params={"request": "made-up"}).status_code == 400
    assert client.post("/login", data={"request": "made-up", "password": PASSWORD}).status_code == 400


def test_authorize_rejects_unregistered_redirect(client):
    registered = register(client)
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": registered["client_id"],
            "redirect_uri": "https://evil.example/cb",
            "code_challenge": "x" * 43,
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 400
    assert "evil.example" not in response.headers.get("location", "")


def test_health_is_open(client):
    assert client.get("/health").text == "ok"


# --- the tool ---------------------------------------------------------------


def test_generate_returns_link_and_preview_and_serves_the_png(client, generator):
    response = call(client, {"prompt": "a red fox", "size": "1088x1360"}, bearer(PASSWORD))
    result = response.json()["result"]

    assert result["isError"] is False
    text, image = result["content"]
    [request] = generator.calls
    assert (request.prompt, request.size, request.model) == ("a red fox", "1088x1360", "gpt-image-2.6-sunburst")

    url = next(line.split(": ", 1)[1] for line in text["text"].splitlines() if line.startswith("Image ready"))
    assert url.startswith(f"{BASE}/i/")
    assert "UTC month: 1 of 30" in text["text"]
    assert PASSWORD not in text["text"]

    assert image["mimeType"] == "image/jpeg"
    with Image.open(io.BytesIO(base64.b64decode(image["data"]))) as preview:
        assert max(preview.size) == core.PREVIEW_LONGEST_SIDE

    served = client.get(url.removeprefix(BASE), headers=bearer(PASSWORD))
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(served.content)) as full:
        assert full.size == (1088, 1360)

    # The model is told to show the preview inline next to the original link.
    preview_url = url.removesuffix(".png") + ".jpg"
    assert "Downloads require bearer authorization" in text["text"]
    assert f"]({url})" in text["text"]
    served_preview = client.get(preview_url.removeprefix(BASE), headers=bearer(PASSWORD))
    assert served_preview.status_code == 200
    assert served_preview.headers["content-type"] == "image/jpeg"
    assert served_preview.content == base64.b64decode(image["data"])


def test_bad_size_is_refused_before_spending(client, generator):
    result = call(client, {"prompt": "x", "size": "1000x1000"}, bearer(PASSWORD)).json()["result"]
    assert result["isError"] is True
    assert "divisible by 16" in result["content"][0]["text"]
    assert generator.calls == []


def test_generator_failure_reaches_the_model_as_a_tool_error(tmp_path):
    def refuse(*_):
        raise core.ImageError("image API answered 400: Your request was rejected")

    with make_client(make_config(tmp_path), refuse) as client:
        result = call(client, {"prompt": "x"}, bearer(PASSWORD)).json()["result"]
    assert result["isError"] is True
    assert "rejected" in result["content"][0]["text"]


def test_monthly_limit_survives_restart(tmp_path, generator):
    config = make_config(tmp_path, monthly_limit=2)
    with make_client(config, generator) as client:
        for _ in range(2):
            assert call(client, {"prompt": "x"}, bearer(PASSWORD)).json()["result"]["isError"] is False
        blocked = call(client, {"prompt": "x"}, bearer(PASSWORD)).json()["result"]
    assert blocked["isError"] is True
    assert "monthly limit" in blocked["content"][0]["text"]
    assert len(generator.calls) == 2

    # A restart must not reset the count.
    with make_client(config, generator) as client:
        assert call(client, {"prompt": "x"}, bearer(PASSWORD)).json()["result"]["isError"] is True
    assert len(generator.calls) == 2


def ok(response) -> dict:
    result = response.json()["result"]
    assert result["isError"] is False, result["content"][0]["text"]
    return result


def links(result: dict) -> list[str]:
    return [line.split(": ", 1)[1] for line in result["content"][0]["text"].splitlines() if line.startswith("Image ready")]


def test_default_is_sunburst_with_auto_size(client, generator):
    result = ok(call(client, {"prompt": "x"}, bearer(PASSWORD)))
    [request] = generator.calls
    assert request.model == "gpt-image-2.6-sunburst"
    assert request.size == "auto"
    assert request.output_format == "png" and request.n == 1
    assert "model: gpt-image-2.6-sunburst" in result["content"][0]["text"]


def test_server_default_model_comes_from_config(tmp_path, generator):
    with make_client(make_config(tmp_path, model="gpt-image-2.5-flare"), generator) as client:
        ok(call(client, {"prompt": "x"}, bearer(PASSWORD)))
    assert generator.calls[0].model == "gpt-image-2.5-flare"


def test_every_option_reaches_the_generator(client, generator):
    arguments = {
        "prompt": "a fox",
        "model": "gpt-image-2.6-flare",
        "size": "1536x1024",
        "quality": "high",
        "complexity": "low",
        "background": "opaque",
        "moderation": "low",
        "output_format": "webp",
        "output_compression": 70,
    }
    result = ok(call(client, arguments, bearer(PASSWORD)))
    [request] = generator.calls
    for key, value in arguments.items():
        assert getattr(request, key) == value, key
    assert "model: gpt-image-2.6-flare" in result["content"][0]["text"]

    [url] = links(result)
    assert url.endswith(".webp")
    served = client.get(url.removeprefix(BASE), headers=bearer(PASSWORD))
    assert served.headers["content-type"] == "image/webp"


def test_jpeg_original_does_not_collide_with_the_jpg_preview(client):
    result = ok(call(client, {"prompt": "x", "output_format": "jpeg"}, bearer(PASSWORD)))
    [url] = links(result)
    assert url.endswith(".jpeg")
    preview_url = url.removesuffix(".jpeg") + ".jpg"
    assert "Downloads require bearer authorization" in result["content"][0]["text"]
    original = client.get(url.removeprefix(BASE), headers=bearer(PASSWORD))
    preview = client.get(preview_url.removeprefix(BASE), headers=bearer(PASSWORD))
    assert original.status_code == preview.status_code == 200
    assert original.content != preview.content


def test_several_images_in_one_call(client, generator):
    result = ok(call(client, {"prompt": "x", "n": 2}, bearer(PASSWORD)))
    urls = links(result)
    assert len(urls) == 2 and len(set(urls)) == 2
    assert [item["type"] for item in result["content"]] == ["text", "image", "image"]
    assert "UTC month: 2 of 30" in result["content"][0]["text"]
    for url in urls:
        assert client.get(url.removeprefix(BASE), headers=bearer(PASSWORD)).status_code == 200


def test_n_over_the_remaining_budget_is_refused_before_spending(tmp_path, generator):
    with make_client(make_config(tmp_path, monthly_limit=2), generator) as client:
        blocked = call(client, {"prompt": "x", "n": 3}, bearer(PASSWORD)).json()["result"]
    assert blocked["isError"] is True
    assert "monthly limit" in blocked["content"][0]["text"]
    assert generator.calls == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"quality": "ultra"},
        {"output_compression": 50},
        {"output_format": "svg", "n": 2},
        {"size": "512x512"},
        {"frame_count": 4},
    ],
)
def test_bad_options_are_refused_before_spending(client, generator, arguments):
    result = call(client, {"prompt": "x", **arguments}, bearer(PASSWORD)).json()["result"]
    assert result["isError"] is True
    assert generator.calls == []


def test_svg_is_served_sandboxed_and_without_a_preview(client):
    result = ok(call(client, {"prompt": "x", "output_format": "svg"}, bearer(PASSWORD)))
    assert [item["type"] for item in result["content"]] == ["text"]
    assert "![preview]" not in result["content"][0]["text"]
    [url] = links(result)
    assert url.endswith(".svg")
    served = client.get(url.removeprefix(BASE), headers=bearer(PASSWORD))
    assert served.headers["content-type"].startswith("image/svg+xml")
    assert "sandbox" in served.headers["content-security-policy"]
    assert served.headers["x-content-type-options"] == "nosniff"


def test_animated_gif_options(client, generator):
    result = ok(
        call(client, {"prompt": "x", "output_format": "gif", "frame_count": 6, "frame_duration_ms": 150}, bearer(PASSWORD))
    )
    assert (generator.calls[0].frame_count, generator.calls[0].frame_duration_ms) == (6, 150)
    [url] = links(result)
    assert client.get(url.removeprefix(BASE), headers=bearer(PASSWORD)).headers["content-type"] == "image/gif"


def test_edit_uses_images_this_server_generated(client, generator):
    first = ok(call(client, {"prompt": "a room", "background": "transparent"}, bearer(PASSWORD)))
    [url] = links(first)
    original = client.get(url.removeprefix(BASE), headers=bearer(PASSWORD)).content
    name = url.rsplit("/", 1)[1]

    result = ok(
        call(
            client,
            {"prompt": "add a lamp", "images": [url, name], "mask": url, "quality": "high"},
            bearer(PASSWORD),
            tool="edit_image",
        )
    )
    request = generator.calls[1]
    assert request.prompt == "add a lamp" and request.quality == "high"
    assert request.model == "gpt-image-2.6-sunburst"
    assert [ref.data for ref in request.references] == [original, original]
    assert request.references[0].media_type == "image/png"
    assert request.mask is not None and request.mask.data == original
    assert len(links(result)) == 1


@pytest.mark.parametrize(
    "images",
    [
        ["https://elsewhere.example/i/20260101-" + "a" * 32 + ".png"],
        ["20260101-" + "a" * 32 + ".png"],
        ["../oauth-state.json"],
        [],
    ],
)
def test_edit_refuses_anything_but_our_own_files(client, generator, images):
    result = call(client, {"prompt": "x", "images": images}, bearer(PASSWORD), tool="edit_image").json()["result"]
    assert result["isError"] is True
    assert generator.calls == []


def test_edit_cannot_take_an_svg_as_input(client, generator):
    [url] = links(ok(call(client, {"prompt": "x", "output_format": "svg"}, bearer(PASSWORD))))
    result = call(client, {"prompt": "x", "images": [url]}, bearer(PASSWORD), tool="edit_image").json()["result"]
    assert result["isError"] is True
    assert len(generator.calls) == 1


# --- image links ------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/i/../secret.png",
        "/i/20260101-short.png",
        "/i/20260101-" + "a" * 32 + ".png",
        "/i/20260101-" + "a" * 32 + ".jpg",
        "/i/20260101-" + "a" * 32 + ".gif",
        "/i/x.txt",
    ],
)
def test_image_route_serves_only_existing_well_formed_names(client, path):
    assert client.get(path).status_code == 404


# --- configuration ----------------------------------------------------------


def test_config_rejects_short_token_and_missing_key():
    with pytest.raises(ConfigError):
        Config.from_env({"OPENAI_API_KEY": "sk", "IMAGE_MCP_TOKEN": "short"})
    with pytest.raises(ConfigError):
        Config.from_env({"IMAGE_MCP_TOKEN": "a" * 40})


def test_config_builds_public_url_from_railway_domain():
    config = Config.from_env(
        {"IMAGE_MCP_TOKEN": "a" * 40, "OPENAI_API_KEY": "sk", "RAILWAY_PUBLIC_DOMAIN": "railway.example.invalid"}
    )
    assert config.public_base_url == "https://railway.example.invalid"


def test_config_default_model_is_sunburst_unless_overridden():
    env = {"IMAGE_MCP_TOKEN": "a" * 40, "OPENAI_API_KEY": "sk"}
    assert Config.from_env(env).model == "gpt-image-2.6-sunburst"
    assert Config.from_env({**env, "IMAGE_MODEL": "gpt-image-2.5-flare"}).model == "gpt-image-2.5-flare"
