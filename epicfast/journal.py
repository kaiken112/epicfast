"""Resume journal: remembers which chunks are fully written, keyed to the plan."""

from __future__ import annotations

import hashlib
import os
from typing import Optional, Set

from .plan import Plan


def plan_fingerprint(plan: Plan) -> str:
    h = hashlib.sha1()
    for f in plan.files:
        h.update(f"{f.name}\0{f.size}\0{f.sha1.hex()}\0{sum(p.keep for p in f.parts)}\0{sum(bool(p.src_file) for p in f.parts)}\0{int(f.staged)}\n".encode())
    for g in sorted(plan.chunks):
        h.update(f"{g:032x}\n".encode())
    return h.hexdigest()


class Journal:
    def __init__(self, directory: str, plan: Plan):
        self.dir = os.path.join(directory, ".epicfast")
        self.path = os.path.join(self.dir, "journal")
        self.fingerprint = plan_fingerprint(plan)
        self._fh: Optional[object] = None

    def load(self) -> Set[int]:
        done: Set[int] = set()
        try:
            with open(self.path, "r") as f:
                header = f.readline().strip()
                if header != f"# {self.fingerprint}":
                    return set()               # different build/plan: start over
                for line in f:
                    line = line.strip()
                    if len(line) == 32:        # ignore a torn final line
                        done.add(int(line, 16))
        except (FileNotFoundError, ValueError):
            return set()
        return done

    def open(self, resume_from: Set[int]) -> None:
        os.makedirs(self.dir, exist_ok=True)
        if resume_from:
            self._fh = open(self.path, "a")
        else:
            self._fh = open(self.path, "w")
            self._fh.write(f"# {self.fingerprint}\n")
            self._fh.flush()

    def add(self, guid: int) -> None:
        if self._fh:
            self._fh.write(f"{guid:032x}\n")

    def flush(self) -> None:
        if self._fh:
            self._fh.flush()

    def close(self, remove: bool = False) -> None:
        if self._fh:
            self._fh.flush()
            self._fh.close()
            self._fh = None
        if remove:
            try:
                os.remove(self.path)
                os.rmdir(self.dir)
            except OSError:
                pass
