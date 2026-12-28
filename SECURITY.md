# Security policy

## Deployment responsibilities

Image Studio MCP is designed for a single owner and that owner's authorized projects. It is not a public multi-tenant API or a proxy for sharing another person's provider API key. Use a private persistent volume, strong independent credentials, TLS for remote access, and bounded image storage and monthly attempts. Never include API keys, personal instance addresses, project files or production logs in public issues or examples.

Use the current supported dependency versions. Review release notes and advisory reports before deploying. Enable public image links only if you explicitly need them for non-confidential artifacts.

Each request routes to one explicitly selected or configured default provider; there is no automatic paid fallback. Provider keys are separate server-side secrets. Reference bytes must belong to the authorized project and are sent only to the selected provider. The external provider and its data retention terms remain outside this server's control. FLUX status and signed delivery URLs are constrained to documented HTTPS hosts; no forwarding credentials to delivery URLs and no redirects. Do not treat synthetic verification as a live-provider audit.

The MCP transport checks the configured public Host and exact trusted browser Origin values. Request bodies, reference loading, upload normalization and in-flight image execution have explicit bounds. A disconnected caller does not cause a second paid request or release a running request slot; already submitted work completes into history where possible. No public image-provider sandbox credentials were documented; never treat example keys as live credentials.

## Reporting an issue

Please report suspected security vulnerabilities privately through the repository's GitHub private vulnerability reporting feature if available, or through an independently verified private maintainer contact. Do not post proof-of-concept details, secrets, production endpoints, or third-party personal data in a public issue.

Use synthetic data and a local instance for verification. Include the affected version, a brief impact description, and any relevant defensive context. The maintainer can coordinate follow-up and disclosure privately.

## Verification

The CI workflow runs the synthetic test suite and a Python dependency vulnerability scan. An advisory without a fix may require a documented, narrowly scoped exception only after code-level applicability review. The workflow does not claim that all security risks are eliminated or that a third-party deployment has been audited.
