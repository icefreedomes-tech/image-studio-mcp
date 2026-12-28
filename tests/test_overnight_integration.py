"""Independent regressions for unified runtime admission, origin and failure accounting."""
import asyncio
import base64
import hashlib
import json
import pathlib
import threading

import httpx
import pytest
from starlette.testclient import TestClient

from image_mcp import core, provider_grok
from image_mcp.admission import Admission
from image_mcp.app import Config, ConfigError, build_app
from image_mcp.ledger import Ledger
from image_mcp.oauth import SingleUserOAuthProvider
from test_app import BASE, PASSWORD, FakeGenerator, bearer, fake_image, make_client, make_config, call
from test_release import invoke


def test_exact_host_origin_and_authorized_browser(tmp_path):
    cfg = make_config(tmp_path, allowed_origins=("https://client.example",))
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    headers = {**bearer(PASSWORD), "Accept": "application/json,text/event-stream", "Content-Type": "application/json"}
    with make_client(cfg, FakeGenerator()) as client:
        assert client.post("/mcp", json=payload, headers={**headers, "Host": "other.example"}).status_code == 421
        assert client.post("/mcp", json=payload, headers={**headers, "Origin": "https://other.example"}).status_code == 403
        for origin in (BASE, "https://client.example"):
            assert client.post("/mcp", json=payload, headers={**headers, "Origin": origin}).status_code == 200
        assert client.post("/mcp", json=payload, headers=headers).status_code == 200


@pytest.mark.parametrize("url", ["https://example.test/mcp", "http://remote.example", "https://u@host.example", "https://*.example", "https://example.test:0", "https://example.test?x=1"])
def test_invalid_origin_rejected_in_config(url):
    with pytest.raises(ConfigError):
        Config.from_env({"IMAGE_MCP_TOKEN": PASSWORD, "OPENAI_API_KEY": "synthetic", "PUBLIC_BASE_URL": url})


