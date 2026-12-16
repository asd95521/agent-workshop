"""Unit tests for agent_workshop.core.locking."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, call, patch

from agent_workshop.core import locking
from agent_workshop.core.locking import FileLock, FileLockError, FileLockTimeout, atomic_write_text


class LockingTests(unittest.TestCase):
    def test_acquire_release_and_reacquire(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_file = Path(tmp) / "locks" / "sync.lock"
            lock = FileLock(lock_file, timeout=1.0, poll_interval=0.01)
            with lock:
                self.assertTrue(lock_file.exists())
                with self.assertRaises(FileLockError):
                    lock.acquire()

            with FileLock(lock_file, timeout=1.0, poll_interval=0.01):
                pass

    def test_concurrent_thread_contention_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_file = Path(tmp) / "state.lock"
            entered = threading.Event()
            release_flag = threading.Event()
            errors: list[BaseException] = []

            def holder() -> None:
                with FileLock(lock_file, timeout=2.0, poll_interval=0.01):
                    entered.set()
                    release_flag.wait(timeout=2.0)

            t = threading.Thread(target=holder)
            t.start()
            try:
                self.assertTrue(entered.wait(timeout=2.0))
                try:
                    with FileLock(lock_file, timeout=0.12, poll_interval=0.02):
                        pass
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
            finally:
                release_flag.set()
                t.join(timeout=2.0)

            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], FileLockTimeout)

    def test_cross_process_contention_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_file = Path(tmp) / "cross.lock"
            src_dir = str(Path(__file__).resolve().parents[2] / "src")
            script = "\n".join(
                [
                    "import sys",
                    f"sys.path.insert(0, {src_dir!r})",
                    "from agent_workshop.core.locking import FileLock, FileLockTimeout",
                    f"lock = FileLock({str(lock_file)!r}, timeout=0.12, poll_interval=0.02)",
                    "try:",
                    "    lock.acquire()",
                    "    sys.exit(1)",
                    "except FileLockTimeout:",
                    "    sys.exit(0)",
                ]
            )
            with FileLock(lock_file, timeout=2.0, poll_interval=0.01):
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=10,
                )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_atomic_write_text_utf8_and_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "note.md"
            atomic_write_text(target, "第一行\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "第一行\n")

            atomic_write_text(target, "第二行\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "第二行\n")

    def test_atomic_write_retries_transient_windows_errors(self) -> None:
        denied = PermissionError("access denied")
        denied.winerror = 5
        busy = PermissionError("sharing violation")
        busy.winerror = 32
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(locking, "os", wraps=os) as win_os,
            patch.object(locking.time, "sleep") as sleep,
        ):
            target = Path(tmp) / "note.md"
            win_os.name = "nt"
            win_os.replace.side_effect = [denied, busy, DEFAULT]
            atomic_write_text(target, "updated")
            self.assertEqual(target.read_text(encoding="utf-8"), "updated")
            self.assertEqual(win_os.replace.call_count, 3)
            self.assertEqual(sleep.call_args_list, [call(0.05), call(0.1)])
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_atomic_write_exhausts_windows_retries_and_removes_temp_file(self) -> None:
        busy = PermissionError("sharing violation")
        busy.winerror = 32
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(locking, "os", wraps=os) as win_os,
            patch.object(locking.time, "sleep") as sleep,
        ):
            target = Path(tmp) / "note.md"
            target.write_text("original", encoding="utf-8")
            win_os.name = "nt"
            win_os.replace.side_effect = busy
            with self.assertRaises(PermissionError) as raised:
                atomic_write_text(target, "updated")
            self.assertIs(raised.exception, busy)
            self.assertEqual(win_os.replace.call_count, 6)
            self.assertEqual(sleep.call_count, 5)
            self.assertEqual(target.read_text(encoding="utf-8"), "original")
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_atomic_write_does_not_retry_other_failures(self) -> None:
        for platform, error, code in (
            ("posix", PermissionError(), 5),
            ("nt", PermissionError(), 206),
            ("nt", OSError(), 32),
        ):
            error.winerror = code
            with (
                self.subTest(platform=platform, error=type(error), code=code),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(locking, "os", wraps=os) as mock_os,
                patch.object(locking.time, "sleep") as sleep,
            ):
                mock_os.name = platform
                mock_os.replace.side_effect = error
                with self.assertRaises(OSError) as raised:
                    atomic_write_text(Path(tmp) / "note.md", "updated")
                self.assertIs(raised.exception, error)
                mock_os.replace.assert_called_once()
                sleep.assert_not_called()
                self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
