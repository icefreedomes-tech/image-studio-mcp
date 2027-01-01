"""Authenticated Image Studio MCP service. Image links require access by default."""

from __future__ import annotations

import asyncio
import base64
import logging
import json
import os
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from typing import Literal, Optional
from pydantic import StrictInt, StrictStr

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ImageContent, TextContent
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, Response

from . import VERSION, core, router as routing, provider_common
from .ledger import Ledger, DEFAULT_LIMIT, WARNING_PERCENT, estimate
from . import effects
from .admission import Admission
from .jobs import Queue, job_tools, options
from .library import access, library_tools
from mcp.server.auth.middleware.auth_context import get_access_token
from .oauth import SingleUserOAuthProvider, parse_project_key_hashes

log = logging.getLogger("image_mcp")

DEFAULT_MODEL = "gpt-image-2.6-sunburst"
MIN_TOKEN_LENGTH = 32
PREVIEW_EXTENSION = "jpg"
FILE_NAME = re.compile(r"^\d{8}-[A-Za-z0-9_-]{32}\.(png|jpeg|webp|gif|svg|jpg)$")
MEDIA_TYPES = {**core.MEDIA_TYPES, PREVIEW_EXTENSION: "image/jpeg"}
# An SVG opened directly could carry script; serve it as an inert document.
SVG_HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"}

# The tool schemas list the allowed values, so the model sees every choice.
Quality = Literal[core.QUALITIES]  # type: ignore[valid-type]
Complexity = Literal[core.COMPLEXITIES]  # type: ignore[valid-type]
Background = Literal[core.BACKGROUNDS]  # type: ignore[valid-type]
OutputFormat = Literal[core.OUTPUT_FORMATS]  # type: ignore[valid-type]
Moderation = Literal[core.MODERATIONS]  # type: ignore[valid-type]

Generator = Callable[[str, core.ImageRequest], core.Generation]
Content = list[TextContent | ImageContent]


class ConfigError(Exception):
    pass


_LOOPBACK = ("localhost", "127.0.0.1", "::1")


def parse_origin(value: str):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or any(ord(char) <= 32 or ord(char) == 127 for char in value)
                or "*" in value or "\\" in value):
            raise ValueError
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        if port == 0:
            raise ValueError
        if parsed.scheme == "http" and parsed.hostname not in _LOOPBACK:
            raise ValueError
        return parsed, port
    except (ValueError, TypeError) as error:
        raise ConfigError("PUBLIC_BASE_URL and allowed origins must be exact HTTPS origins (HTTP loopback allowed)") from error


def transport_settings(config):
    parsed, port = parse_origin(config.public_base_url)
    default_port = 443 if parsed.scheme == "https" else 80
    names = _LOOPBACK if parsed.hostname in _LOOPBACK else (parsed.hostname,)
    hosts, origins = set(), set()
    for name in names:
        host = f"[{name}]" if ":" in name else name
        hosts.add(f"{host}:{port}")
        origins.add(f"{parsed.scheme}://{host}:{port}")
        if port == default_port:
            hosts.add(host)
            origins.add(f"{parsed.scheme}://{host}")
    hosts.add(parsed.netloc)
    origins.add(config.public_base_url.rstrip("/"))
    for value in config.allowed_origins:
        extra, extra_port = parse_origin(value)
        origins.add(value.rstrip("/"))
        if extra_port == (443 if extra.scheme == "https" else 80):
            h = f"[{extra.hostname}]" if ":" in extra.hostname else extra.hostname
            origins.add(f"{extra.scheme}://{h}")
    return TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                     allowed_hosts=sorted(hosts), allowed_origins=sorted(origins))

