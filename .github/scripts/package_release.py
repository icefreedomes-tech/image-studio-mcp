"""Build and validate a source-only distribution from one committed Git tree."""
import hashlib
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath

ROOT_FILES = {
    ".dockerignore", ".env.example", ".gitattributes", ".gitignore",
    "Dockerfile", "LICENSE", "README.md", "SECURITY.md", "constraints.txt",
    "railway.json", "requirements-dev.txt", "requirements.txt",
}
ROOT_DIRS = {".github", "image_mcp", "tests"}
FORBIDDEN = {".git", ".venv", "data", "images", "worklog", "__pycache__", "node_modules"}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def public_path(name):
    parts = PurePosixPath(name).parts
    if name in ROOT_FILES:
        return True
    if not parts or parts[0] not in ROOT_DIRS:
        return False
    return not any(
        item in FORBIDDEN or item.startswith(".env") or item.endswith((".sqlite3", ".pem", ".key"))
        for item in parts
    )


def package(repo, revision, archive):
    repo, archive = Path(repo), Path(archive)
    sha = git(repo, "rev-parse", "--verify", revision + "^{commit}").decode().strip()
    expected = {}
    for entry in git(repo, "ls-tree", "-r", "-z", sha).split(b"\0"):
        if not entry:
            continue
        meta, raw_name = entry.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        name = raw_name.decode("utf-8")
        if kind != "blob" or mode not in {"100644", "100755"} or not public_path(name):
            raise ValueError(f"Unapproved distribution path: {name}")
        expected["image-studio-mcp/" + name] = oid
    if archive.exists():
        raise FileExistsError(archive)
    git(repo, "-c", "core.autocrlf=false", "archive", "--format=tar.gz", "--prefix=image-studio-mcp/",
        f"--output={archive.resolve()}", sha)
    seen = set()
    with tarfile.open(archive, "r:gz") as bundle:
        for item in bundle:
            if item.isdir():
                if item.name != "image-studio-mcp" and not any(
                    name.startswith(item.name.rstrip("/") + "/") for name in expected
                ):
                    raise ValueError(f"Unexpected directory: {item.name}")
                continue
            if not item.isfile() or item.name not in expected or item.name in seen:
                raise ValueError(f"Unexpected archive member: {item.name}")
            if bundle.extractfile(item).read() != git(repo, "cat-file", "blob", expected[item.name]):
                raise ValueError(f"Archive differs from Git tree: {item.name}")
            seen.add(item.name)
    if seen != set(expected):
        raise ValueError("Archive omitted committed source")
    return sha, len(seen), hashlib.sha256(archive.read_bytes()).hexdigest()


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("usage: package_release.py REPO REVISION ARCHIVE")
    sha, count, digest = package(*sys.argv[1:])
    print(f"Source commit: {sha}; files: {count}; SHA-256: {digest}")
