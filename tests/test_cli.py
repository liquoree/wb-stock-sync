import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from wb_stock_sync.cli import main


def invoke(env: dict[str, str], args: list[str] | None = None) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    code = main([] if args is None else args, env=env, stdout=output, stderr=errors)
    return code, output.getvalue(), errors.getvalue()


def test_default_config_is_honest_and_offline() -> None:
    code, output, errors = invoke({})
    assert code == 0 and not errors
    assert json.loads(output) == {
        "status": "configuration_ok",
        "dry_run": True,
        "mode": "once",
        "network_enabled": False,
        "synchronization_implemented": False,
    }


@pytest.mark.parametrize(
    "args",
    [["--token", "fixture-secret"], ["--mode", "fixture-secret"], ["--help", "fixture-secret"]],
)
def test_bad_arguments_are_not_echoed(args: list[str]) -> None:
    code, output, errors = invoke({}, args)
    assert code == 3 and not output and "fixture-secret" not in errors


def test_config_errors_and_unknown_exceptions_are_safe() -> None:
    code, _, errors = invoke({"MODE": "fixture-secret", "WB_TOKEN": "fixture-secret"})
    assert code == 3 and "fixture-secret" not in errors
    with patch("wb_stock_sync.cli.Settings.from_env", side_effect=RuntimeError("fixture-secret")):
        code, _, errors = invoke({"WB_TOKEN": "fixture-secret"})
    assert code == 4 and "fixture-secret" not in errors and "Traceback" not in errors


def test_live_mode_is_not_accidentally_implemented() -> None:
    code, output, errors = invoke(
        {"DRY_RUN": "false", "WB_TOKEN": "fixture-secret", "WB_WAREHOUSE_ID": "7"}
    )
    assert code == 3 and not output and "пока не реализован" in errors
    assert "fixture-secret" not in errors


def test_help_and_mode() -> None:
    assert invoke({}, ["--help"])[0] == 0
    assert json.loads(invoke({}, ["--mode", "periodic"])[1])["mode"] == "periodic"


def test_module_and_legacy_entry_point_do_not_read_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Только искусственный .env в pytest tmpdir; пользовательский файл не открывается.
    (tmp_path / ".env").write_text("DRY_RUN=false\nMODE=invalid\n", encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    # Имена берём из публичного шаблона, не читаем пользовательский .env.
    config_keys = {
        line.partition("=")[0]
        for line in (root / ".env.example").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    }
    monkeypatch.setenv("LOG_LEVEL", "fixture-invalid")
    monkeypatch.setenv("MAX_CONCURRENCY", "fixture-invalid")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("WB_") and key not in config_keys
    }
    env.update(
        {
            "DRY_RUN": "true",
            "MODE": "once",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": str(root / "tests" / "subprocess_guard"),
        }
    )
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import socket; "
            "assert socket.getaddrinfo.__module__ == 'sitecustomize'; "
            "socket.getaddrinfo('example.invalid', 443)",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert probe.returncode != 0 and "subprocess-network-disabled" in probe.stderr
    console = Path(sys.executable).with_name(
        "wb-stock-sync.exe" if os.name == "nt" else "wb-stock-sync"
    )
    assert console.is_file(), "Документированная console-команда должна быть установлена"
    for command in (
        [sys.executable, "-m", "wb_stock_sync"],
        [sys.executable, str(root / "main.py")],
        [str(console)],
    ):
        result = subprocess.run(
            command,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        assert result.returncode == 0
        assert json.loads(result.stdout)["network_enabled"] is False
        assert not result.stderr