@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    openai_api_key: str = field(repr=False)
    data_dir: Path
    public_base_url: str
    monthly_limit: int = DEFAULT_LIMIT
    model: str = DEFAULT_MODEL
    public_links: bool = False
    storage_limit_bytes: int = 1024**3
    max_body_bytes: int = 20 * 1024**2
    gemini_api_key: str = field(default='', repr=False)
    xai_api_key: str = field(default='', repr=False)
    bfl_api_key: str = field(default='', repr=False)
    allowed_origins: tuple[str, ...] = ()
    project_key_hashes: tuple[tuple[str, str], ...] | None = None

    @property
    def provider_keys(self):
        return {'openai': self.openai_api_key, 'gemini': self.gemini_api_key,
                'grok': self.xai_api_key, 'flux': self.bfl_api_key}

    @property
    def image_dir(self) -> Path:
        return self.data_dir / "images"

    @property
    def oauth_state_file(self) -> Path:
        return self.data_dir / "oauth-state.json"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        env = dict(os.environ if env is None else env)

        token = env.get("IMAGE_MCP_TOKEN", "")
        if len(token) < MIN_TOKEN_LENGTH:
            raise ConfigError(f"IMAGE_MCP_TOKEN must be at least {MIN_TOKEN_LENGTH} characters")
        keys = {"openai": env.get("OPENAI_API_KEY", "").strip(),
                "gemini": env.get("GEMINI_API_KEY", "").strip(),
                "grok": env.get("XAI_API_KEY", "").strip(),
                "flux": env.get("BFL_API_KEY", "").strip()}
        if any("\r" in key or "\n" in key for key in keys.values()):
            raise ConfigError("provider credentials cannot contain line breaks")
        try:
            model = routing.default_model(keys, env.get("IMAGE_MODEL"))
        except core.ImageError as error:
            raise ConfigError(str(error)) from error

        base_url = env.get("PUBLIC_BASE_URL", "")
        if not base_url and env.get("RAILWAY_PUBLIC_DOMAIN"):
            base_url = f"https://{env['RAILWAY_PUBLIC_DOMAIN']}"
        if not base_url:
            base_url = f"http://127.0.0.1:{env.get('PORT', '8000')}"
        parse_origin(base_url)
        allowed_origins = tuple(v.strip().rstrip('/') for v in env.get('IMAGE_MCP_ALLOWED_ORIGINS', '').split(',') if v.strip())
        for origin in allowed_origins:
            parse_origin(origin)

        try:
            monthly_limit = int(env.get("MONTHLY_LIMIT", str(DEFAULT_LIMIT)))
        except ValueError as error:
            raise ConfigError("MONTHLY_LIMIT must be a whole number") from error

        if monthly_limit <= 0:
            raise ConfigError("MONTHLY_LIMIT must be positive")
        mount = env.get("RAILWAY_VOLUME_MOUNT_PATH")
        if mount and not Path(env.get("DATA_DIR", "data")).resolve().is_relative_to(Path(mount).resolve()):
            raise ConfigError("DATA_DIR must be on the persistent volume")
        try:
            storage_limit = int(env.get("IMAGE_MCP_STORAGE_LIMIT_BYTES", str(1024**3)))
            body_limit = int(env.get("IMAGE_MCP_MAX_BODY_BYTES", str(20 * 1024**2)))
        except ValueError as error:
            raise ConfigError("storage and body limits must be integers") from error
        public_links = env.get("IMAGE_MCP_PUBLIC_LINKS", "false").lower()
        if storage_limit <= 0 or body_limit <= 0 or public_links not in ("true", "false"):
            raise ConfigError("limits must be positive and IMAGE_MCP_PUBLIC_LINKS true or false")
        try:
            project_keys = parse_project_key_hashes(env.get("PROJECT_KEY_HASHES", "{}"), token)
        except ValueError as error:
            raise ConfigError(str(error)) from error
        return cls(
            token=token,
            openai_api_key=keys["openai"],
            data_dir=Path(env.get("DATA_DIR", "data")),
            public_base_url=base_url.rstrip("/"),
            monthly_limit=monthly_limit,
            model=model,
            gemini_api_key=keys['gemini'], xai_api_key=keys['grok'], bfl_api_key=keys['flux'],
            public_links=public_links == "true", storage_limit_bytes=storage_limit, max_body_bytes=body_limit,
            allowed_origins=allowed_origins,
            project_key_hashes=tuple(sorted(project_keys.items())),
        )