def test_loopback_aliases_and_wrong_port(tmp_path):
    cfg = make_config(tmp_path, public_base_url="http://127.0.0.1:8000")
    headers = {**bearer(PASSWORD), "Accept": "application/json,text/event-stream", "Content-Type": "application/json"}
    payload = {"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}
    with TestClient(build_app(cfg, FakeGenerator()), base_url=cfg.public_base_url) as client:
        assert client.post("/mcp", json=payload, headers={**headers,"Host":"localhost:8000","Origin":"http://localhost:8000"}).status_code == 200
        assert client.post("/mcp", json=payload, headers={**headers,"Host":"localhost:8001"}).status_code == 421


def test_paid_decode_failure_retains_known_usage(tmp_path, monkeypatch):
    def fail(key, request):
        raise core.ImageError("provider image was malformed", usage={"cost_in_usd_ticks": 200000000})
    monkeypatch.setattr(provider_grok, "generate", fail)
    cfg = make_config(tmp_path, xai_api_key="grok-test")
    with make_client(cfg, FakeGenerator()) as client:
        result = call(client, {"provider":"grok","prompt":"synthetic"}, bearer(PASSWORD)).json()["result"]
        assert result["isError"]
        history = json.loads(invoke(client,"get_history"))
        assert history[0]["status"] == "failed" and history[0]["estimated_usd"] == pytest.approx(.02)
        assert history[0]["result"]["usage"]["cost_in_usd_ticks"] == 200000000
        assert json.loads(invoke(client,"get_budget"))["used"] == 1


def test_svg_total_cannot_be_underreported(tmp_path):
    def svg(key, request):
        image = fake_image("svg", 64, 64, False)
        return core.Generation((image,), "synthetic", {"input_tokens_details":{"text_tokens":1,"image_tokens":1}, "output_tokens":10,"svg_usage":{"output_tokens":4}})
    with make_client(make_config(tmp_path), svg) as client:
        result = invoke(client,"generate_image",prompt="vector",output_format="svg")
        assert "unpriced" in result and "Estimated USD:" not in result
        assert json.loads(invoke(client,"get_usage"))["estimated_usd"] is None


def test_combined_reference_limit_checked_before_second_file_read(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    fake = FakeGenerator()
    img = fake_image("png", 64, 64, False)
    with make_client(cfg, fake) as client:
        url = invoke(client,"upload_image",data=base64.b64encode(img.data).decode())
        filename = url.rsplit('/',1)[1]
        path = cfg.image_dir / filename
        size = path.stat().st_size
        monkeypatch.setattr(core,"MAX_TOTAL_REFERENCE_BYTES",size+size//2)
        reads=[]
        old_open = pathlib.Path.open
        def counted(file,*args,**kwargs):
            if file == path:
                reads.append(file)
            return old_open(file,*args,**kwargs)
        monkeypatch.setattr(pathlib.Path,"open",counted)
        result = call(client,{"prompt":"combine","images":[url,url]},bearer(PASSWORD),"edit_image").json()["result"]
        assert result["isError"] and len(reads)==1 and fake.calls==[]
        assert json.loads(invoke(client,"get_budget"))["used"]==0


@pytest.mark.parametrize("raw", ["[]", "{", '{"Invalid":"'+'a'*64+'"}', '{"demo":"not-a-digest"}', '{"demo":[]}', json.dumps({"demo":hashlib.sha256(PASSWORD.encode()).hexdigest()}), json.dumps({"a":"b"*64,"c":"b"*64})])
def test_project_digest_config_fails_early_without_echo(tmp_path,monkeypatch,raw):
    monkeypatch.setenv("PROJECT_KEY_HASHES",raw)
    with pytest.raises(ValueError,match="PROJECT_KEY_HASHES"):
        SingleUserOAuthProvider(PASSWORD,tmp_path/"oauth.json",BASE)


def test_admission_cancelled_before_dispatch_and_lease_retained():
    async def scenario():
        admission=Admission(1,3)
        started,release,second=asyncio.Event(),asyncio.Event(),asyncio.Event()
        paid=[]
        async def first(abandoned):
            started.set(); await release.wait()
            if not abandoned.is_set(): paid.append(True)
        async def later(abandoned):
            second.set()
        task=asyncio.create_task(admission.run(first)); await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        follower=asyncio.create_task(admission.run(later))
        await asyncio.sleep(.01)
        assert not second.is_set() and admission.pending==2
        release.set(); await follower
        assert second.is_set() and not paid and admission.pending==0
    asyncio.run(scenario())


def test_disconnected_mcp_request_finishes_paid_work_once(tmp_path):
    started,release=threading.Event(),threading.Event()
    calls=[]
    def generate(key,request):
        calls.append(request.prompt); started.set()
        assert release.wait(5)
        return core.Generation((fake_image("png",1024,1024,False),),"synthetic",{})
    cfg=make_config(tmp_path)
    app=build_app(cfg,generate)
    async def scenario():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(base_url=BASE,transport=httpx.ASGITransport(app=app)) as client:
                body={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"generate_image","arguments":{"prompt":"one paid dispatch"}}}
                headers={**bearer(PASSWORD),"Accept":"application/json,text/event-stream","Content-Type":"application/json"}
                job=asyncio.create_task(client.post("/mcp",json=body,headers=headers))
                assert await asyncio.to_thread(started.wait,3)
                job.cancel()
                try:
                    await job
                except asyncio.CancelledError:
                    pass
                finally:
                    release.set()
                ledger=Ledger(cfg.data_dir,cfg.monthly_limit)
                for _ in range(100):
                    entries=ledger.history("default",10,0)
                    if entries and entries[0]["status"]=="done": break
                    await asyncio.sleep(.03)
                assert len(calls)==1 and ledger.budget()["used"]==1
                assert entries[0]["status"]=="done" and entries[0]["result"]["images"]
    asyncio.run(scenario())


def test_concurrent_uploads_normalize_one_at_a_time(tmp_path, monkeypatch):
    from image_mcp import library
    old=library.uploaded
    started,release=threading.Event(),threading.Event()
    calls=[]
    def blocked(data):
        calls.append(data)
        if len(calls)==1:
            started.set(); assert release.wait(5)
        return old(data)
    monkeypatch.setattr(library,"uploaded",blocked)
    cfg=make_config(tmp_path)
    app=build_app(cfg,FakeGenerator())
    image=base64.b64encode(fake_image("png",32,32,False).data).decode()
    async def scenario():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(base_url=BASE,transport=httpx.ASGITransport(app=app)) as client:
                body={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"upload_image","arguments":{"data":image}}}
                headers={**bearer(PASSWORD),"Accept":"application/json,text/event-stream","Content-Type":"application/json"}
                first=asyncio.create_task(client.post("/mcp",json=body,headers=headers))
                assert await asyncio.to_thread(started.wait,3)
                second=asyncio.create_task(client.post("/mcp",json=body,headers=headers))
                try:
                    await asyncio.sleep(.05)
                    assert len(calls)==1
                finally:
                    release.set()
                for response in await asyncio.gather(first,second):
                    assert not response.json()["result"]["isError"]
                assert len(calls)==2
                ledger=Ledger(cfg.data_dir,cfg.monthly_limit)
                assert ledger.budget()["used"]==0 and len(ledger.files("default"))==2
    asyncio.run(scenario())


def test_openai_estimate_preserves_unknown_svg_and_nonimage_output_cost():
    from image_mcp.ledger import estimate
    usage={"input_tokens_details":{"text_tokens":10,"image_tokens":20}, "output_tokens":100}
    value=estimate(core.MODELS[0],usage)
    assert value==pytest.approx(.00321)
    assert estimate(core.MODELS[0],{**usage,"svg_usage":{"output_tokens":50}}) is None
    assert estimate(core.MODELS[0],{**usage,"output_tokens_details":{"image_tokens":99,"text_tokens":1}}) is None
    assert estimate(core.MODELS[0],{**usage,"output_tokens_details":{"image_tokens":99,"text_tokens":0}}) is None
    assert estimate(core.MODELS[0],{**usage,"output_tokens_details":{"image_tokens":100,"text_tokens":0}})==value
