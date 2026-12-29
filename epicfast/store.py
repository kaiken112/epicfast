"""On-disk side: preallocated files, positional writes, SHA-1 verification.

Chunks can arrive in any order, so every part is written at its final offset the
moment its chunk is decoded. No staging copy, no single sequential writer.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from typing import Optional

_O_BINARY = getattr(os, "O_BINARY", 0)
_HAS_PWRITE = hasattr(os, "pwrite")


class _Handle:
    __slots__ = ("fd", "lock")

    def __init__(self, fd: int):
        self.fd = fd
        self.lock = threading.Lock()


class FileStore:
    def __init__(self, root: str, max_open: int = 256):
        self.root = root
        self.max_open = max_open
        self._handles: "OrderedDict[str, _Handle]" = OrderedDict()
        self._mutex = threading.Lock()
        self._prepared: set = set()
        self._prep_locks: dict = {}

    # -- paths -----------------------------------------------------------
    def path(self, name: str) -> str:
        full = os.path.normpath(os.path.join(os.path.abspath(self.root), name))
        root = os.path.normpath(os.path.abspath(self.root))
        if os.path.commonpath([root, full]) != root:
            raise ValueError(f"refusing to write outside install dir: {name}")
        if os.name == "nt" and not full.startswith("\\\\?\\"):
            full = "\\\\?\\" + full        # extended-length path: games often exceed 260 chars
        return full

    # -- lifecycle -------------------------------------------------------
    def prepare(self, name: str, size: int, keep_existing: bool = False) -> None:
        """Create the file at its final size (sparse/lazily zero-filled)."""
        full = self.path(name)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | _O_BINARY
        fd = os.open(full, flags, 0o644)
        try:
            if not keep_existing or os.fstat(fd).st_size != size:
                os.ftruncate(fd, size)
        finally:
            os.close(fd)

    def ensure(self, name: str, size: int) -> None:
        """Create/size the file exactly once, on first use (so huge builds start downloading at once)."""
        if name in self._prepared:
            return
        with self._mutex:
            lk = self._prep_locks.setdefault(name, threading.Lock())
        with lk:
            if name in self._prepared:
                return
            self.prepare(name, size, keep_existing=True)
            self._prepared.add(name)

    def _open(self, name: str) -> _Handle:
        with self._mutex:
            h = self._handles.get(name)
            if h is not None:
                self._handles.move_to_end(name)
                return h
            while len(self._handles) >= self.max_open:
                for k, old in self._handles.items():  # evict least-recently-used idle handle
                    if old.lock.acquire(blocking=False):
                        try:
                            os.close(old.fd)
                        finally:
                            old.lock.release()
                        del self._handles[k]
                        break
                else:
                    break  # everything busy; allow temporary overshoot
            fd = os.open(self.path(name), os.O_RDWR | _O_BINARY)
            h = _Handle(fd)
            self._handles[name] = h
            return h

    def write(self, name: str, offset: int, data) -> None:
        h = self._open(name)
        mv = memoryview(data)
        with h.lock:
            if _HAS_PWRITE:
                done = 0
                while done < len(mv):
                    done += os.pwrite(h.fd, mv[done:], offset + done)
            else:  # Windows: seek + write under the per-file lock
                os.lseek(h.fd, offset, os.SEEK_SET)
                done = 0
                while done < len(mv):
                    done += os.write(h.fd, mv[done:])

    def close(self, name: str) -> None:
        with self._mutex:
            h = self._handles.pop(name, None)
            self._prep_locks.pop(name, None)
        if h is not None:
            with h.lock:
                os.close(h.fd)

    def close_all(self) -> None:
        with self._mutex:
            items = list(self._handles.items())
            self._handles.clear()
        for _, h in items:
            with h.lock:
                os.close(h.fd)

    def remove_files(self, names) -> int:
        """Delete files (never directories, never outside the install dir). Returns how many went."""
        removed = 0
        for name in names:
            try:
                p = self.path(name)
            except ValueError:
                continue
            try:
                os.remove(p)
                removed += 1
            except OSError:
                pass
        return removed

    # -- verification ----------------------------------------------------
    def sha1(self, name: str, bufsize: int = 4 * 1024 * 1024) -> Optional[bytes]:
        try:
            h = hashlib.sha1()
            with open(self.path(name), "rb", buffering=0) as f:
                buf = bytearray(bufsize)
                mv = memoryview(buf)
                while True:
                    n = f.readinto(buf)
                    if not n:
                        break
                    h.update(mv[:n])
            return h.digest()
        except FileNotFoundError:
            return None

    def matches(self, name: str, size: int, sha1: bytes) -> bool:
        """True if the file already exists with the right size and hash."""
        try:
            if os.path.getsize(self.path(name)) != size:
                return False
        except OSError:
            return False
        return bool(sha1) and self.sha1(name) == sha1