def pending_marker(directory, stem):
    return directory / f".pending-{stem}.json"


def clear_pending(directory, stem):
    try:
        pending_marker(directory, stem).unlink(missing_ok=True)
    except OSError:
        log.warning("Could not clear committed image marker")


def recover_pending(directory, ledger):
    """Only remove interrupted files recorded by this version, never legacy files."""
    for marker in directory.glob(".pending-*.json"):
        stem = marker.name.removeprefix(".pending-").removesuffix(".json")
        try:
            extensions = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(extensions, list) or not extensions or any(
                ext not in MEDIA_TYPES or not FILE_NAME.fullmatch(f"{stem}.{ext}") for ext in extensions
            ):
                continue
            original = next(ext for ext in extensions if ext != PREVIEW_EXTENSION)
            if ledger.file_project(f"{stem}.{original}") is None:
                for extension in extensions:
                    (directory / f"{stem}.{extension}").unlink(missing_ok=True)
            marker.unlink()
        except (OSError, ValueError, StopIteration, TypeError):
            log.warning("An interrupted image marker requires manual review")


def save_image(image_dir: Path, image: core.GeneratedImage, preview: bytes | None) -> str:
    """Write the original and its preview under one random stem; return the stem."""

    image_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{datetime.now(timezone.utc).strftime('%Y%m%d')}-{secrets.token_urlsafe(24)}"
    files = [(image.extension, image.data)]
    if preview is not None:
        files.append((PREVIEW_EXTENSION, preview))
    marker = pending_marker(image_dir, stem)
    if any((image_dir / f"{stem}.{ext}").exists() for ext, _ in files):
        raise FileExistsError("image stem already exists")
    with marker.open("x", encoding="utf-8") as file:
        json.dump([ext for ext, _ in files], file)
        file.flush()
        os.fsync(file.fileno())
    written = []
    try:
        for extension, data in files:
            path = image_dir / f"{stem}.{extension}"
            with path.open("xb") as destination:
                written.append(path)
                destination.write(data)
                destination.flush()
                os.fsync(destination.fileno())
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        clear_pending(image_dir, stem)
        raise
    return stem


def load_reference(config: Config, link: str, role: str, max_bytes=core.MAX_REFERENCE_BYTES) -> core.Reference:
    """Read an input image from this server's own files, named by its link."""

    prefix = f"{config.public_base_url}/i/"
    name = link.strip()
    if name.startswith(prefix):
        name = name[len(prefix):]
    if not FILE_NAME.fullmatch(name):
        raise ToolError(f"{role} must be a link to an image this server generated ({prefix}...), got {link!r}")
    extension = name.rsplit(".", 1)[1]
    if extension in ("svg", "gif"):
        raise ToolError(f"{role} must be a still PNG, JPEG or WebP")
    path = config.image_dir / name
    if not path.is_file():
        raise ToolError(f"{role} {name} is not on this server")
    limit = min(core.MAX_REFERENCE_BYTES, max_bytes)
    if limit <= 0 or path.stat().st_size > limit:
        raise ToolError(f"{role} exceeds the reference byte limit (12 MiB each, 48 MiB combined or lower provider limit)")
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ToolError("reference exceeds combined byte limit")
    return core.Reference(data=data, filename=name, media_type=MEDIA_TYPES[extension])


