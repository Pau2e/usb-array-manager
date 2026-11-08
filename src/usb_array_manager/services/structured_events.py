"""Versioned UTF-8 JSON Lines for local diagnostic sessions."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from pathlib import Path


def git_revision() -> str | None:
    """Read HEAD only for a source checkout, never from the launcher's cwd."""
    root = Path(__file__).resolve().parents[3]
    if not (root / ".git").exists():
        return None
    try:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        read = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=2, env=env, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        revision = read.stdout.decode("ascii").strip()
        if read.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
            return revision
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


class EventWriter:
    """One append-only stream per session, split only between complete records."""

    def __init__(self, directory, stem, max_bytes):
        self.directory, self.stem = directory, stem
        self.max_bytes = max_bytes
        self.lock = threading.Lock()
        self.part = self.size = 0
        self.path = self.stream = None
        self._open()

    def _open(self):
        path = self.directory / f"{self.stem}_events_part{self.part + 1:03d}.jsonl"
        new = path.open("xb")
        old, self.stream = self.stream, new
        self.path, self.part, self.size = path, self.part + 1, 0
        if old is not None:
            old.close()

    def write(self, record, *, durable=False):
        # ASCII escaping also preserves any lone Windows surrogate as valid JSON.
        line = (json.dumps(record, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
                + "\n").encode("utf-8")
        with self.lock:
            if self.stream is None:
                return
            if self.size and self.size + len(line) > self.max_bytes:
                self._open()
            if self.stream.write(line) != len(line):
                raise OSError("Incomplete event log write")
            self.stream.flush()
            if durable:
                os.fsync(self.stream.fileno())
            self.size += len(line)

    def close(self):
        with self.lock:
            if self.stream is not None:
                stream, self.stream = self.stream, None
                try:
                    stream.flush()
                    os.fsync(stream.fileno())
                finally:
                    stream.close()
