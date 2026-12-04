import subprocess
import sys
from pathlib import Path

import pytest

from wb_stock_sync.adapters.process_lock import AlreadyRunningError, ProcessLock


def test_process_lock_rejects_a_second_owner_and_releases(tmp_path) -> None:
    path = tmp_path / "sync.lock"
    first = ProcessLock(path)
    second = ProcessLock(path)
    first.acquire()
    try:
        with pytest.raises(AlreadyRunningError):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()


def test_process_lock_rejects_another_process(tmp_path) -> None:
    path = tmp_path / "process.lock"
    root = Path(__file__).resolve().parents[1]
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time,sys; from pathlib import Path; "
            "from wb_stock_sync.adapters.process_lock import ProcessLock; "
            "lock=ProcessLock(Path(sys.argv[1])); lock.acquire(); "
            "print('locked', flush=True); time.sleep(20)",
            str(path),
        ],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(AlreadyRunningError):
            ProcessLock(path).acquire()
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_process_lock_does_not_misreport_filesystem_errors(tmp_path) -> None:
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("occupied", encoding="utf-8")
    with pytest.raises(OSError) as error:
        ProcessLock(parent_file / "sync.lock").acquire()
    assert not isinstance(error.value, AlreadyRunningError)
