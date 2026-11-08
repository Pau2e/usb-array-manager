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
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from usb_array_manager.services.application_logging import log_event, safety_event


_observed_files = ContextVar("observed_state_files", default=None)


@contextmanager
def observe_state_files():
    """Observe each atomically replaced PC document once without creating writer locks.

    Ordinary writers take their existing locks. Each observed file is a snapshot,
    not a transaction across different state files.
    """
    token = _observed_files.set({})
    try:
        yield
    finally:
        _observed_files.reset(token)


class StateError(OSError):
    """State or writer ownership is unproven; reload/review before retrying."""


def open_state_observation(path: Path):
    """Read a PC metadata file while allowing its normal atomic replacement."""
    if os.name != "nt":
        return path.open("rb")
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # GENERIC_READ, share read/write/delete, OPEN_EXISTING. This opens only
    # application metadata, never the actual VHDX backing file.
    handle = kernel.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, "rb")


class ProcessFileLock:
    """Windows exclusive-sharing handle, released by the OS on process exit."""

    def __init__(self, path: Path, *, timeout: float = 2.0, existing_only: bool = False):
        self.path = path.resolve()
        self.timeout = timeout
        self.existing_only = existing_only
        self._handle = None

    def __enter__(self):
        if not self.existing_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            if self.existing_only:
                return self  # StateFile writes are Windows-only.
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
            # Observers join the same lock using OPEN_EXISTING. An older PC
            # document can predate the lock; observing it never creates one.
            handle = kernel.CreateFileW(
                str(self.path), 0x80000000 if self.existing_only else 0xC0000000,
                0, None, 3 if self.existing_only else 4, 0x80, None,
            )
            if handle not in (None, ctypes.c_void_p(-1).value):
                self._kernel, self._handle = kernel, handle
                return self
            error = ctypes.get_last_error()
            if self.existing_only and error in (2, 3):
                return self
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
        observed = _observed_files.get()
        if observed is None:
            with ProcessFileLock(self.lock_path):
                raw = self._bytes()
        else:
            if self.path not in observed:
                try:
                    with ProcessFileLock(self.lock_path, existing_only=True), open_state_observation(self.path) as stream:
                        observed[self.path] = stream.read()
                except FileNotFoundError:
                    observed[self.path] = None
            raw = observed[self.path]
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
        if _observed_files.get() is not None:
            raise StateError("Cannot commit application metadata during a read-only observation.")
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
            observed = _revision(self._bytes())
            if observed != expected:
                safety_event(
                    "state_revision_conflict", precondition="compare_before_commit", result="blocked",
                    details={"file": self.path.name, "expected": expected, "observed": observed},
                )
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
                observed = _revision(self._bytes())
                if observed != expected:
                    safety_event(
                        "state_revision_conflict", precondition="compare_before_replace", result="blocked",
                        details={"file": self.path.name, "expected": expected, "observed": observed},
                    )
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
