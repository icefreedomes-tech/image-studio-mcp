# Security policy

## Deployment responsibilities

Image Studio MCP is designed for a single owner and that owner's authorized projects. It is not a public multi-tenant API or a proxy for sharing another person's OpenAI API key. Use a private persistent volume, strong independent credentials, TLS for remote access, and bounded image storage and monthly attempts. Never include API keys, personal instance addresses, project files or production logs in public issues or examples.

Use the current supported dependency versions. Review release notes and advisory reports before deploying. Enable public image links only if you explicitly need them for non-confidential artifacts.

## Reporting an issue

Please report suspected security vulnerabilities privately through the repository's GitHub private vulnerability reporting feature if available, or through an independently verified private maintainer contact. Do not post proof-of-concept details, secrets, production endpoints, or third-party personal data in a public issue.

Use synthetic data and a local instance for verification. Include the affected version, a brief impact description, and any relevant defensive context. The maintainer can coordinate follow-up and disclosure privately.

## Verification

The CI workflow runs the synthetic test suite and a Python dependency vulnerability scan. An advisory without a fix may require a documented, narrowly scoped exception only after code-level applicability review. The workflow does not claim that all security risks are eliminated or that a third-party deployment has been audited.
