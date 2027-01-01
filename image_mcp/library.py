"""Authenticated library operations for a single project."""
import asyncio
import base64
import io
import json
import re
from shutil import disk_usage

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ImageContent
from PIL import Image, ImageOps, UnidentifiedImageError

from . import core
from . import effects
from .admission import Admission

MAX_PREVIEW_BYTES = 2 * 1024**2


def access(project):
    token = get_access_token()
    if not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project):
        raise ValueError("use a lowercase project slug")
    if not token or token.subject not in ("owner", "project:" + project):
        raise ValueError("project access denied")
    return token.subject == "owner"


def admin(confirm):
    if not confirm or not access("default"):
        raise ValueError("owner confirmation required")


def uploaded(data):
    if len(data) > 16 * 1024**2:
        raise ValueError("upload exceeds 12 MiB")
    raw = base64.b64decode(data, validate=True)
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as source:
            if source.width * source.height > 16_000_000 or getattr(source, "is_animated", False):
                raise ValueError("provide a still image up to 16 megapixels")
            fmt = source.format
            image = ImageOps.exif_transpose(source)
            alpha = "A" in image.getbands() or "transparency" in image.info
            image = image.convert("RGBA" if alpha else "RGB")
            image.info.clear()
            buf = io.BytesIO()
            image.save(buf, format=fmt, quality=98, lossless=True)
            if buf.tell() > 12 * 1024**2:
                raise ValueError("normalized image exceeds 12 MiB")
            return core.GeneratedImage(buf.getvalue(), fmt.lower(), *image.size)
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError("provide a readable still PNG, JPEG or WebP") from error


