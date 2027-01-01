"""Keep both catalog drafts consistent with the distributed Docker server."""

import json
from pathlib import Path

from test_release_bundle import release

ROOT = Path(__file__).resolve().parents[1]
REPO = "icefreedomes-tech/image-studio-mcp"


def test_release_includes_only_approved_catalog_files():
    for name in ("server.json", "MCPRUSH.md"):
        assert release.public_path(name)
        assert not release.public_path(name + ".local")


def test_catalogs_share_one_persistent_local_install():
    manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    rush = (ROOT / "MCPRUSH.md").read_text(encoding="utf-8")
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert manifest["name"] == "io.github." + REPO
    assert manifest["repository"]["url"] == "https://github.com/" + REPO
    assert f'io.modelcontextprotocol.server.name="{manifest["name"]}"' in docker
    assert f'org.opencontainers.image.source="{manifest["repository"]["url"]}"' in docker
    assert not manifest.get("remotes")
    package, = manifest["packages"]
    assert package["registryType"] == "oci"
    assert package["identifier"] == f'ghcr.io/{REPO}:{manifest["version"]}'
    assert package["transport"] == {"type": "streamable-http", "url": "http://127.0.0.1:8000/mcp"}
    args = {arg["name"]: arg["value"] for arg in package["runtimeArguments"]}
    assert args == {"--publish": "127.0.0.1:8000:8000", "--volume": "image-studio-mcp-data:/data"}
    env = {item["name"]: item for item in package["environmentVariables"]}
    assert env.pop("DATA_DIR")["value"] == "/data"
    assert env.keys() == {"IMAGE_MCP_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY", "BFL_API_KEY"}
    for key, item in env.items():
        assert item["isSecret"] and not {"value", "default"}.intersection(item)
        assert item["isRequired"] is (key == "IMAGE_MCP_TOKEN")
    for value in (manifest["version"], manifest["repository"]["url"], package["transport"]["url"],
                  "Runs on the user’s machine", "default branch", *args.values()):
        assert value in rush


def test_catalog_install_uses_verified_checkout_and_same_volume_as_readme():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    rush = (ROOT / "MCPRUSH.md").read_text(encoding="utf-8")
    assert "README.md#install-the-reviewed-revision" in rush
    assert "git clone --no-checkout" in readme and "git switch --detach" in readme
    assert "git rev-parse HEAD" in readme
    for doc in (readme, rush):
        assert doc.index("PROJECT_KEY_HASHES") < doc.index("docker run")
        assert "image-studio-mcp-data:/data" in doc
        assert doc.count("docker run ") == 1
    assert next(line for line in rush.splitlines() if line.startswith("docker run ")) in readme


def test_server_info_version_matches_package_and_manifest(tmp_path):
    import image_mcp
    from test_app import PASSWORD, FakeGenerator, bearer, initialize, make_client, make_config

    manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert image_mcp.VERSION == manifest["version"] == "1.1.1"
    assert f'org.opencontainers.image.version="{image_mcp.VERSION}"' in docker
    with make_client(make_config(tmp_path), FakeGenerator()) as client:
        response = initialize(client, bearer(PASSWORD))
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["version"] == image_mcp.VERSION
