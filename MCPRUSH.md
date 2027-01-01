# Image Studio MCP catalog drafts

These materials describe the proposed 1.1.1 update. Version 1.1.0 is published; the 1.1.1 package and listing update remain pending maintainer approval. The service runs on the user's own machine. No hosted endpoint or shared credentials are offered.

## MCPRush listing

| Field | Value |
| --- | --- |
| Source | Public Git repository at https://github.com/icefreedomes-tech/image-studio-mcp |
| Manifest | `server.json` |
| Hosting | Runs on the user’s machine |
| Price | Free local software. Provider image generation and editing may cost money. |
| Title | Image Studio MCP |
| Summary | Generate, edit and reuse images across MCP clients with private project libraries and batch jobs. |
| Suggested tags | images, image-editing, design, self-hosted, productivity |
| License | [MIT](LICENSE) |
| Requirements | Docker with Linux containers, a supported provider account, a Streamable HTTP client with OAuth or bearer support |
| Support | [GitHub issues](https://github.com/icefreedomes-tech/image-studio-mcp/issues) for non-sensitive questions. Follow [SECURITY.md](SECURITY.md) for private reports. |

### Description

Create a draft from a prompt or upload a product photo. Use reference images to edit it, queue variations and retrieve the original and its settings from a second authorized client. Choose OpenAI, Google Gemini, xAI Grok or Black Forest Labs FLUX for each request. Available options depend on the adapter, model and provider account.

One owner manages separate project libraries. The owner can read, spend, delete and revoke across projects. A project bearer key limits library access to its project but still permits paid work and deletion there. Keep credentials in the local server configuration. The selected provider receives prompts and selected reference bytes. Files, history and usage persist on a local Docker volume. Pending jobs do not survive restarts. Downloads require authorization by default. See the [tool list](README.md#tools) and [privacy notes](README.md#image-access-and-privacy).

### Installation text for the listing

1. Use the full 40-character commit from the approved version record for 1.1.1. Complete just the [verified checkout](README.md#install-the-reviewed-revision) in a new directory. Return here before configuring or running the server.
2. In that directory copy `.env.example` to a new private `.env`. Set a random `IMAGE_MCP_TOKEN` of at least 32 characters and one or more provider credentials. For project-only clients, [configure PROJECT_KEY_HASHES](README.md#project-access) before starting Docker. Keep all values local. Do not send them to the directory or to an agent.
3. Build the image and start it from the verified source root. These commands work in PowerShell and POSIX shells. Stop if the build fails. Use a new volume for a new instance.

```powershell
docker build -t image-studio-mcp:local .
```

```powershell
docker run --rm --env-file .env -e DATA_DIR=/data --publish 127.0.0.1:8000:8000 --volume image-studio-mcp-data:/data image-studio-mcp:local
```

4. Check `http://127.0.0.1:8000/health`. Connect a client on this machine to `http://127.0.0.1:8000/mcp`. Approve owner OAuth only for a trusted client or use a project bearer credential. Ask for `list_providers`, then `get_history` for the project. Neither generates an image. Ask before spending on an edit.

### Submission checks for the maintainer

The [MCPRush documentation](https://mcprush.com/docs) says Git import reads the default branch and ignores a branch or commit in the URL. Wait until its public HEAD matches the approved SHA. Include that literal SHA, a durable release link and pinned `gh attestation verify` flags (`--signer-workflow`, `--source-ref`, `--source-digest`, `--deny-self-hosted-runners`) in the installation text before submission. Select the local, free option. Check all imported fields and the 18 tools against discovery. Remove any request for hosted variables, gateway credentials or a remote URL. Recheck the listing after changes. Keep SQLite and files on the user's persistent volume.

External catalog metadata observations (not server architecture changes): on v1.1.0, MCPRush displayed `Transport: stdio`, static tool labels `6 write, 0 network` (`generate_image` and `queue_images` marked `read`), `Verification: repo (-1)` (missing GitHub OIDC SLSA attestations), and "cannot be pinned to a release". The actual runtime exposes Streamable HTTP only, 10 `readOnlyHint=true` tools, 8 non-readOnly tools, and 3 `openWorldHint=true` paid network tools, pinned by tag, commit SHA and signed GHCR digest. Do not alter the server architecture or remove tools to chase scanner scores; request metadata corrections from the catalog maintainer instead.

## Official MCP Registry

[server.json](server.json) describes a local Docker package with Streamable HTTP. It declares no shared remote. The [Registry package rules](https://modelcontextprotocol.io/registry/package-types) support GHCR and require the server name to match the image label. [GitHub documents free public package use](https://docs.github.com/en/billing/concepts/product-billing/github-packages). Treat any private storage or runner fees separately. No commercial hosting is required.

1. Reserve the version only after checking namespace ownership, tag availability and approval. The proposed identifier is `ghcr.io/icefreedomes-tech/image-studio-mcp:1.1.1`. Change the version everywhere and repeat verification if it is taken.
2. After separate publication approval, build from the verified archive. Record and verify the image digest, platform, source revision and image provenance independently. Inspect the final image for `io.modelcontextprotocol.server.name=io.github.icefreedomes-tech/image-studio-mcp`. A source attestation covers only the archive.
3. Confirm an anonymous pull resolves to the recorded public digest and run the local installation from that digest. Verify loopback binding, persistence and the client handshake. A package installer must support Docker arguments, named volumes and local HTTP. Use the source steps if it cannot.
4. Follow the [publisher quickstart](https://modelcontextprotocol.io/registry/quickstart) and [GitHub namespace authentication](https://modelcontextprotocol.io/registry/authentication). Validate the manifest and ownership against the published package. Submit only after explicit registration approval and inspect the resulting record. Never include a real credential in metadata.