def _summary(config: Config, request: core.ImageRequest, saved: list[tuple[str, core.GeneratedImage, bool]],
             generation: core.Generation, budget: Ledger) -> str:
    base = f"{config.public_base_url}/i"
    lines = []
    for stem, image, has_preview in saved:
        lines.append(f"Image ready: {base}/{stem}.{image.extension}")
        if has_preview:
            lines.append(f"Preview: {base}/{stem}.{PREVIEW_EXTENSION}")
    lines.append("Show the user every attached preview. Downloads require bearer authorization." if not config.public_links else "Show the user every image, in this form:")
    for stem, image, has_preview in saved:
        url = f"{base}/{stem}.{image.extension}"
        if has_preview:
            if config.public_links:
                lines.append(f"![preview]({base}/{stem}.{PREVIEW_EXTENSION})")
            lines.append(f"[Full-size original ({image.width}x{image.height} {image.extension.upper()})]({url})")
        else:
            lines.append(f"[{image.extension.upper()} original]({url})")
    lines += [
        "",
        f"Requested size: {request.size}, model: {request.model}, format: {request.output_format}",
        f"Provider: {request.provider or 'openai'}; aspect ratio: {request.aspect_ratio or 'default'}; resolution: {request.resolution or 'default'}",
        f"Request id: {generation.request_id or 'n/a'}",
        f"UTC month: {budget.budget()['used']} of {config.monthly_limit}",
    ]
    lines.extend(f"Warning: {warning}" for warning in generation.warnings)
    return "\n".join(lines)


class ImageServer(MCPServer):
    """Check paid arguments before the SDK drops extra fields during binding."""

    paid_tools = frozenset({"generate_image", "edit_image", "queue_images"})

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            if tool.name in self.paid_tools:
                tool.input_schema["additionalProperties"] = False
        return tools

    async def call_tool(self, name, arguments, context=None):
        if name in self.paid_tools:
            tool = next(t for t in await self.list_tools() if t.name == name)
            if arguments.keys() - tool.input_schema["properties"].keys():
                raise ToolError("Unsupported image arguments. Check the tool schema before submitting.")
            # The SDK pre-parses JSON strings on optional fields, including "null".
            for key, value in arguments.items():
                if key not in ("prompt", "project") and isinstance(value, str) and value.strip() == "null":
                    raise ToolError("Omit unused image options instead of sending the text 'null'.")
        return await super().call_tool(name, arguments, context)


