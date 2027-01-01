"""Bounded in-process jobs. No automatic replay after a crash."""
import asyncio
import base64
import json
import secrets
from dataclasses import replace

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import StrictBool, StrictStr

from . import core
from .library import access
from . import effects
from .admission import Admission

PROFILES = {
    "draft": dict(model=core.MODELS[1], quality="low"),
    "premium": dict(model=core.MODELS[0], quality="max"),
    "product_studio": dict(size="1024x1024", quality="high", complexity="low"),
    "product_interior": dict(size="1536x1024", quality="high", complexity="medium"),
    "social_media": dict(size="1088x1360", quality="medium", output_format="jpeg"),
    "advertising": dict(size="1920x1088", quality="high"),
    "infographic": dict(size="1024x1536", quality="high", complexity="high"),
}


def options(profile, model, args):
    if profile is not None and (not isinstance(profile, str) or profile not in PROFILES):
        raise ValueError("unknown profile")
    chosen = dict(PROFILES.get(profile, {}))
    chosen.update({k: v for k, v in args.items() if v is not None})
    chosen.setdefault("model", model)
    return chosen


class Queue:
    def __init__(self, build, run, validate=core.validate, admission=None):
        self.build = build
        self.run = run
        self.validate = validate
        self.admission = admission or Admission(1, max_pending=8)
        self.lock = asyncio.Lock()
        self.jobs = {}
        self.tasks = set()

    async def submit(self, items, project, progress):
        access(project)
        if not 1 <= len(items) <= 20 or len(self.tasks) >= 8:
            raise ValueError("use 1-20 items, up to 8 active batches")
        async def preflight(abandoned):
            for item in items:
                if abandoned.is_set():
                    return
                await asyncio.to_thread(self.prepare, project, item, progress, {})
        await self.admission.run(preflight)
        if len(self.tasks) >= 8:
            raise ValueError('up to 8 active batches')
        job = secrets.token_urlsafe(18)
        if len(self.jobs) >= 64:
            oldest = next(k for k, v in self.jobs.items() if v["status"] in ("failed", "completed", "cancelled"))
            del self.jobs[oldest]
        state = self.jobs[job] = dict(project=project, status="queued", results=[], total=len(items))
        task = asyncio.create_task(self.process(state, items, progress))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return job

    def prepare(self, project, item, progress, state):
        if not isinstance(item, dict):
            raise ValueError("each queue item must be an object")
        if "project" in item:
            raise ValueError("set project on queue_images, not inside items")
        if "prompt" not in item:
            raise ValueError("each queue item requires a prompt")
        if any(field in item and item[field] is None for field in ("images", "n")):
            raise ValueError("omit images or n instead of passing null")
        req = self.build(project=project, **item)
        if progress:
            def preview(data):
                image = core.decode_images({"data": [{"b64_json": data}]}, replace(req, background=None), None)[0]
                state["partial_jpeg"] = base64.b64encode(core.make_preview(image)).decode()
            req = replace(req, progress=preview)
        self.validate(req)
        return req

    async def process(self, state, items, progress):
        async with self.lock:
            for item in items:
                if state["status"] == "cancelled":
                    return
                state["status"] = "running"
                try:
                    access(state["project"])
                    output = await self.run(lambda: self.prepare(state["project"], item, progress, state), state["project"], state)
                    state["results"].append(output[0].text)
                except Exception as exc:
                    if state["status"] == "cancelled":
                        return
                    state["status"] = "failed"
                    state["reason"] = str(exc) if isinstance(exc, (ValueError, core.ImageError)) else "Check history"
                    return
                finally:
                    state.pop("partial_jpeg", None)
            if state["status"] != "cancelled":
                state["status"] = "completed"

    def lookup(self, job):
        state = self.jobs[job]
        access(state["project"])
        return state


def job_tools(mcp, queue, router):
    @mcp.tool(annotations=effects.READ)
    def list_profiles() -> str:
        """OpenAI-only presets; explicit arguments override presets. Empty if OpenAI is not configured."""
        return json.dumps(PROFILES if router.configured("openai") else {})

    @mcp.tool(annotations=effects.READ)
    def list_models() -> str:
        """Models for configured providers only; account permissions may vary."""
        return json.dumps(router.models())

    @mcp.tool(annotations=effects.READ)
    def list_providers() -> str:
        """List provider capabilities, exact model IDs and configured status without exposing secrets."""
        return json.dumps(router.describe())

    @mcp.tool(annotations=effects.PAID)
    async def queue_images(items: list[dict], project: StrictStr = "default", progress: StrictBool = False) -> str:
        """Queue 1-20 paid generate_image or edit_image requests in memory. Set project once.

        Each dispatched item sends its prompt and selected images to its chosen provider,
        consumes attempts and records history. Saved outputs persist across restarts, jobs do not.
        Progress supports single OpenAI raster generations only. Poll get_job for results
        and use get_image_preview with each final raster original link.
        """
        try:
            return await queue.submit(items, project, progress)
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.READ)
    async def get_job(job: str) -> str:
        """Inspect status, latest partial_jpeg (base64) and result links."""
        try:
            return json.dumps(queue.lookup(job))
        except KeyError as error:
            raise ToolError("unknown job") from error
        except ValueError as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.REMOVE)
    async def cancel_job(job: str) -> str:
        """Cancel remaining items in this project job. A running item can finish and still count."""
        try:
            state = queue.lookup(job)
        except KeyError as error:
            raise ToolError("unknown job") from error
        except ValueError as error:
            raise ToolError(str(error)) from error
        if state["status"] in ("running", "queued"):
            state["status"] = "cancelled"
        return state["status"]
