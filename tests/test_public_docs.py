"""Public documentation and CI release hygiene."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_public_readme_has_no_personal_deployment():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert not re.search(r"https?://[a-zA-Z0-9.-]+\.up\.railway\.app", readme)
    assert "https://your-image-mcp.example/mcp" in readme
    assert "not an official OpenAI product" in readme
    assert "not a dollar cap" in readme


def test_readme_documents_public_config():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    names = ("IMAGE_MCP_PUBLIC_LINKS", "IMAGE_MCP_STORAGE_LIMIT_BYTES", "IMAGE_MCP_MAX_BODY_BYTES")
    for name in names:
        assert name in text
        assert name in example


def test_narrow_dependency_audit_exception_stays_applicable():
    # CVE-2026-137940 concerns ImageMath integer arithmetic, which is not used.
    # Fail if the project starts importing or referring to the affected module.
    for path in (ROOT / "image_mcp").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all("ImageMath" not in name.name for name in node.names), path
            if isinstance(node, ast.ImportFrom):
                assert "ImageMath" not in (node.module or ""), path
                assert all(name.name != "ImageMath" for name in node.names), path
            if isinstance(node, ast.Attribute):
                assert node.attr != "ImageMath", path
            if isinstance(node, ast.Name):
                assert node.id != "ImageMath", path


def test_readme_lists_all_runtime_modules():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    modules = sorted(path.name for path in (ROOT / "image_mcp").glob("*.py") if path.name != "__init__.py")
    missing = [name for name in modules if f"[{name}](image_mcp/{name})" not in readme]
    assert not missing, f"README missing modules: {missing}"


def test_public_docs_have_no_long_dashes():
    for name in ("README.md", "MCPRUSH.md", "SECURITY.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "\u2014" not in text and "\u2013" not in text, name
