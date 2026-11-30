"""Crash-safe file writes: write to a unique temp file, flush it to disk, then swap it in.
A quit or crash mid-write leaves the old file intact instead of a half-written one."""

import os
import threading
from pathlib import Path


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")   # unique: two threads can't collide
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
