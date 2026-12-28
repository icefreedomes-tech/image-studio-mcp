import json
import pytest
from test_core import core, request, b64, image_bytes, reference
from test_app import sign_in, initialize, bearer, make_config, make_client, FakeGenerator


@pytest.mark.parametrize("asked,received", [(1, 2), (2, 1)])
def test_wrong_count(asked, received):
    with pytest.raises(core.ImageError):
        core.decode_images({"data": [{"b64_json": b64(image_bytes(32, 48))}] * received}, request(n=asked), None)


@pytest.mark.parametrize("options", [dict(model="bogus"), dict(model="gpt-image-2.5-flare", complexity="high"),
                                    dict(references=(reference(b"a"),) * 17)])
def test_invalid(options):
    with pytest.raises(core.ImageError):
        core.validate(request(**options))


def test_markup():
    base = reference(image_bytes(32, 32))
    overlay = reference(image_bytes(32, 32, mode="RGBA"))
    req = request(references=(base,), markup=overlay)
    core.validate(req)
    body, kind = core.edit_body(req)
    assert kind == "application/json"
    assert json.loads(body)["markup"]["image_url"].endswith(b64(overlay.data))
    for bad in (base, reference(image_bytes(64, 32, mode="RGBA"))):
        with pytest.raises(core.ImageError):
            core.validate(request(references=(base,), markup=bad))
    with pytest.raises(core.ImageError):
        core.validate(request(references=(base,), markup=overlay, mask=overlay))


def test_deleted_state(tmp_path):
    cfg = make_config(tmp_path)
    with make_client(cfg, FakeGenerator()) as client:
        auth = bearer(sign_in(client)["access_token"])
        cfg.oauth_state_file.unlink()
        assert initialize(client, auth).status_code == 401
