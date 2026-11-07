"""Process-safe PC metadata: revision-bound snapshots and atomic commits.

These locks protect application JSON only, never USB/VHDX handles. A snapshot
keeps its own revision: a later status read cannot authorize an older object.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from usb_array_manager.services.application_logging import log_event


class StateError(OSError):
    """State or writer ownership is unproven; reload/review before retrying."""


class ProcessFileLock:
    """Windows exclusive-sharing handle, released by the OS on process exit."""

    def __init__(self, path: Path, *, timeout: float = 2.0):
        self.path = path.resolve()
        self.timeout = timeout
        self._handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            raise StateError(
                "Windows process-lock support is required for state writes."
            )
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        deadline = time.monotonic() + self.timeout
        while True:
            # No sharing, OPEN_ALWAYS. An existing file is not an ownership token.
            handle = kernel.CreateFileW(
                str(self.path), 0xC0000000, 0, None, 4, 0x80, None
            )
            if handle not in (None, ctypes.c_void_p(-1).value):
                self._kernel, self._handle = kernel, handle
                return self
            error = ctypes.get_last_error()
            if error not in (32, 33) or time.monotonic() >= deadline:
                raise StateError(
                    f"State writer lock unavailable ({error}): {self.path}"
                )
            time.sleep(0.01)

    def __exit__(self, *_):
        if self._handle is not None:
            handle, self._handle = self._handle, None
            if not self._kernel.CloseHandle(handle):
                raise StateError("Could not release state writer lock.")


def _revision(raw: bytes | None) -> str | None:
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


class StateSnapshot(dict):
    def __init__(self, values, *, path, revision, root=None, projected=False):
        super().__init__(values)
        self._path = path
        self._revision = revision
        self._root = dict(values) if root is None else root
        self._projected = projected

    def project(self, values, *, root=None):
        """Keep a root revision while a store exposes parsed slots/results."""
        return StateSnapshot(
            values,
            path=self._path,
            revision=self._revision,
            root=self._root if root is None else root,
            projected=True,
        )


class StateFile:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.lock_path = self.path.with_name(self.path.name + ".commit.lock")

    def _bytes(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def read(self, default: dict) -> StateSnapshot:
        with ProcessFileLock(self.lock_path):
            raw = self._bytes()
        try:
            value = (
                json.loads(raw.decode("utf-8")) if raw is not None else dict(default)
            )
            if not isinstance(value, dict):
                raise TypeError("JSON state must be an object")
            if "_state_revision" in value and (
                not isinstance(value["_state_revision"], str)
                or not value["_state_revision"]
            ):
                raise ValueError("Invalid state revision")
        except (ValueError, TypeError, UnicodeError) as error:
            raise StateError(
                f"State cannot be trusted: {self.path}: {error}"
            ) from error
        return StateSnapshot(value, path=self.path, revision=_revision(raw))

    def draft(self, data: dict) -> StateSnapshot:
        snapshot = self.read({})
        if snapshot._revision is not None:
            raise StateError("State already exists; load its revision before saving.")
        snapshot.update(data)
        return snapshot

    def commit(self, snapshot: StateSnapshot, data: dict | None = None) -> None:
        if not isinstance(snapshot, StateSnapshot) or snapshot._path != self.path:
            raise StateError(
                "Missing or conflicting state revision; reload before saving."
            )
        expected = snapshot._revision
        log_event("Persistent state", f"Commit requested: {self.path}; expected revision={expected}")
        payload = dict(snapshot if data is None else data)
        # Every commit changes the revision, including logically identical writes.
        # A legacy JSON document acquires this field only when actually updated.
        payload["_state_revision"] = uuid.uuid4().hex
        try:
            encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode(
                "utf-8"
            )
        except (TypeError, ValueError) as error:
            raise StateError(f"State serialization failed: {error}") from error
        with ProcessFileLock(self.lock_path):
            if _revision(self._bytes()) != expected:
                log_event("Persistent state", f"STALE WRITE REJECTED: {self.path}")
                raise StateError(
                    "State revision changed; stale write rejected. Reload and review again."
                )
            staging = self.path.with_name(
                self.path.name + "." + uuid.uuid4().hex + ".tmp"
            )
            created = False
            try:
                with staging.open("xb") as stream:
                    created = True
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                # Also catch changes by non-cooperating editors during staging.
                if _revision(self._bytes()) != expected:
                    log_event("Persistent state", f"STAGING CONFLICT: {self.path}")
                    raise StateError("State changed during staging; commit rejected.")
                os.replace(staging, self.path)
            finally:
                if created:
                    staging.unlink(missing_ok=True)
        snapshot._revision = _revision(encoded)
        log_event("Persistent state", f"Committed atomically: {self.path}; new revision={snapshot._revision}")
        snapshot._root = payload
        if not snapshot._projected:
            snapshot.clear()
            snapshot.update(payload)