def library_tools(mcp, cfg, ledger, provider, save, pattern, storage_lock, cleanup, committed):
    def lookup(project, image, *, deleting=False):
        access(project)
        name = image.removeprefix(cfg.public_base_url + "/i/")
        if not pattern.fullmatch(name):
            raise ValueError("invalid name")
        info = ledger.info(project, name)
        path = cfg.image_dir / name
        if not info or (not deleting and not path.is_file()):
            raise ValueError("unknown project image")
        return path, info

    def current_links(record):
        # Rebuild links only on authorized records, never on a caller's input.
        images = record["result"].get("images")
        if isinstance(images, list):
            for index, value in enumerate(images):
                if isinstance(value, str) and pattern.fullmatch(name := value.rsplit("/", 1)[-1]):
                    images[index] = cfg.public_base_url + "/i/" + name
        return record

    upload_admission = Admission(1, max_pending=4)

    def save_upload(image, project):
        event, _ = ledger.reserve(project, 0, dict(upload=True, width=image.width, height=image.height))
        stem = None
        with storage_lock:
            try:
                stem = save(cfg.image_dir, image, core.make_preview(image))
                name = stem + "." + image.extension
                url = cfg.public_base_url + "/i/" + name
                ledger.finish(event, {"images": [url]}, [name])
            except Exception:
                if stem is not None:
                    cleanup(stem, image.extension)
                ledger.finish(event, {}, status="failed")
                raise
            committed(stem)
        return url

    @mcp.tool(annotations=effects.UPLOAD)
    async def upload_image(data: str, project: str = "default") -> str:
        """Normalize and save a base64 PNG, JPEG or WebP, preview and project history.

        Uses local storage without contacting a provider. The link needs project access
        unless public links are enabled.
        """
        try:
            access(project)

            async def normalize(abandoned):
                if abandoned.is_set():
                    raise ValueError("upload cancelled")
                image = await asyncio.to_thread(uploaded, data)
                if abandoned.is_set():
                    raise ValueError("upload cancelled")
                token = get_access_token()
                if token is None or not await provider.load_access_token(token.token):
                    raise ValueError("access revoked")
                if abandoned.is_set():
                    raise ValueError("upload cancelled")
                return await asyncio.to_thread(save_upload, image, project)

            return await upload_admission.run(normalize)
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.READ)
    def get_image_info(image: str, project: str = "default") -> str:
        """Read the project record for an original, including prompts, settings, usage and links."""
        try:
            path, info = lookup(project, image)
            return json.dumps(dict(current_links(info), bytes=path.stat().st_size))
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.READ)
    def get_image_preview(image: str, project: str = "default") -> list[ImageContent]:
        """Return the bounded JPEG preview of a stored original as an MCP image attachment.

        Works for completed queued images, without the client fetching a private URL.
        Supply the original URL or filename. SVG and missing previews are not supported.
        """
        try:
            with storage_lock:
                original, _ = lookup(project, image)
                if original.suffix == ".svg":
                    raise ValueError("this image has no raster preview")
                path = original.with_suffix(".jpg")
                if not path.is_file():
                    raise ValueError("this image has no raster preview")
                try:
                    if path.stat().st_size > MAX_PREVIEW_BYTES:
                        raise ValueError("stored preview exceeds size limit")
                    with path.open("rb") as source:
                        data = source.read(MAX_PREVIEW_BYTES + 1)
                    if not data or len(data) > MAX_PREVIEW_BYTES:
                        raise ValueError("stored preview exceeds size limit or is empty")
                    with Image.open(io.BytesIO(data), formats=["JPEG"]) as preview:
                        if max(preview.size) > core.PREVIEW_LONGEST_SIDE or getattr(preview, "is_animated", False):
                            raise ValueError("stored preview dimensions exceed limits")
                        preview.load()
                except (OSError, Image.DecompressionBombError) as exc:
                    raise ValueError("stored preview is not a readable JPEG") from exc
            return [ImageContent(type="image", data=base64.b64encode(data).decode("ascii"), mime_type="image/jpeg")]
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.REMOVE)
    def delete_image(image: str, confirm: bool, project: str = "default") -> str:
        """Ask for confirmation before permanently deleting an original and its preview.

        Requires confirm=true. Accounting history remains and spent attempts are not refunded.
        """
        try:
            if not confirm:
                raise ValueError("confirmation required")
            with storage_lock:
                # Keep ownership until both unlinks succeed, including across a restart.
                path, _ = lookup(project, image, deleting=True)
                path.with_suffix(".jpg").unlink(missing_ok=True)
                path.unlink(missing_ok=True)
                ledger.forget(project, path.name)
            return "Removed. Accounting history retained."
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.READ)
    def get_storage(project: str = "default") -> str:
        """Count tracked project images and bytes including previews. Owners also see free disk space."""
        try:
            owner = access(project)
            paths = [cfg.image_dir / name for name in ledger.files(project)]
            total = sum(p.stat().st_size for path in paths for p in (path, path.with_suffix(".jpg")) if p.exists())
            return json.dumps(dict(originals=len(paths), bytes=total, free=disk_usage(cfg.data_dir).free if owner else None))
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.READ)
    def get_history(project: str = "default", limit: int = 10, offset: int = 0) -> str:
        """Most recent attempts and uploads, including prompts and result links. Up to 50 at once."""
        try:
            access(project)
            return json.dumps([current_links(row) for row in ledger.history(project, limit, offset)])
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.READ)
    def get_usage(project: str = "default") -> str:
        """UTC month usage. Standard USD estimate excludes unpriced calls and cache discounts."""
        try:
            access(project)
            return json.dumps(ledger.usage(project))
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.READ)
    def get_budget() -> str:
        """Global UTC month safety limit and remaining image attempts."""
        return json.dumps(ledger.budget())

    @mcp.tool(annotations=effects.SIGN_OUT)
    def revoke_sessions(confirm: bool) -> str:
        """Owner only. Confirm before ending all OAuth sessions and pending logins, including
        your own OAuth access. Static owner and project credentials remain valid.
        """
        try:
            admin(confirm)
            provider.sign_out()
            return "OAuth sessions revoked"
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=effects.REMOVE)
    def revoke_project_keys(project: str, confirm: bool) -> str:
        """Owner only. Confirm before disabling the project's bearer key for all its clients until rotated."""
        try:
            admin(confirm)
            provider.disable_project(project)
            return "Project key disabled"
        except (ValueError, core.ImageError) as error:
            raise ToolError(str(error)) from error
