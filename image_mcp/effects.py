"""MCP discovery hints. Authorization and confirmation remain server checks."""

from mcp_types import ToolAnnotations

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
UPLOAD = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
# Saved outputs are additive, but paid calls irreversibly spend the shared allowance.
PAID = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)
REMOVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
# Each call can terminate another set of active sessions, including the caller's.
SIGN_OUT = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