def build_mcp(config: Config, generator: Generator) -> MCPServer:
    router = routing.Router(config.provider_keys, config.model, generator)
    provider = SingleUserOAuthProvider(
        config.token,
        config.oauth_state_file,
        config.public_base_url,
        project_keys=dict(config.project_key_hashes) if config.project_key_hashes is not None else None,
    )
    mcp = ImageServer(
        "Image Studio MCP",
        version=VERSION,
        instructions=(
            "Choose a provider and model with list_providers. Never switch providers automatically. "
            "Generation, editing and queued items can cost money. Generate once per request and ask before making variations or "
            "raising quality, size or n. Show the user every attached preview and the original link. "
            + ("Use Markdown images for shared previews." if config.public_links else
               "Original links require bearer authorization; do not embed credentials or unsecured Markdown images.")
        ),
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=config.public_base_url,
            resource_server_url=f"{config.public_base_url}/mcp",
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )
    budget = Ledger(config.data_dir, config.monthly_limit)
    budget.import_originals(config.image_dir, FILE_NAME)
    budget.recover()
    recover_pending(config.image_dir, budget)
    storage_lock = threading.RLock()

    def check_storage(additional):
        total = sum(p.stat().st_size for p in config.image_dir.glob("*") if p.is_file())
        if total + additional > config.storage_limit_bytes:
            raise core.ImageError("image storage limit reached")

    def cleanup(stem, extension):
        for suffix in (extension, PREVIEW_EXTENSION):
            (config.image_dir / f"{stem}.{suffix}").unlink(missing_ok=True)
        clear_pending(config.image_dir, stem)

    def bounded_save(directory, image, preview):
        check_storage(len(image.data) + len(preview or b""))
        return save_image(directory, image, preview)

    library_tools(mcp, config, budget, provider, bounded_save, FILE_NAME, storage_lock, cleanup, lambda stem: clear_pending(config.image_dir, stem))

    def build(prompt: str, project: str, profile=None, images=None, mask=None, markup=None, **args):
        access(project)
        if not isinstance(prompt, str) or (images is not None and not isinstance(images, list)):
            raise ValueError("use a text prompt and image array")
        for key in ("n", "frame_count", "frame_duration_ms", "output_compression"):
            if args.get(key) is not None and type(args[key]) is not int:
                raise ValueError(f"{key} must be an integer")
        if images is not None and not 1 <= len(images) <= core.MAX_REFERENCES:
            raise ValueError("use 1-16 images")
        if set(args) - {f.name for f in fields(core.ImageRequest)} or {"references", "progress"} & args.keys():
            raise ValueError("unsupported arguments")

        name, selected_model = router.resolve(args.get("provider"), args.get("model"))
        remaining = core.MAX_TOTAL_REFERENCE_BYTES
        if name == "gemini":
            remaining = min(remaining, routing.provider_gemini.MAX_INLINE_BYTES)

        def ref(link, role):
            nonlocal remaining
            if not isinstance(link, str):
                raise ValueError("reference must be a string")
            filename = link.strip().removeprefix(config.public_base_url + "/i/")
            with storage_lock:
                if not FILE_NAME.fullmatch(filename) or not budget.info(project, filename.removesuffix(".jpg"), preview=filename.endswith(".jpg")):
                    raise ValueError("unknown project image")
                result = load_reference(config, link, role, remaining)
                remaining -= len(result.data)
                return result

        if name != "openai" and profile is not None:
            raise core.ImageError("presets currently support OpenAI only; choose native provider options explicitly")
        chosen = options(profile, selected_model, args)
        chosen["provider"], chosen["model"] = router.resolve(name, chosen["model"])
        if name == "openai":
            chosen["size"] = core.canonical_size(chosen.get("size", "auto"))
        return core.ImageRequest(
            prompt=prompt, **chosen,
            references=tuple(ref(link, "image") for link in images or []),
            mask=ref(mask, "mask") if mask is not None else None,
            markup=ref(markup, "markup") if markup is not None else None,
        )

    async def direct(args):
        try:
            return await run(lambda: build(**{k: v for k, v in args.items() if k != "direct"}), args["project"])
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    def save_all(generation, event, cost):
        saved, previews = [], []
        with storage_lock:
            try:
                for image in generation.images:
                    preview = core.make_preview(image)
                    stem = bounded_save(config.image_dir, image, preview)
                    saved.append((stem, image, preview is not None))
                    if preview:
                        previews.append(ImageContent(type="image", data=base64.b64encode(preview).decode(), mime_type="image/jpeg"))
                names = [f"{stem}.{img.extension}" for stem, img, _ in saved]
                result = dict(images=[config.public_base_url + "/i/" + name for name in names],
                              usage=generation.usage, request_id=generation.request_id, warnings=list(generation.warnings))
                budget.finish(event, result, names, cost)
            except BaseException:
                for stem, image, _ in saved:
                    cleanup(stem, image.extension)
                raise
            for stem, _, _ in saved:
                clear_pending(config.image_dir, stem)
        return saved, previews

    admission = Admission(2)

    async def run(build_request, project: str, state=None) -> Content:
        async def execute(abandoned):
            def check_cancelled():
                if abandoned.is_set() or (state is not None and state["status"] == "cancelled"):
                    raise ValueError("job cancelled before dispatch")

            check_cancelled()
            token = get_access_token()
            if token is None or not await provider.load_access_token(token.token):
                raise ValueError("access revoked")
            request = await asyncio.to_thread(build_request)
            await asyncio.to_thread(router.validate, request)
            check_cancelled()
            if not await provider.load_access_token(token.token):
                raise ValueError('access revoked')
            check_cancelled()
            settings = {f.name: getattr(request, f.name) for f in fields(request)
                        if f.name not in ("references", "mask", "markup", "progress")}
            settings["images"] = [ref.filename for ref in request.references]
            for role in ("mask", "markup"):
                overlay = getattr(request, role)
                if overlay is not None:
                    settings[role] = overlay.filename
            with storage_lock:
                check_storage(core.minimum_storage_bytes(request))
            event, warn = budget.reserve(project, request.n, settings)
            warning = f"Warning: {WARNING_PERCENT}% of monthly allowance reached." if warn else ""
            if warn:
                log.warning(warning)
            cost, usage = None, {}
            try:
                generation = await asyncio.to_thread(router.generate, request)
                usage = generation.usage
                cost = None if request.output_format == "svg" else estimate(request.model, usage)
                if len(generation.images) != request.n:
                    raise core.ImageError("unexpected image count")
                saved, previews = await asyncio.to_thread(save_all, generation, event, cost)
            except asyncio.CancelledError:
                budget.finish(event, {'warning': warning, 'usage': usage}, cost=cost, status='interrupted')
                raise
            except Exception as exc:
                if isinstance(exc, core.ImageError) and exc.usage:
                    usage = provider_common.safe_usage(exc.usage)
                    cost = None if request.output_format == "svg" else estimate(request.model, usage)
                budget.finish(event, {"warning": warning, "usage": usage}, cost=cost, status="failed")
                reason = str(exc) if isinstance(exc, core.ImageError) else "Image processing failed"
                raise ValueError(reason + " " + warning) from exc
            log.info("Saved %d images for event %d", len(saved), event)
            summary = _summary(config, request, saved, generation, budget)
            if cost is not None:
                summary += f"\nEstimated USD: {cost:.6f}"
            elif request.output_format == "svg":
                summary += "\nUSD total unpriced: SVG authoring is billed separately."
            return [TextContent(type="text", text=summary + "\n" + warning), *previews]

        return await admission.run(execute)

    job_tools(mcp, Queue(build, run, router.validate), router)

    @mcp.tool(annotations=effects.PAID)
    async def generate_image(
        prompt: StrictStr,
        model: Optional[StrictStr] = None,
        provider: Optional[StrictStr] = None,
        aspect_ratio: Optional[StrictStr] = None,
        resolution: Optional[StrictStr] = None,
        size: Optional[StrictStr] = None,
        quality: Optional[Quality] = None,
        complexity: Optional[Complexity] = None,
        background: Optional[Background] = None,
        output_format: Optional[OutputFormat] = None,
        output_compression: Optional[StrictInt] = None,
        moderation: Optional[Moderation] = None,
        n: StrictInt = 1,
        frame_count: Optional[StrictInt] = None,
        frame_duration_ms: Optional[StrictInt] = None,
        project: StrictStr = "default",
        profile: Optional[StrictStr] = None,
    ) -> Content:
        """Generate images from a prompt. Return original links and available raster previews.

        This paid call sends the prompt to one provider. It reserves attempts before dispatch,
        records project history even on provider failure and saves successful images.

        prompt: a full description of the picture - subject, setting, composition,
            light, style. Text that must appear in the image goes in quotes.
        project: lowercase project slug. profile: a preset from list_profiles.
        provider: openai, gemini, grok or flux; omit to route by model or server default.
        aspect_ratio and resolution: provider-native options; inspect list_providers.
        The following size/quality/format details apply to OpenAI only; other providers reject unsupported fields.
        model: gpt-image-2.6-sunburst (the OpenAI default when configured),
            gpt-image-2.6-flare, gpt-image-2.5-sunburst or
            gpt-image-2.5-flare.
        size: "auto" (the model picks) or WIDTHxHEIGHT. Both sides divisible by 16,
            longest side at most 3840, aspect ratio between 1:3 and 3:1, total
            pixels between 655,360 and 8,294,400; above 2560x1440 is experimental.
            Common: 1024x1024 square, 1536x1024 landscape 3:2, 1024x1536 portrait,
            1088x1360 portrait 4:5, 1920x1088 wide, 3840x2160 4K.
        quality: low, medium, high, xhigh, max or auto. Higher costs more.
        complexity: low, medium or high (2.6 models; API default high). Lower is
            faster for simple pictures.
        background: transparent (png or webp only), opaque or auto.
        output_format: png (default), jpeg, webp; 2.6 models may support gif (animated) or svg (vector,
            one image per call; account-dependent).
        output_compression: 0-100, jpeg and webp only.
        moderation: auto (default) or low.
        n: how many images, 1-10. Each one counts against the monthly limit.
        frame_count: gif only, 2-16 frames (API default 9).
        frame_duration_ms: gif only, 20-2000 ms per frame (API default 200).

        Show each attached preview and the link to each full-resolution original.
        Markdown previews are available only in explicitly enabled public-link mode.
        """

        return await direct(locals())

    @mcp.tool(annotations=effects.PAID)
    async def edit_image(
        prompt: StrictStr,
        images: list[StrictStr],
        mask: Optional[StrictStr] = None,
        markup: Optional[StrictStr] = None,
        model: Optional[StrictStr] = None,
        provider: Optional[StrictStr] = None,
        aspect_ratio: Optional[StrictStr] = None,
        resolution: Optional[StrictStr] = None,
        size: Optional[StrictStr] = None,
        quality: Optional[Quality] = None,
        complexity: Optional[Complexity] = None,
        background: Optional[Background] = None,
        output_format: Optional[OutputFormat] = None,
        output_compression: Optional[StrictInt] = None,
        moderation: Optional[Moderation] = None,
        n: StrictInt = 1,
        frame_count: Optional[StrictInt] = None,
        frame_duration_ms: Optional[StrictInt] = None,
        project: StrictStr = "default",
        profile: Optional[StrictStr] = None,
    ) -> Content:
        """Edit or combine images. Save new originals without replacing the input files.

        This paid call sends the prompt and selected images (including any mask or markup)
        to one provider. It reserves attempts before dispatch and records project history
        even on provider failure. Returns links and available raster previews.

        prompt: what to change or make, e.g. "put the lamp from image 2 on the
            table in image 1".
        images: original links or filenames for still PNG, JPEG or WebP files uploaded
            or generated in this project. The first is the target, the rest are references.
        mask: optional link to an image of this server with an alpha channel, the
            same size and format as the first image; its transparent areas mark
            what to change. Generate one with background="transparent".
        markup: link to a transparent PNG overlay matching the first image, instead of mask.
        The other options work as in generate_image; 2.6 SVG edits use raster input only.

        Show each attached preview and the link to each full-resolution original.
        Markdown previews are available only in explicitly enabled public-link mode.
        """

        return await direct(locals())

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        # X-Image-MCP-Version is the legacy health header schema revision, not the package version.
        return PlainTextResponse("ok", headers={"X-Image-MCP-Version": "3"})

    @mcp.custom_route("/i/{name}", methods=["GET"])
    async def image(request: Request) -> Response:
        name = request.path_params["name"]
        path = config.image_dir / name
        if not FILE_NAME.fullmatch(name) or not path.is_file():
            return PlainTextResponse("Not Found", status_code=404)
        project = budget.file_project(name)
        if project is None:
            return PlainTextResponse("Not Found", status_code=404)
        if not config.public_links:
            scheme, _, secret = request.headers.get("authorization", "").partition(" ")
            token = await provider.load_access_token(secret) if scheme.lower() == "bearer" else None
            if token is None or token.subject not in ("owner", "project:" + project):
                return PlainTextResponse("Not Found", status_code=404)
        extension = name.rsplit(".", 1)[1]
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        if extension == "svg":
            headers.update(SVG_HEADERS)
        return FileResponse(path, media_type=MEDIA_TYPES[extension], headers=headers)

    @mcp.custom_route("/login", methods=["GET"])
    async def login_page(request: Request) -> Response:
        return await provider.login_page(request)

    @mcp.custom_route("/login", methods=["POST"])
    async def login_submit(request: Request) -> Response:
        return await provider.login_submit(request)

    return mcp


def build_app(config: Config, generator: Generator = core.generate) -> Starlette:
    mcp = build_mcp(config, generator)
    # Authenticate tokens and validate the configured public Host / trusted browser Origins.
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=transport_settings(config),
    )
    from .limits import BodyLimit
    app.add_middleware(BodyLimit, limit=config.max_body_bytes)
    return app


def main() -> None:
    import uvicorn

    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        config = Config.from_env()
    except ConfigError as error:
        raise SystemExit(f"configuration error: {error}") from error
    uvicorn.run(
        build_app(config),
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        access_log=False,
        limit_concurrency=24,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
