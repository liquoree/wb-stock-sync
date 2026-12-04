"""Build a deterministic, audited project ZIP outside the repository."""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

MAX_ARCHIVE_BYTES = 20_000_000
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("private_key", re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("credential_url", re.compile(rb"(?:https?|ssh)://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)),
    ("authorization_bearer", re.compile(rb"(?i)authorization\s*[:=]\s*bearer\s+\S{24,}")),
    (
        "github_token",
        re.compile(rb"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("aws_access_key", re.compile(rb"\bAKIA[0-9A-Z]{16}\b")),
    ("jwt", re.compile(rb"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b")),
    (
        "secret_assignment",
        re.compile(
            rb"(?i)(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|secret|wb[_-]?token)"
            rb"\s*[:=]\s*[\"']?([A-Za-z0-9_./+=-]{16,})"
        ),
    ),
)
EXCLUDED_COMPONENTS = {
    ".env",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "logs",
    "codex-sessions",
    "sessions",
}
EXCLUDED_SUFFIXES = {".sqlite", ".sqlite3", ".db", ".log", ".jsonl", ".pyc", ".pyo"}
SAFE_PLACEHOLDER_PREFIXES = (b"fixture-", b"synthetic-", b"mock-", b"test")


class PackageError(RuntimeError):
    """Safe user-facing package error; never contains file contents."""


def normalize_git_index(index_path: Path) -> None:
    """Remove volatile stat cache fields while preserving the index tree and object IDs."""
    try:
        data = bytearray(index_path.read_bytes())
    except OSError:
        raise PackageError("git_index_unavailable") from None
    if len(data) < 32 or data[:4] != b"DIRC" or struct.unpack(">I", data[4:8])[0] != 2:
        raise PackageError("unsupported_git_index")
    entry_count = struct.unpack(">I", data[8:12])[0]
    offset = 12
    end = len(data) - 20
    for _ in range(entry_count):
        if offset + 62 > end:
            raise PackageError("invalid_git_index")
        entry_start = offset
        data[offset : offset + 24] = b"\0" * 24
        data[offset + 28 : offset + 40] = b"\0" * 12
        flags = struct.unpack(">H", data[offset + 60 : offset + 62])[0]
        if flags & 0x4000:
            raise PackageError("unsupported_git_index")
        try:
            path_end = data.index(0, offset + 62, end)
        except ValueError:
            raise PackageError("invalid_git_index") from None
        entry_size = path_end + 1 - entry_start
        offset = entry_start + ((entry_size + 7) // 8) * 8
    if offset > end:
        raise PackageError("invalid_git_index")
    # Optional index extensions follow the entries before the trailing checksum.
    while offset < end:
        if offset + 8 > end:
            raise PackageError("invalid_git_index")
        extension_size = struct.unpack(">I", data[offset + 4 : offset + 8])[0]
        offset += 8 + extension_size
    if offset != end:
        raise PackageError("invalid_git_index")
    data[end:] = hashlib.sha1(data[:end]).digest()
    try:
        index_path.write_bytes(data)
    except OSError:
        raise PackageError("git_index_unavailable") from None


def git(root: Path, *args: str, check: bool = True) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if check and result.returncode:
        raise PackageError("git_check_failed")
    return result.stdout


def decode_paths(raw: bytes) -> list[str]:
    return [entry.decode("utf-8", errors="surrogateescape") for entry in raw.split(b"\0") if entry]


def is_excluded(path: str) -> bool:
    parts = PurePosixPath(path.replace("\\", "/")).parts
    name = PurePosixPath(path).name.lower()
    return (
        any(part.lower() in EXCLUDED_COMPONENTS for part in parts)
        or name.startswith(".env.")
        and name != ".env.example"
        or PurePosixPath(name).suffix.lower() in EXCLUDED_SUFFIXES
        or name.startswith("rollout-")
        and name.endswith(".jsonl")
    )


def is_session_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    name = PurePosixPath(normalized).name.lower()
    return (
        any(part.lower() in {"sessions", "codex-sessions"} for part in parts)
        or PurePosixPath(name).suffix.lower() == ".jsonl"
        or name.startswith("rollout-")
    )


def validate_path(path: str) -> None:
    parsed = PurePosixPath(path)
    if (
        parsed.is_absolute()
        or not parsed.parts
        or any(part in ("", ".", "..") for part in parsed.parts)
    ):
        raise PackageError("unsafe_repository_path")
    if any(ord(char) < 32 for char in path):
        raise PackageError("unsafe_repository_path")


def find_secret(data: bytes) -> str | None:
    for label, pattern in SECRET_PATTERNS:
        for match in pattern.finditer(data):
            if label == "credential_url":
                host_match = re.match(
                    rb"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]+)?",
                    data[match.end() :],
                )
                host_value = host_match.group().lower() if host_match else b""
                if not host_value or host_value.endswith((b".invalid", b".example", b".test")):
                    continue
            if label == "secret_assignment":
                value = match.group(1).lower()
                if value.startswith(SAFE_PLACEHOLDER_PREFIXES) or (
                    b"test" in value and b"secret" in value
                ):
                    continue
            return label
    return None


def scan_git_history(
    root: Path, path_by_oid: dict[str, set[str]], reachable_oids: set[str]
) -> None:
    if any(is_session_path(path) for paths in path_by_oid.values() for path in paths):
        raise PackageError("session_path_in_git_history")
    process = subprocess.Popen(
        ["git", "-C", str(root), "cat-file", "--batch"],
        stderr=subprocess.DEVNULL,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    try:
        for object_id in sorted(reachable_oids):
            process.stdin.write(object_id.encode("ascii") + b"\n")
            process.stdin.flush()
            header_line = process.stdout.readline()
            header = header_line.split()
            if len(header) != 3:
                raise PackageError("git_object_scan_failed")
            oid, _kind, size_raw = header
            size = int(size_raw)
            paths = path_by_oid.get(oid.decode("ascii"), set())
            if any(is_session_path(item) for item in paths):
                raise PackageError("session_path_in_git_history")
            if any(
                Path(item).name.lower() == ".env"
                or Path(item).name.lower().startswith(".env.")
                and Path(item).name.lower() != ".env.example"
                for item in paths
            ):
                raise PackageError("env_file_in_git_history")
            remaining = size
            overlap = b""
            while remaining:
                chunk = process.stdout.read(min(1_048_576, remaining))
                if not chunk:
                    raise PackageError("git_object_scan_failed")
                label = find_secret(overlap + chunk)
                if label:
                    raise PackageError(f"secret_detected_in_git_history:{label}")
                overlap = (overlap + chunk)[-512:]
                remaining -= len(chunk)
            if process.stdout.read(1) != b"\n":
                raise PackageError("git_object_scan_failed")
        process.stdin.close()
        if process.wait() != 0:
            raise PackageError("git_object_scan_failed")
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()


def create_reachable_git_copy(root: Path, parent: Path) -> Path:
    """Create a temporary repository with unchanged refs/commits and no unreachable objects."""
    staged_root = parent / "project"
    staged_root.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", str(staged_root)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    bundle_path = parent / "project.bundle"
    git(root, "bundle", "create", str(bundle_path), "--all")
    git(staged_root, "bundle", "unbundle", str(bundle_path))
    source_refs_data = git(root, "for-each-ref", "--format=%(refname) %(objectname)")
    for line in source_refs_data.splitlines():
        refname, object_id = line.split(maxsplit=1)
        git(staged_root, "update-ref", refname.decode("ascii"), object_id.decode("ascii"))
    head_ref_raw = git(root, "symbolic-ref", "--quiet", "HEAD", check=False).strip()
    if head_ref_raw:
        head_ref = head_ref_raw.decode("ascii")
        if not head_ref.startswith("refs/heads/"):
            raise PackageError("unsupported_head_reference")
        git(staged_root, "checkout", "--quiet", "--force", head_ref)
    else:
        head = git(root, "rev-parse", "HEAD").decode("ascii").strip()
        git(staged_root, "checkout", "--quiet", "--force", "--detach", head)

    remote_config = git(root, "config", "--local", "--get-regexp", r"^remote\.", check=False)
    for line in remote_config.splitlines():
        key, value = line.split(maxsplit=1)
        git(
            staged_root,
            "config",
            "--add",
            key.decode("utf-8", errors="surrogateescape"),
            value.decode("utf-8", errors="surrogateescape"),
        )

    # The index cache and reflogs contain checkout timestamps; neither is commit history.
    git(staged_root, "read-tree", "HEAD")
    shutil.rmtree(staged_root / ".git" / "logs", ignore_errors=True)

    staged_refs = set(
        git(staged_root, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
    )
    if (
        set(source_refs_data.splitlines()) != staged_refs
        or git(staged_root, "status", "--porcelain=v1").strip()
    ):
        raise PackageError("git_copy_incomplete")
    fsck = subprocess.run(
        ["git", "-C", str(staged_root), "fsck", "--full", "--no-reflogs", "--unreachable"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if fsck.returncode or fsck.stdout:
        raise PackageError("git_copy_integrity_failed")
    if git(staged_root, "rev-parse", "--show-object-format").strip() != b"sha1":
        raise PackageError("unsupported_git_object_format")
    normalize_git_index(staged_root / ".git" / "index")
    return staged_root / ".git"


def current_tree_files(root: Path) -> list[tuple[str, int, Path]]:
    entries = git(root, "ls-files", "--stage", "-z")
    files: list[tuple[str, int, Path]] = []
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode = int(metadata.split()[0], 8)
        path = raw_path.decode("utf-8", errors="surrogateescape")
        validate_path(path)
        if is_excluded(path):
            raise PackageError("tracked_runtime_or_secret_path")
        files.append((path, mode, root.joinpath(*PurePosixPath(path).parts)))
    return sorted(files, key=lambda item: item[0].encode("utf-8", errors="surrogateescape"))


def audit(root: Path) -> list[tuple[str, int, Path]]:
    if git(root, "status", "--porcelain=v1", "--untracked-files=all").strip():
        raise PackageError("working_tree_not_clean")
    remotes = git(root, "config", "--local", "--get-regexp", r"^remote\..*\.url$", check=False)
    if remotes and find_secret(remotes):
        raise PackageError("credential_in_git_config")
    # Reject any URL user-info, even if it is not shaped like a known token.
    if re.search(rb"(?:https?|ssh)://[^/\s@]+@", remotes, re.IGNORECASE):
        raise PackageError("credential_in_git_config")

    objects = git(root, "rev-list", "--all", "--objects")
    path_by_oid: dict[str, set[str]] = {}
    reachable_oids: set[str] = set()
    for line in objects.splitlines():
        oid_raw, _, raw_path = line.partition(b" ")
        reachable_oids.add(oid_raw.decode("ascii"))
        if raw_path:
            path = raw_path.decode("utf-8", errors="surrogateescape")
            if is_session_path(path):
                raise PackageError("session_path_in_git_history")
            if Path(path).name.lower() == ".env" or (
                Path(path).name.lower().startswith(".env.")
                and Path(path).name.lower() != ".env.example"
            ):
                raise PackageError("env_file_in_git_history")
            path_by_oid.setdefault(oid_raw.decode("ascii"), set()).add(path)
    scan_git_history(root, path_by_oid, reachable_oids)

    files = current_tree_files(root)
    for _path, mode, disk_path in files:
        if mode not in (0o100644, 0o100755):
            raise PackageError("symlink_in_repository")
        try:
            contents = disk_path.read_bytes()
        except OSError:
            raise PackageError("tracked_file_unavailable") from None
        label = find_secret(contents)
        if label:
            raise PackageError(f"secret_detected_in_worktree:{label}")

    git_config = root / ".git" / "config"
    if not git_config.is_file():
        raise PackageError("standard_git_directory_required")
    git_dir = root / ".git"
    if (git_dir / "shallow").exists():
        raise PackageError("shallow_git_history")
    for alternate in (
        git_dir / "objects" / "info" / "alternates",
        git_dir / "objects" / "info" / "http-alternates",
    ):
        if alternate.exists():
            raise PackageError("external_git_object_store")
    try:
        config_contents = git_config.read_bytes()
    except OSError:
        raise PackageError("git_config_unavailable") from None
    if re.search(rb"(?:https?|ssh)://[^/\s@]+@", config_contents, re.IGNORECASE):
        raise PackageError("credential_in_git_config")
    label = find_secret(config_contents)
    if label:
        raise PackageError(f"secret_detected_in_git_config:{label}")
    for metadata_path in (root / ".git").rglob("*"):
        relative = metadata_path.relative_to(root / ".git").parts
        if is_session_path(metadata_path.relative_to(root).as_posix()):
            raise PackageError("session_path_in_git_directory")
        if any(part.lower() in {".env", "sessions", "codex-sessions"} for part in relative) or (
            metadata_path.name.lower() == ".env"
            or metadata_path.name.lower().startswith(".env.")
            and metadata_path.name.lower() != ".env.example"
            or metadata_path.name.lower().startswith("rollout-")
        ):
            raise PackageError("sensitive_path_in_git_directory")
        if not metadata_path.is_file() or "objects" in relative:
            continue
        try:
            metadata = metadata_path.read_bytes()
        except OSError:
            raise PackageError("git_metadata_unavailable") from None
        label = find_secret(metadata)
        if label:
            raise PackageError(f"secret_detected_in_git_metadata:{label}")
    return files


def add_file(archive: zipfile.ZipFile, archive_path: str, disk_path: Path, mode: int) -> None:
    info = zipfile.ZipInfo(archive_path, FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (stat.S_IFREG | (mode & 0o777)) << 16
    archive.writestr(
        info, disk_path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9
    )


def build_archive(root: Path, destination: Path) -> tuple[int, str]:
    root = root.resolve(strict=True)
    destination = destination.resolve(strict=False)
    try:
        destination.relative_to(root)
    except ValueError:
        pass
    else:
        raise PackageError("archive_must_be_outside_repository")
    if destination.exists() or destination.suffix.lower() != ".zip":
        raise PackageError("invalid_or_existing_archive_path")
    files = audit(root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="wb-stock-sync-git-copy-") as temp_dir:
            git_root = create_reachable_git_copy(root, Path(temp_dir))
            git_disk_files = sorted(git_root.rglob("*"), key=lambda item: item.as_posix())
            if any(item.is_symlink() for item in git_disk_files):
                raise PackageError("symlink_in_git_directory")
            expected_names = {path for path, _, _ in files}
            expected_names.update(
                (Path(".git") / item.relative_to(git_root)).as_posix()
                for item in git_disk_files
                if item.is_file()
            )
            with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
                for path, mode, disk_path in files:
                    add_file(archive, path, disk_path, mode)
                for disk_path in git_disk_files:
                    relative = (Path(".git") / disk_path.relative_to(git_root)).as_posix()
                    if disk_path.is_file():
                        add_file(
                            archive,
                            relative,
                            disk_path,
                            stat.S_IMODE(disk_path.stat().st_mode),
                        )
        size = destination.stat().st_size
        if size > MAX_ARCHIVE_BYTES:
            raise PackageError("archive_exceeds_20mb")
        with zipfile.ZipFile(destination, "r") as archive:
            if archive.testzip() is not None:
                raise PackageError("archive_crc_failed")
            names = archive.namelist()
            if len(names) != len(set(names)) or set(names) != expected_names:
                raise PackageError("archive_contents_incomplete")
            if ".git/config" not in names:
                raise PackageError("archive_contents_incomplete")
            with tempfile.TemporaryDirectory(prefix="wb-stock-sync-package-audit-") as temp_dir:
                archive.extractall(temp_dir)
                audit(Path(temp_dir))
        return size, hashlib.sha256(destination.read_bytes()).hexdigest()
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="external destination ending in .zip")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    arguments = parser.parse_args(argv)
    try:
        size, digest = build_archive(arguments.root, arguments.destination)
    except PackageError as error:
        print(f"Сборка остановлена: {error}", file=sys.stderr)
        return 2
    except OSError:
        print("Сборка остановлена: ошибка файловой системы", file=sys.stderr)
        return 2
    print(f"ZIP подготовлен: {size} байт; SHA-256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
