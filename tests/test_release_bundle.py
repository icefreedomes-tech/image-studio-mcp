"""Regression gates for the source-release packaging contract."""
import importlib.util
import subprocess
import tarfile
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / ".github/scripts/package_release.py"
SPEC = importlib.util.spec_from_file_location("package_release", MODULE)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def committed_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "core.autocrlf", "true")
    git(repo, "config", "user.name", "Synthetic test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_bytes(b"committed\n")
    (repo / ".env.example").write_bytes(b"PLACEHOLDER=\n")
    git(repo, "add", "README.md", ".env.example")
    git(repo, "commit", "-qm", "Synthetic fixture")
    return repo


def test_bundle_matches_commit_not_working_directory(tmp_path):
    repo = committed_repo(tmp_path)
    (repo / "README.md").write_bytes(b"uncommitted\n")
    (repo / ".env").write_bytes(b"SYNTHETIC_NOT_A_KEY=example\n")
    archive = tmp_path / "source.tar.gz"
    sha, count, digest = release.package(repo, "HEAD", archive)
    assert sha == git(repo, "rev-parse", "HEAD").decode().strip()
    assert count == 2 and len(digest) == 64
    with tarfile.open(archive, "r:gz") as bundle:
        assert bundle.extractfile("image-studio-mcp/README.md").read() == b"committed\n"
        assert not any(name.endswith("/.env") for name in bundle.getnames())
    with pytest.raises(FileExistsError):
        release.package(repo, "HEAD", archive)


def test_bundle_rejects_unapproved_tracked_file(tmp_path):
    repo = committed_repo(tmp_path)
    (repo / ".env").write_bytes(b"SYNTHETIC_ONLY=example\n")
    git(repo, "add", ".env")
    git(repo, "commit", "-qm", "Synthetic forbidden file")
    archive = tmp_path / "source.tar.gz"
    with pytest.raises(ValueError, match="Unapproved distribution path"):
        release.package(repo, "HEAD", archive)
    assert not archive.exists()


def test_bundle_rejects_omitted_committed_source(tmp_path):
    repo = committed_repo(tmp_path)
    (repo / ".gitattributes").write_bytes(b"README.md export-ignore\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-qm", "Synthetic omission")
    with pytest.raises(ValueError, match="omitted committed source"):
        release.package(repo, "HEAD", tmp_path / "source.tar.gz")
    assert not (tmp_path / "source.tar.gz").exists()


def test_changed_bytes_leave_no_candidate_and_allow_retry(tmp_path):
    repo = committed_repo(tmp_path)
    original = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / ".gitattributes").write_bytes(b"README.md export-subst\n")
    (repo / "README.md").write_bytes(b"revision $Format:%H$\n")
    git(repo, "add", ".gitattributes", "README.md")
    git(repo, "commit", "-qm", "Synthetic substitution")
    archive = tmp_path / "source.tar.gz"
    with pytest.raises(ValueError, match="differs from Git tree"):
        release.package(repo, "HEAD", archive)
    assert not archive.exists()
    sha, count, _ = release.package(repo, original, archive)
    assert sha == original and count == 2 and archive.is_file()


def test_bundle_rejects_ignored_private_state_in_source_directories():
    root = MODULE.parents[2]
    patterns = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in patterns:
        if not pattern or pattern.startswith(("#", "!")):
            continue
        name = pattern.replace("*", "sample")
        if name.endswith("/"):
            name += "fixture.txt"
        for folder in (".github", "image_mcp", "tests"):
            assert not release.public_path(f"{folder}/{name}"), name
