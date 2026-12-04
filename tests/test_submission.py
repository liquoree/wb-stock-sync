import subprocess
import zipfile
from pathlib import Path

import pytest

from scripts import prepare_submission


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def repository(tmp_path: Path, *, source: str = "safe content\n") -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    (root / "README.md").write_text(source, encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "fixture")
    return root


def test_builds_external_zip_with_git_and_valid_crc(tmp_path: Path) -> None:
    root = repository(tmp_path)
    (root / ".env").write_text("leave untouched", encoding="utf-8")
    (root / ".gitignore").write_text(".env\n", encoding="utf-8")
    git(root, "add", ".gitignore")
    git(root, "commit", "-qm", "ignore local env")
    git(root, "branch", "fixture-side-ref")
    dangling = (
        subprocess.run(
            ["git", "-C", str(root), "hash-object", "-w", "--stdin"],
            input=b"dangling object fixture",
            stdout=subprocess.PIPE,
            check=True,
        )
        .stdout.decode("ascii")
        .strip()
    )
    # Keep ignored/untracked local data outside the package.
    destination = tmp_path / "out" / "project.zip"

    size, digest = prepare_submission.build_archive(root, destination)
    second_size, second_digest = prepare_submission.build_archive(
        root, tmp_path / "out" / "project-second.zip"
    )

    assert size == destination.stat().st_size
    assert second_size == size and second_digest == digest
    assert len(digest) == 64
    with zipfile.ZipFile(destination) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert "README.md" in names and ".git/config" in names
        assert ".env" not in names
        assert ".gitignore" in names
        assert not any(name.startswith(".git/logs/") for name in names)
        extract_root = tmp_path / "extracted"
        archive.extractall(extract_root)
    staged_git = extract_root / ".git"
    refs = (
        subprocess.run(
            ["git", "--git-dir", str(staged_git), "for-each-ref", "--format=%(refname)"],
            check=True,
            stdout=subprocess.PIPE,
        )
        .stdout.decode("ascii")
        .splitlines()
    )
    assert "refs/heads/fixture-side-ref" in refs
    assert (
        subprocess.run(["git", "-C", str(root), "cat-file", "-e", dangling], check=False).returncode
        == 0
    )
    assert (
        subprocess.run(
            ["git", "--git-dir", str(staged_git), "cat-file", "-e", dangling], check=False
        ).returncode
        != 0
    )


def test_refuses_dirty_tree_without_creating_archive(tmp_path: Path) -> None:
    root = repository(tmp_path)
    (root / "README.md").write_text("changed", encoding="utf-8")
    destination = tmp_path / "project.zip"

    with pytest.raises(prepare_submission.PackageError, match="working_tree_not_clean"):
        prepare_submission.build_archive(root, destination)
    assert not destination.exists()


def test_refuses_secret_in_reachable_git_history_without_echoing_value(tmp_path: Path) -> None:
    sentinel = "example-secret-value-123456"
    root = repository(tmp_path, source=f'api_key = "{sentinel}"\n')
    (root / "README.md").write_text("clean current version\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "remove fixture")

    with pytest.raises(prepare_submission.PackageError) as error:
        prepare_submission.audit(root)
    assert "secret_detected_in_git_history" in str(error.value)
    assert sentinel not in str(error.value)


def test_refuses_credentials_in_remote_configuration_without_echoing_value(tmp_path: Path) -> None:
    sentinel = "synthetic-password-value"
    root = repository(tmp_path)
    git(root, "remote", "add", "origin", f"https://user:{sentinel}@example.invalid/repo.git")
    with pytest.raises(prepare_submission.PackageError) as error:
        prepare_submission.audit(root)
    assert "credential_in_git_config" == str(error.value)
    assert sentinel not in str(error.value)


def test_refuses_dotenv_path_in_git_history_without_opening_it(tmp_path: Path) -> None:
    root = repository(tmp_path)
    (root / ".env").write_text("unreadable synthetic fixture", encoding="utf-8")
    git(root, "add", "-f", ".env")
    git(root, "commit", "-qm", "fixture env path")

    with pytest.raises(prepare_submission.PackageError, match="env_file_in_git_history"):
        prepare_submission.audit(root)


def test_refuses_session_path_in_git_history_without_reading_session(tmp_path: Path) -> None:
    root = repository(tmp_path)
    sessions = root / "codex-sessions"
    sessions.mkdir()
    (sessions / "rollout-project.jsonl").write_text("not a real session", encoding="utf-8")
    git(root, "add", "codex-sessions/rollout-project.jsonl")
    git(root, "commit", "-qm", "session path fixture")

    with pytest.raises(prepare_submission.PackageError, match="session_path_in_git_history"):
        prepare_submission.audit(root)


def test_refuses_archive_inside_project_and_enforces_size_limit(
    tmp_path: Path, monkeypatch
) -> None:
    root = repository(tmp_path)
    with pytest.raises(prepare_submission.PackageError, match="archive_must_be_outside_repository"):
        prepare_submission.build_archive(root, root / "project.zip")

    monkeypatch.setattr(prepare_submission, "MAX_ARCHIVE_BYTES", 1)
    destination = tmp_path / "project.zip"
    with pytest.raises(prepare_submission.PackageError, match="archive_exceeds_20mb"):
        prepare_submission.build_archive(root, destination)
    assert not destination.exists()


def test_refuses_tracked_runtime_files(tmp_path: Path) -> None:
    root = repository(tmp_path)
    (root / "history.sqlite3").write_bytes(b"not a real database")
    git(root, "add", "history.sqlite3")
    git(root, "commit", "-qm", "runtime fixture")
    with pytest.raises(prepare_submission.PackageError, match="tracked_runtime_or_secret_path"):
        prepare_submission.audit(root)


def test_refuses_git_symlink_mode_without_packaging_external_target(
    tmp_path: Path, monkeypatch
) -> None:
    root = repository(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("external content", encoding="utf-8")
    monkeypatch.setattr(
        prepare_submission,
        "current_tree_files",
        lambda repo: [("external-link", 0o120000, outside)],
    )

    with pytest.raises(prepare_submission.PackageError, match="symlink_in_repository"):
        prepare_submission.audit(root)
