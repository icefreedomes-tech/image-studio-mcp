# Image Studio MCP

[![Image Studio MCP server](https://mcprush.com/badge/icefreedomes-tech-image-studio-mcp/card.svg)](https://mcprush.com/to/icefreedomes-tech-image-studio-mcp?ref=badge)

**One image library across your MCP clients.**

Upload a product photograph in one client, generate a background, then combine the two in another. Return to the same project to compare previews, recover the original and inspect the prompt and settings behind each result.

Image Studio MCP is a self-hosted Streamable HTTP server. A single Python process routes each request to OpenAI, Google Gemini, xAI Grok or Black Forest Labs FLUX. SQLite keeps project history and accounting alongside a persistent image directory. The [architecture](#how-it-works) supports multiple authorized clients without copying provider credentials between them.

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-Streamable_HTTP-20232A?style=flat-square)
![SQLite](https://img.shields.io/badge/SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?style=flat-square&logo=docker&logoColor=white)
![Railway](https://img.shields.io/badge/Railway-131C27?style=flat-square&logo=railway&logoColor=white)

[Why Image Studio MCP](#why-image-studio-mcp) · [Providers](#providers) · [Quick start](#quick-start) · [Connect](#connect) · [Examples](#examples) · [Tools](#tools) · [Run locally](#run-locally) · [Configuration](#configuration) · [Railway](#railway) · [Troubleshooting](#troubleshooting)

## Why Image Studio MCP?

Use one project for a catalog shoot and another for social artwork. Keep source images, drafts and finished assets with the prompts that produced them.

| Capability | Practical benefit |
| --- | --- |
| **Shared project library** | Continue a design in another compatible MCP client without losing the source images, original outputs, prompts or settings. |
| **Project-scoped access** | Give an agent a key for a specific project instead of distributing provider API keys. The owner retains cross-project access. |
| **Generate and edit** | Start with text or bring your own reference images. Apply masks or transparent markups with supported OpenAI models, or use reference images with any configured provider. |
| **Repeatable presets** | Use OpenAI draft, premium, product photography, lifestyle, advertising, social media and infographic profiles; other providers use their native options. |
| **Batch workflows** | Queue variations, check progress and retrieve finished results. Cancel unsent work rather than manually issuing every request. |
| **Originals and previews** | Keep the full-resolution image for publication or production and use compact JPEG previews for review. |
| **Usage visibility** | Set a shared monthly image-attempt allowance and examine usage, estimated cost and history by project. Failed attempts remain counted. |
| **Self-hosting** | Run your own service and keep the provider key, configuration and saved artifacts under your control. |

Use a compatible client such as Claude Code or Codex CLI. Check support for HTTP authentication and image attachments. One owner controls the deployment and can delegate individual projects.

Image Studio MCP is an independent integration. It is not an official OpenAI product.

## Providers

Select `provider` (`openai`, `gemini`, `grok`, `flux`) or an exact `model` ID. Each request goes to exactly one configured provider. No fallback, cross-provider retry or automatic sharing of a reference with multiple providers. A mixed queue can explicitly name a different provider for each item.

| Provider | Model IDs | Native options supported by this adapter |
| --- | --- | --- |
| [OpenAI](https://developers.openai.com/api/docs/guides/image-generation) | `gpt-image-2.6-sunburst`, `gpt-image-2.6-flare`, `gpt-image-2.5-sunburst`, `gpt-image-2.5-flare` | Exact documented size, quality, selected complexity, masks/markup, still images and account-dependent 2.6 SVG/GIF modes; 1-10 images, up to 16 references. |
| [Gemini](https://ai.google.dev/gemini-api/docs/image-generation) | `gemini-nano-banana-3`, `gemini-nano-banana-2.1` | 1K/2K native aspect ratios and documented sizes within local limits, complexity, transparency on Nano Banana 3, 1 image, up to 14 still references/14 MB inline. |
| [Grok Imagine](https://docs.x.ai/developers/model-capabilities/images/generation) | `grok-imagine-image-2.0` | `size=auto`, native `aspect_ratio`, `resolution` of `1k`, `1.5k` or `2k`, `quality=low/medium/auto`, 1-10 images, up to 5 still references. |
| [FLUX.2](https://docs.bfl.ai/flux_2/flux2_overview) | `flux-2-pro`, `flux-2-klein-9b` | `size=auto` or width×height in multiples of 16, up to 4,194,304 pixels and 3840 px longest edge; 1 image, up to 8 or 4 references respectively. |

Only configure the providers you intend to use. `list_models` lists configured providers' model IDs; `list_providers` describes all supported adapters, configuration status and per-model capabilities. A specified provider and model must agree. If neither is specified, `IMAGE_MODEL` or the first configured provider (OpenAI, Gemini, Grok, FLUX in that order) selects the default. No provider key is sent to the MCP client. Unsupported parameters are rejected before reserving attempts. OpenAI presets and progress previews remain OpenAI-only; Gemini, Grok and FLUX return final still PNG/JPEG/WebP (local format conversion when required). No resizing or silent aspect-ratio coercion is performed.

Use `edit_image` for direct reference edits. The paid tools reject unknown fields before dispatch. In a queue item, omit `images` for generation or supply a nonempty array for editing. Omit unused options instead of sending blank links, a null image array or a null count. One invalid item prevents the entire batch from starting. Grok's [REST reference](https://docs.grok.com/developers/rest-api-reference/inference/images.md) lists `1.5k`, but its generation guide only lists `1k` and `2k`. Verify account support before relying on `1.5k`.

The table describes adapter capabilities. Check the selected model and provider account before relying on an option. Use `get_history` to see which provider and model handled each request.

## Quick start

Use a computer with Docker for Linux containers, Git and an MCP client that supports Streamable HTTP. Set up one provider account with image access. The server software is free. The provider can charge for generation and editing.

### Install the reviewed revision

Start in a new parent directory. Copy the full **40-character commit SHA** from the approved release record or the successful **Verify source provenance** run for the version you chose. A branch name can move. If no approved record exists, wait for one before installing a public release. For a downloaded archive, [verify the archive](#verifying-a-distribution) before extracting it and skip the Git checkout below.

In Windows PowerShell, check out the exact revision without running code from the default branch.

```powershell
$expected = (Read-Host 'Approved full commit SHA').Trim()
if ($expected -notmatch '^[0-9a-f]{40}$') { throw 'Expected a full commit SHA' }
git clone --no-checkout https://github.com/icefreedomes-tech/image-studio-mcp.git image-studio-mcp
if ($LASTEXITCODE) { throw 'Clone failed' }
Set-Location -LiteralPath "image-studio-mcp"
git switch --detach $expected
if ($LASTEXITCODE -or (git rev-parse HEAD) -ne $expected) { throw 'Wrong revision' }
```

On Linux or macOS, use a fresh terminal. Stop if the checkout fails.

```bash
read -r -p "Approved full commit SHA: " expected
[[ "$expected" =~ ^[0-9a-fA-F]{40}$ ]] &&
  git clone --no-checkout https://github.com/icefreedomes-tech/image-studio-mcp.git image-studio-mcp &&
  cd image-studio-mcp && git switch --detach "$expected" &&
  test "$(git rev-parse HEAD)" = "$expected" && echo "Revision confirmed"
```

Only continue in the verified source root. An approved release record identifies a specific commit even after the temporary Actions artifact expires.

1. Copy [.env.example](.env.example) to a **new** private `.env`. Set a unique random `IMAGE_MCP_TOKEN` of at least 32 characters and at least one [provider credential](#configuration). For project-only clients, [configure PROJECT_KEY_HASHES](#project-access) before startup. Keep credentials out of prompts and Git.
2. Follow [Docker](#docker) or [Run locally](#run-locally). Check `http://127.0.0.1:8000/health` for `ok`.
3. [Connect](#connect) a client on this machine. Try `list_providers`, `list_models`, `list_profiles` and `get_budget` without submitting a paid request.
4. When ready to spend on an image, try the [examples](#examples). For clients outside your machine use an HTTPS endpoint you control.

Provider setup guides include [OpenAI](https://developers.openai.com/api/docs/quickstart), [Google Gemini](https://ai.google.dev/gemini-api/docs/api-key), [Grok](https://docs.grok.com/developers/quickstart) and [Black Forest Labs](https://docs.us.bfl.ai/quick_start/get_started). Model access depends on the provider account.

## Connect

Start your instance, then add a **Streamable HTTP** server to your MCP client.

| Field | Value |
| --- | --- |
| Name | `Image Studio MCP` |
| Local URL | `http://127.0.0.1:8000/mcp` |
| Remote URL | `https://your-image-mcp.example/mcp` |
| Owner sign-in | Choose OAuth and enter the connector password on the server's login page. |
| Project client | Set `Authorization: Bearer <project-secret>` in the client's private header settings. |

Only approve a trusted owner client. It can act across all projects for up to 90 days, including reading private files and prompts, submitting paid jobs, deleting images and revoking access. Choose **Decline** to return without granting this access. Use a project credential for agents that need only one library.

Keep provider API keys on the server. Never paste credentials into prompts or URLs. A self-hosted instance uses its own public origin followed by `/mcp`. Image originals and previews are private by default. Fetch them with the same authorized Bearer credential or using a compatible authenticated client. The MCP response includes a raster preview. If a chat client cannot display an authenticated URL, use the returned preview content rather than exposing the library.

**Check the connection without spending credits.** Ask the client to call `list_models`, `list_providers`, `list_profiles` and `get_budget`. The first three show what this server supports. Provider account permissions still apply. The last reports the shared allowance, including remaining attempts.

### Client setup examples

The CLI examples use a local server. To connect remotely, replace `http://127.0.0.1:8000/mcp` with the HTTPS endpoint you control. The Cursor example uses a placeholder remote endpoint.

**Claude Code** ([official MCP guide](https://code.claude.com/docs/en/mcp))

```powershell
claude mcp add --transport http --scope user image-studio-mcp http://127.0.0.1:8000/mcp
```

Open `/mcp` and authenticate. With CLI versions supporting a manual browser flow, run the following command and follow the login instructions.

```powershell
claude mcp login --no-browser image-studio-mcp
```

**Codex CLI** ([official MCP guide](https://developers.openai.com/codex/mcp))

```powershell
codex mcp add image-studio-mcp --url http://127.0.0.1:8000/mcp
```

Follow the authorization prompt. If the client did not start login automatically, use the next command. Reload the session if required and check tool discovery. For project access, use the client's bearer-token environment variable option in place of OAuth.

```powershell
codex mcp login image-studio-mcp
```

**Cursor** ([official MCP guide](https://cursor.com/guides/coding-agent-mcp)): add a remote HTTP MCP entry to your user MCP configuration, for example:

```json
{
  "mcpServers": {
    "image-studio-mcp": {
      "url": "https://your-image-mcp.example/mcp"
    }
  }
}
```

Follow the client's authorization prompt. Merge the entry into your existing configuration; do not overwrite unrelated servers.

Other MCP clients can connect if they support Streamable HTTP, the authentication method and the tool responses used here. These are configuration examples based on the client documentation, not a claim that every client or account tier has been tested. Client permissions and preview/download support vary; native image generation may be a simpler option for one-off requests.

## Examples

The JSON blocks contain tool arguments. Use the same `project` throughout a workflow. Replace placeholders with values from the preceding tool.

### Create a draft (OpenAI profile)

Call `generate_image` once. The result includes a full-size link and a JPEG preview for raster formats. SVG has an original link only. The client must have access to retrieve the original.

```json
{
  "project": "catalog",
  "provider": "openai",
  "profile": "draft",
  "prompt": "A woven armchair in a sunlit reading corner, warm plaster walls, full chair visible."
}
```

### Edit a product photograph (OpenAI markup)

1. Call `upload_image` with `project` set to `catalog` and `data` set to the raw base64 of the photograph. Omit the data URL prefix.
2. Upload a transparent PNG overlay of the same dimensions to the same project. Draw on it to indicate the area to change.
3. Call `edit_image` with both returned links.

```json
{
  "project": "catalog",
  "images": ["<original-photo-url>"],
  "markup": "<overlay-url>",
  "provider": "openai",
  "profile": "product_interior",
  "prompt": "Replace the marked wall with warm ivory plaster. Preserve the chair, weave and floor contact."
}
```

Compare the result with the original before publishing. A profile controls rendering settings. It cannot guarantee exact product geometry.

### Queue two variations (OpenAI partial previews)

Call `queue_images`. This example requests two paid images. The project belongs on the batch, outside `items`.

```json
{
  "project": "catalog",
  "progress": true,
  "items": [
    {"provider":"openai", "profile": "draft", "prompt": "A shaded terrace at sunrise."},
    {"provider":"openai", "profile": "draft", "prompt": "The same type of terrace in soft evening light."}
  ]
}
```

Pass the returned ID as `job` to `get_job` or `cancel_job`. With progress enabled, poll for `partial_jpeg`, a base64 preview. The provider may send up to three previews for a single new PNG, JPEG or WebP. Edits and multi-image items require progress off. For each completed raster original, call `get_image_preview` with its original link and the same project to show the image directly in MCP; no anonymous links required.

### Choose another provider

The same `generate_image` / `edit_image` tools work with different configured providers. For cross-provider editing, reference an existing image from the same authorized project; explicitly choose the new provider. For example, call `generate_image` with:

```json
{"project":"catalog","provider":"gemini","model":"gemini-nano-banana-3","prompt":"A cream rattan chair in a sunlit studio","aspect_ratio":"1:1","resolution":"1K"}
```

Then use `edit_image` with the returned original link (replace the placeholder):

```json
{"project":"catalog","provider":"grok","model":"grok-imagine-image-2.0","prompt":"Change the background to a neutral terrace, keep the chair shape","images":["<original link>"],"aspect_ratio":"1:1","resolution":"1k"}
```

A FLUX example: `{"provider":"flux","model":"flux-2-pro","prompt":"An editorial product image","size":"1024x1024"}`. The provider selection is explicit; creating an image in a different provider incurs a separate charge. Do not send customer assets to another provider without authorization.

### Continue in another client

Connect a second authorized client to the same endpoint. Call `get_history` with `{"project":"catalog","limit":5}`. Pass a returned original link as `image` to `get_image_preview` in the same project. For a full-resolution download, use an authenticated request to that original link. This reuses the saved image without another generation.

## Tools

Discovery exposes 18 tools. The ten `list_*` and `get_*` calls read local state. Upload adds files and a history entry. Generate, edit and queue can spend the shared allowance and send data to a provider. Their destructive hints flag irreversible spending even though inputs remain unchanged. Cancellation, deletion and revocation also change state. MCP hints help clients explain actions. They do not enforce permissions.

| Tool | Inputs and result |
| --- | --- |
| `list_models` | List the supported model IDs for configured providers. |
| `list_providers` | Discover all adapter capabilities and configured status without exposing secrets. |
| `list_profiles` | Inspect the seven presets when OpenAI is configured. Otherwise the result is empty. |
| `generate_image` | Supply a required `prompt` of up to 32,000 characters and optional rendering settings. |
| `upload_image` | Import a still PNG, JPEG or WebP as `data`. Returns an original link. |
| `edit_image` | Supply `prompt`, `images` and optionally `mask` or `markup`. |
| `queue_images` | Submit 1-20 generation or edit items. Returns a job ID. |
| `get_job` | Read status, available partial preview and finished result links by `job`. |
| `get_image_preview` | Return the authorized saved JPEG preview as MCP image content; works for direct and queued originals. |
| `cancel_job` | Skip unsent work for a `job`. In-flight requests can still complete. |
| `get_history` | Read recent prompts, settings, outcomes and links. Default `limit` is 10, maximum 50. Use `offset` for more. |
| `get_image_info` | Look up an original by `image` URL or filename. Returns settings, usage when available and file size. |
| `get_storage` | Count originals and bytes including previews. The owner also sees free disk space. |
| `delete_image` | Remove one original and preview using `image` and `confirm=true`. History remains. |
| `get_usage` | Read project calls, attempted images, estimated USD and unpriced calls this UTC month. |
| `get_budget` | Read the shared monthly limit, used units and remaining units. |
| `revoke_sessions` | Owner only. Sign out all OAuth clients with `confirm=true`. |
| `revoke_project_keys` | Owner only. Disable the specified project's bearer key with `confirm=true`. |

Ask the user before deleting files or revoking access. The client supplies the confirmation flag itself. Deletion retains accounting history. Revoking OAuth ends active sessions and pending logins, while static credentials remain valid. Clients may retain downloaded copies.

### OpenAI profiles

Explicit arguments override profile settings. Other fields use server or provider defaults.

| Profile | Model or size | Quality | Other settings |
| --- | --- | --- | --- |
| `draft` | 2.6 Flare | low | |
| `premium` | 2.6 Sunburst | max | |
| `product_studio` | 1024x1024 | high | Low complexity |
| `product_interior` | 1536x1024 | high | Medium complexity |
| `social_media` | 1088x1360 | medium | JPEG |
| `advertising` | 1920x1088 | high | |
| `infographic` | 1024x1536 | high | High complexity |

### OpenAI rendering options

| Option | Values |
| --- | --- |
| `model` | `gpt-image-2.6-sunburst` (default), `gpt-image-2.6-flare`, `gpt-image-2.5-sunburst`, `gpt-image-2.5-flare` |
| `size` | `auto` (default) or `WIDTHxHEIGHT`: sides divisible by 16, longest side ≤ 3840, aspect 1:3-3:1, 655,360-8,294,400 pixels (above 2560x1440 is experimental) |
| `quality` | `low`, `medium`, `high`, `xhigh`, `max`, `auto` |
| `complexity` | `low`, `medium`, `high` (2.6 models) |
| `background` | `transparent` (png/webp only), `opaque`, `auto` |
| `output_format` | `png` (default), `jpeg`, `webp`, `gif` (animated), `svg` (vector, n=1) |
| `output_compression` | 0-100, jpeg/webp only |
| `moderation` | `auto`, `low` |
| `n` | 1-10 images per call |
| `frame_count`, `frame_duration_ms` | gif only: 2-16 frames (default 9), 20-2000 ms per frame |

Uploads are limited to 12 MiB before and after normalization and 16 megapixels. The server re-encodes each upload, corrects orientation and strips metadata. Retain the source separately.

For edits, supply 1-16 still PNG, JPEG or WebP links or filenames from the same project (12 MiB per reference, 48 MiB total). The first is the target and the rest are references. External URLs are never fetched. An alpha mask must match the first image's size and format. Transparent areas mark what to change. A markup overlay must be a matching PNG with transparency. Choose one method. GIF output excludes masks and 2.6 SVG output supports generation and raster-input edits (one image, account/model dependent). The local GIF cumulative pixel limit is 64 million pixels across frames and results; 2.5 SVG/GIF are intentionally not offered pending verified model support.

## How it works

```mermaid
flowchart LR
    Client[MCP client] -->|OAuth or Bearer| Server[Image Studio MCP]
    Server -->|Reserve attempts| Ledger[(SQLite)]
    Server -->|Explicit provider routing| API[OpenAI / Gemini / Grok / FLUX]
    API -->|Image data and usage| Server
    Server -->|Originals and previews| Volume[Persistent volume]
    Server -->|Links and previews| Client
```

| Component | Responsibility |
| --- | --- |
| [app.py](image_mcp/app.py) | Python MCP SDK, Starlette routes and Uvicorn. Authenticates calls, checks project access and coordinates work. |
| [router.py](image_mcp/router.py) | Resolves explicit provider/model choices and routes each request to exactly one configured adapter. |
| [core.py](image_mcp/core.py) | Validates OpenAI requests, calls the Images API, checks SVG/GIF/raster outputs and builds previews. |
| [provider_common.py](image_mcp/provider_common.py) | Shared HTTPS/no-redirect transport, bounded reads, safe usage filtering and raster normalization for provider adapters. |
| [provider_gemini.py](image_mcp/provider_gemini.py) | Google Gemini Nano Banana adapter using stateless Interactions API requests with `store=false`. |
| [provider_grok.py](image_mcp/provider_grok.py) | xAI Grok Imagine 2.0 adapter with inline references, moderation checks and ratio-drift warnings. |
| [provider_flux.py](image_mcp/provider_flux.py) | Black Forest Labs FLUX.2 adapter with async polling, strict host validation and credential-free delivery downloads. |
| [oauth.py](image_mcp/oauth.py) | Registers clients, parses `PROJECT_KEY_HASHES`, enforces atomic login lockout, issues/rotates tokens and revokes access. |
| [library.py](image_mcp/library.py) | Imports uploads and exposes project history, previews, storage and access-controlled deletion/revocation tools. |
| [ledger.py](image_mcp/ledger.py) | Records attempts, file ownership, settings and USD estimates in SQLite. |
| [jobs.py](image_mcp/jobs.py) | Resolves OpenAI profiles and runs bounded in-memory batch jobs using asyncio. |
| [admission.py](image_mcp/admission.py) | Bounds concurrent and pending execution while preserving leases for disconnected in-flight requests. |
| [limits.py](image_mcp/limits.py) | Enforces request body caps on `/mcp` and separate 64 KiB caps on non-MCP endpoints, including chunked streams. |
| [effects.py](image_mcp/effects.py) | Declares MCP `ToolAnnotations` hints for read, upload, paid, removal and sign-out tools. |
| [tests](tests) | pytest and HTTP test clients exercise the service with synthetic images and fake providers. |

[requirements.txt](requirements.txt) and [constraints.txt](constraints.txt) pin the Linux runtime packages. Windows also installs colorama and the MCP SDK's pywin32 dependency. Its exact version can vary. Test dependencies live in [requirements-dev.txt](requirements-dev.txt). The Docker base image is pinned to a digest.

## Run locally

Use Python 3.12 and Windows PowerShell. Start in the source root. The full test suite requires the `git` CLI on `PATH`, including when run from a source archive. It needs no credentials or paid API calls.

If you downloaded a source archive, [verify it first](#verifying-a-distribution). Extract it outside any Git working tree and open the extracted `image-studio-mcp` directory. The test suite runs without initializing a repo there; initialize a local repository only so the private-file `.env` check below can use the bundled `.gitignore`. This creates no remote.

```powershell
git init --quiet
```

```powershell
py -3.12 -m venv .venv
```

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

For a live local server, check that Git ignores `.env` and create it only if absent.

```powershell
git check-ignore -v .env
if ($LASTEXITCODE -eq 0 -and -not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

Fill in the owner credential and at least one provider key in your private editor. Use one unquoted `NAME=value` per line. The application reads process variables. This PowerShell block loads the template's simple format into the current session and binds the server to loopback.

```powershell
foreach ($line in Get-Content -LiteralPath .env -Encoding UTF8) {
    if ($line -match '^([A-Z][A-Z0-9_]*)=(.*)$') {
        [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
    }
}
$env:HOST = '127.0.0.1'
$env:PORT = '8000'
$env:PUBLIC_BASE_URL = 'http://127.0.0.1:8000'
.\.venv\Scripts\python.exe -m image_mcp.app
```

From another PowerShell window, check for `ok`.

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/health'
```

Connect a local MCP client to `http://127.0.0.1:8000/mcp`. Close the server shell when finished to clear its process variables.

### Linux and macOS

Use Python 3.12 and Git from the source root.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Copy `.env.example` to `.env` if it does not exist, fill in the owner credential and at least one provider key in a private editor, and use the same simple `NAME=value` format as above. Load only assignment lines as literal values (no shell evaluation):

```bash
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    [A-Z]*=*) export "$line" ;;
  esac
done < .env
HOST=127.0.0.1 PORT=8000 PUBLIC_BASE_URL=http://127.0.0.1:8000 .venv/bin/python -m image_mcp.app
```

In another terminal, run `curl -fsS http://127.0.0.1:8000/health`. Connect to `http://127.0.0.1:8000/mcp` from a local client. Close the server shell when finished.

### Published Docker image (v1.1.0; v1.1.1 pending publication)

The current published signed `linux/amd64` image in [GitHub Container Registry](https://github.com/icefreedomes-tech/image-studio-mcp/pkgs/container/image-studio-mcp) is **v1.1.0** (commit `28ed8d2737506090c5072caf69da92afc79719c2`), also listed in the [official MCP Registry](https://registry.modelcontextprotocol.io/?q=io.github.icefreedomes-tech%2Fimage-studio-mcp). Version `1.1.1` builds from source below until its separate OCI publication and attestation are approved.

Use the exact published digest below. With GitHub CLI installed, verify the signature before pulling or running the v1.1.0 image (works in Windows PowerShell 5.1 and POSIX shells):

```powershell
gh attestation verify oci://ghcr.io/icefreedomes-tech/image-studio-mcp@sha256:9c605fb5b83922c3c188b9ae4ce6477207a854ed0d27aa3c0baf9a10416d41ca -R icefreedomes-tech/image-studio-mcp --signer-workflow icefreedomes-tech/image-studio-mcp/.github/workflows/publish-oci-1.1.0.yml --source-ref refs/heads/release-ready --source-digest 75b383f3c389e5750d04be916ee4222ba56b1523 --deny-self-hosted-runners
docker pull ghcr.io/icefreedomes-tech/image-studio-mcp@sha256:9c605fb5b83922c3c188b9ae4ce6477207a854ed0d27aa3c0baf9a10416d41ca
```

The [signed build record](https://github.com/icefreedomes-tech/image-studio-mcp/releases/download/v1.1.0/image-build-record.json) links the exact source archive, builder and image digest. Verify it independently using:

```powershell
gh attestation verify image-build-record.json -R icefreedomes-tech/image-studio-mcp --signer-workflow icefreedomes-tech/image-studio-mcp/.github/workflows/publish-oci-1.1.0.yml --source-ref refs/heads/release-ready --source-digest 75b383f3c389e5750d04be916ee4222ba56b1523 --deny-self-hosted-runners
```

After configuring your private `.env` from the reviewed source, skip the local build and use the Docker launch command in the next section, replacing only the final `image-studio-mcp:local` image reference with `ghcr.io/icefreedomes-tech/image-studio-mcp@sha256:9c605fb5b83922c3c188b9ae4ce6477207a854ed0d27aa3c0baf9a10416d41ca`.

Stop if verification fails. Follow the same loopback, credential and volume guidance as for a source build below. The published image was independently pulled anonymously, checked against the source digest and tested with the MCP SDK offline; the signature proves origin and integrity, not live provider account access.

### Docker

Use the verified source root and a new private `.env` based on the template. The following commands work in PowerShell and Bash. Stop if the build fails. For a new installation, use a fresh volume. Docker creates the named volume on first run. Reuse it for the same installation only.

```powershell
docker build -t image-studio-mcp:local .
```

```powershell
docker run --rm --env-file .env -e DATA_DIR=/data --publish 127.0.0.1:8000:8000 --volume image-studio-mcp-data:/data image-studio-mcp:local
```

Keep the template's default host, port and origin for this example. The port is published on loopback. Run one process per volume. Check `http://127.0.0.1:8000/health` from another terminal, then use `http://127.0.0.1:8000/mcp` in your local client.

For remote clients, use an HTTPS origin you control. Do not expose the container directly on an untrusted network. Never share your owner password, project secrets or provider API keys in chat or source control. The container runs as non-root UID/GID 10001. A pre-existing volume must be writable by that user. Back up your private data and verify the volume permissions before migrating an existing deployment. Never change permissions on unrelated host directories.

## Configuration

Use [.env.example](.env.example) locally or the service's **Variables** tab on Railway. Never commit or upload the local file.

| Variable | Required or default | Purpose |
| --- | --- | --- |
| `IMAGE_MCP_TOKEN` | Required | Random owner password of at least 32 characters. Also accepted as the owner bearer credential. |
| `OPENAI_API_KEY` | Optional (at least one provider key required) | OpenAI image requests. |
| `GEMINI_API_KEY` | Optional | Google Gemini image requests. |
| `XAI_API_KEY` | Optional | Grok Imagine image requests. |
| `BFL_API_KEY` | Optional | Black Forest Labs FLUX image requests. |
| `IMAGE_MODEL` | First configured provider model | Optional exact model ID to override the default; its provider must have a key. OpenAI default remains `gpt-image-2.6-sunburst` when configured. |
| `MONTHLY_LIMIT` | `900` | Positive integer shared across projects. The retired `DAILY_LIMIT` is ignored. |
| `DATA_DIR` | `data` | Root for persistent state. Set to `/data` on Railway. |
| `PROJECT_KEY_HASHES` | `{}` | JSON mapping of project names to unique SHA-256 hex digests. |
| `PUBLIC_BASE_URL` | Automatic | Exact HTTPS external origin without `/mcp` (HTTP loopback allowed). Falls back to HTTPS on `RAILWAY_PUBLIC_DOMAIN`, then localhost HTTP on `PORT`. |
| `IMAGE_MCP_ALLOWED_ORIGINS` | Empty | Comma-separated exact trusted client browser origins, only when needed; no wildcards. Same-origin requests and clients that send no Origin are accepted. |
| `HOST` | `0.0.0.0` | Listening interface. Use loopback for local development. |
| `IMAGE_MCP_PUBLIC_LINKS` | `false` | Explicitly opt into unlisted image URLs accessible to anyone with the link. |
| `IMAGE_MCP_STORAGE_LIMIT_BYTES` | `1073741824` | Shared image storage budget, including original and preview files. |
| `IMAGE_MCP_MAX_BODY_BYTES` | `20971520` | Maximum MCP HTTP request body in bytes. OAuth endpoints have a separate 64 KiB limit. |
| `PORT` | `8000` | Listening port. Railway supplies its own value. |

### Project access

Owner sessions can select any project. The default name is `default`. Use 1-63 lowercase letters, digits, underscores or hyphens, starting with a letter or digit.

For a separate project, generate an independent 32-byte random bearer secret in a secret manager. Store only its SHA-256 hex digest in `PROJECT_KEY_HASHES`, for example `{"catalog":"<64 lowercase hex characters>"}`. Give the client the original secret privately. Include `"project":"catalog"` on calls that accept a project. A project key can manage that library and spend the shared allowance.

OAuth access tokens last up to 24 hours. An OAuth token family has a maximum lifetime of 90 days from sign-in, even when refreshed. Refresh tokens rotate on use; replay invalidates the affected token family. Upgrading from a version that did not track token families requires a one-time OAuth sign-in. Static owner and project credentials are retained. After revoking OAuth sessions, rotate `IMAGE_MCP_TOKEN` separately if the password was exposed. To replace a disabled project key, issue a new secret and deploy its new digest.

### Image access and privacy

By default, the image route requires authorization for the owning project or the owner account. Clients need authorized access to retrieve originals or previews. Image responses request no caching; previously downloaded copies may still exist. Set `IMAGE_MCP_PUBLIC_LINKS=true` only if you explicitly need unlisted, anonymously retrievable URLs for legacy clients. Anyone who receives such a link can view the file; do not enable this mode for confidential or customer material. Deletion or revocation cannot recall copies already downloaded.

The server normalizes uploads and removes metadata. Prompts, results and files persist on your volume. Selected providers receive prompts and reference bytes. Check their retention terms, including [OpenAI data controls](https://developers.openai.com/api/docs/guides/your-data). Gemini requests `store=false` for the interaction object. Other provider retention can still apply. FLUX delivery requests omit API keys and clients receive local links.

New edits record the local filename of any mask or markup in settings. Older records cannot recover missing edit inputs. History and image info show saved links on the current server origin. After a domain change, use the filename or get a fresh link from history. Previous origins are not accepted as reference sources.

A failed deletion can leave part of the pair on disk. The library keeps the ownership record until both files are removed. Restore write access and retry the confirmed deletion with the original filename, even after a restart. Previously untracked files require separate review of the private volume.

### Accounting

The default allowance is 900 image attempts per UTC month across projects. It is not a dollar cap. A request for three images reserves three units before dispatch. With two units left, the server refuses the entire request. Failed and interrupted attempts remain counted. Uploads consume zero units. Crossing 80% triggers a warning in the response and server logs.

An exact fit is allowed. Before dispatch the server checks a lower bound for storage. It checks the actual encoded size of each original and preview when saving. An unexpectedly large result can still exceed the remaining capacity after a paid call. Leave space for the whole batch. If a direct client disconnects, even waiting work may still run. Check history before retrying.

The estimate for supported GPT Image 2.5 and 2.6 models uses USD 5 per million text input tokens, 8 per million image input tokens and 30 per million output tokens before discounts. Calls with missing usage details appear as unpriced. SVG authoring is billed separately, so SVG totals remain unpriced even when rendering token usage is known. Conflicting OpenAI input, output or total token counters and non-image output make the estimate unknown. Grok uses provider-reported USD ticks when present (10^10 ticks per USD); FLUX uses reported settled credits (USD 0.01 per credit). Gemini usage is recorded but not converted to USD; such calls remain unpriced, never free. `get_usage` includes a per-provider breakdown. If a provider returns known settled cost but image decoding/retrieval fails, retain that cost on the failed attempt. The shared attempt allowance is not a monetary ceiling. Check each provider's actual billing dashboard.

## Railway

1. Connect the GitHub repository and select the intended release branch. A deployment can restart the service, so finish active batches first.
2. Use the [Dockerfile](Dockerfile) and [railway.json](railway.json). Run one replica and one process. The queue and OAuth cache are process-local. Keep the volume private and use HTTPS.
3. Attach a persistent volume at `/data`. Set `DATA_DIR=/data` and the owner credential plus at least one provider key. Railway's `RAILWAY_VOLUME_MOUNT_PATH` lets the server reject a data directory outside the mount.
4. Enable a public HTTPS domain. For a custom origin, set `PUBLIC_BASE_URL` to that origin. Deploy and check `GET /health` for HTTP 200 and `ok`.
5. Check that unauthenticated `POST /mcp` returns 401. Connect with OAuth or Bearer and call `get_budget` before sending a paid request.

| Path under `DATA_DIR` | Contents |
| --- | --- |
| `images/` | Originals and JPEG previews served through `/i/{name}`. SVG uses a sandboxed content policy. |
| `activity.sqlite3` | Projects, prompts, attempts, provider usage, settings and file ownership. |
| `oauth-state.json` | Client registrations and hashed OAuth tokens. |
| `revoked-keys.json` | Disabled project key digests, independent of OAuth sessions. |

Back up the full volume before migrations or rollback. For an existing installation, ensure its data volume is writable by container UID/GID 10001 and expect a one-time OAuth sign-in after upgrade. Check your hosting plan for backups and [log retention](https://docs.railway.com/observability/logs). Railway retains logs for 3 days on Free, 7 on Trial or Hobby, 30 on Pro and up to 90 on Enterprise. Arrange private archival separately for longer retention. On first ledger startup, existing originals are imported into `default` by filename date. Historical failures from before the ledger existed cannot be recovered. Preserve the private volume when upgrading.

## Security and verification

The test suite uses synthetic images and fake provider responses, so it does not spend API credits. It checks request validation, per-project access, OAuth revocation, storage accounting, file lifecycle and the image API boundary. See [CI](.github/workflows/ci.yml) and [security reporting](SECURITY.md). Real provider capabilities depend on your account, model access and the current provider APIs.

MCP requests validate Host against the public origin and Origin against the same origin or explicitly trusted browser origins. Uvicorn runs with `proxy_headers=True` and `forwarded_allow_ips="*"` so deployments behind a managed proxy preserve client scheme/IP; a reverse proxy must preserve the configured public Host, and untrusted direct exposure should not rely on forwarded headers. Direct disconnected clients do not release an in-flight paid request slot early; already submitted work finishes into history when the process remains alive. Queue slow provider calls (particularly FLUX) rather than relying on a long direct HTTP request; Railway and other proxies may close idle connections. There is no automatic paid replay. Direct execution admits two requests, queue preflight admits one bounded reference-loading task, and uploads admit one normalization at a time (up to four pending uploads); no more than 48 MiB reference bytes per request, and provider limits may be lower.

Before sharing or deploying, configure a strong random owner credential, project-specific keys where needed, a private persistent volume, TLS, and reasonable usage and storage limits. The default installation is for one trusted owner and its authorized projects. The provider response and partial stream also have a bounded response size. On a restart, the service reconciles interrupted file writes using pending-file records and preserves unrelated legacy files.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Health works but the client gets 401 | Use the full `/mcp` endpoint. Reconnect OAuth or check the bearer secret. Health is public. |
| The client shows only two tools | Refresh tool discovery or reconnect. This release exposes 18 tools. |
| The image URL returns 404 or does not show in chat | Retrieve it with an authorized Bearer credential or use the attached preview / `get_image_preview` with the original link. |
| Storage limit reached | Inspect project storage and remove unneeded tracked files only after confirmation, or deliberately raise the configured limit. |
| An edit cannot find an image | Use a raster link from the same server and project. Upload external photos first. |
| A provider rejects an option | Look up `list_providers`; OpenAI presets and OpenAI-specific options are not automatically translated. |
| A batch stopped | Inspect `get_job` and `get_history`. One failed item stops the batch. Check completed results before resubmitting. |
| A job disappeared after deployment | The queue keeps up to 64 jobs in memory, including up to eight active batches. One batch runs at a time. Restarts clear jobs without replay. |
| Monthly allowance reached | Check `get_budget` and `get_usage`. The allowance resets at the next UTC month. Deleting files does not refund attempts. |

[OpenAI image generation guide](https://developers.openai.com/api/docs/guides/image-generation) · [Railway GitHub deployments](https://docs.railway.com/deployments/github-autodeploys)

## License

See [LICENSE](LICENSE). Image Studio MCP is an independent project. OpenAI and the names of client products belong to their respective owners.

## Verifying a distribution

The owner repository's release-ready branch and version tags create a source-only
archive in GitHub Actions only after the Windows and Linux test matrix, dependency
audit and Docker build pass. The archive is generated from the exact committed
Git tree, checked byte-for-byte, and attested using GitHub's short-lived OIDC
identity. A separate job verifies its provenance before the candidate can be
considered ready. GitHub Actions artifacts are review candidates, not automatic
public GitHub Releases. No container image or unverified provider behavior is
certified by the source attestation.

Download the archive from a successful Actions run, then verify it before
extracting (GitHub CLI installed; replace `EXPECTED_COMMIT` with the exact commit SHA).
This single-line command works in Windows PowerShell 5.1 and POSIX shells:

```powershell
gh attestation verify image-studio-mcp-source.tar.gz -R icefreedomes-tech/image-studio-mcp --signer-workflow icefreedomes-tech/image-studio-mcp/.github/workflows/ci.yml --source-ref refs/heads/release-ready --source-digest EXPECTED_COMMIT --deny-self-hosted-runners
```

For a tagged release replace the source ref with its actual tag. Verify the SHA-256
against the release or successful verification job output. This proves provenance
and integrity of the archive, not that every integration or deployment is secure.
