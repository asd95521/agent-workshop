"""Cross-platform file locking and atomic file writes."""

from __future__ import annotations

import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar


class FileLockError(RuntimeError):
    """Base exception for file locking failures."""


class FileLockTimeout(FileLockError):
    """Raised when a file lock cannot be acquired before timeout."""


class FileLock:
    """Exclusive cross-platform advisory lock (msvcrt on Windows, fcntl on POSIX).

    Combines an intra-process ``threading.Lock`` keyed by resolved path with an
    OS-level non-blocking file lock so concurrent acquisition fails predictably
    both across threads in the same process and across separate processes.
    """

    _registry_guard: ClassVar[threading.Lock] = threading.Lock()
    _thread_locks: ClassVar[dict[Path, threading.Lock]] = {}

    def __init__(
        self,
        lock_path: str | Path,
        *,
        timeout: float = 10.0,
        poll_interval: float = 0.05,
    ) -> None:
        if timeout < 0:
            raise ValueError("timeout must be non-negative.")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive.")
        self.lock_path = Path(lock_path)
        self.timeout = float(timeout)
        self.poll_interval = float(poll_interval)
        self._fd: int | None = None
        self._thread_lock: threading.Lock | None = None

    @classmethod
    def _get_thread_lock(cls, key: Path) -> threading.Lock:
        with cls._registry_guard:
            lock = cls._thread_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                cls._thread_locks[key] = lock
            return lock

    def _try_os_lock(self, fd: int) -> bool:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                return False

    def _unlock_os(self, fd: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)

    def acquire(self) -> None:
        """Acquire the exclusive lock or raise ``FileLockTimeout``."""
        if self._fd is not None:
            raise FileLockError(f"Lock is already held by this instance: {self.lock_path}")

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        resolved = self.lock_path.resolve()
        thread_lock = self._get_thread_lock(resolved)

        deadline = time.monotonic() + self.timeout
        if not thread_lock.acquire(timeout=self.timeout):
            raise FileLockTimeout(
                f"Timed out waiting for in-process lock: {self.lock_path}"
            )

        fd: int | None = None
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
            if os.name == "nt" and os.fstat(fd).st_size == 0:
                os.write(fd, b"\x00")

            while True:
                if self._try_os_lock(fd):
                    self._fd = fd
                    self._thread_lock = thread_lock
                    fd = None
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FileLockTimeout(
                        f"Timed out waiting for file lock: {self.lock_path}"
                    )
                time.sleep(min(self.poll_interval, remaining))
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if self._fd is None:
                thread_lock.release()

    def release(self) -> None:
        """Release the exclusive lock."""
        fd = self._fd
        thread_lock = self._thread_lock
        self._fd = None
        self._thread_lock = None
        try:
            if fd is not None:
                try:
                    self._unlock_os(fd)
                finally:
                    os.close(fd)
        finally:
            if thread_lock is not None:
                thread_lock.release()

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()


def retry_windows_sharing_error(operation: Callable[[], None]) -> None:
    """A concurrent reader can briefly prevent replacement or removal on Windows."""
    for delay in (0.05, 0.1, 0.2, 0.3, 0.5, None):
        try:
            operation()
            return
        except PermissionError as exc:
            if delay is None or os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)


def atomic_write_text(
    path: str | Path,
    content: str,
    *,
    encoding: str = "utf-8",
) -> None:
    """Write text atomically to *path* using a same-directory temp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        retry_windows_sharing_error(lambda: os.replace(tmp_path, target))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
