"""Handle-bound ownership for temporary probe filesystem objects.

No VHDX/disk operations. The creation caller supplies the ownership receipt;
retaining its handle prevents file-ID reuse. Deletion never uses a pathname API.
"""

from __future__ import annotations

import ctypes as C
import os
import re
from contextlib import contextmanager
from ctypes import wintypes as W
from dataclasses import dataclass
from pathlib import Path


from usb_array_manager.services.application_logging import logged_operation, log_event

class FileOwnershipError(OSError):
    """The exact created object cannot be proven or safely deleted."""


class _FileInfo(C.Structure):
    _fields_ = [
        ("attributes", W.DWORD),
        ("created", W.FILETIME),
        ("accessed", W.FILETIME),
        ("written", W.FILETIME),
        ("volume", W.DWORD),
        ("size_high", W.DWORD),
        ("size_low", W.DWORD),
        ("links", W.DWORD),
        ("index_high", W.DWORD),
        ("index_low", W.DWORD),
    ]


class _FileIdInfo(C.Structure):
    _fields_ = [("volume", C.c_uint64), ("identifier", C.c_ubyte * 16)]


class _Disposition(C.Structure):
    _fields_ = [("delete", C.c_ubyte)]  # FILE_DISPOSITION_INFO uses BOOLEAN.


@dataclass(frozen=True, slots=True)
class FileIdentity:
    canonical_path: str
    volume: int
    file_id: bytes
    legacy_volume: int
    legacy_index: int
    created: int


class OwnedTemporaryFile:
    """A creation-time anchor, not permission to delete whatever has its name."""

    @logged_operation
    def __init__(self, path: Path) -> None:
        if os.name != "nt":
            raise FileOwnershipError("Windows-native file identity is unavailable")
        self.path = path
        self._handle = None
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self._bind()
        # Read attributes only; share all access needed by DiskPart/the VHDX
        # driver. Retain this handle even if the name is removed or replaced.
        handle = self._open(path, deleting=False)
        try:
            self.identity = self._identity(handle)
        except BaseException:
            self.kernel.CloseHandle(handle)
            raise
        self._handle = handle
        log_event("Temporary file ownership", f"Creation receipt: {self.identity!r}")

    @classmethod
    @logged_operation
    def from_created_handle(cls, path: Path, handle) -> OwnedTemporaryFile:
        """Capture a receipt while the caller's successful CREATE_NEW pins it.

        The caller must keep its exclusive creation handle open through this
        call. The metadata anchor can then survive closure of that I/O handle
        without retaining its exclusive data-access sharing claims.
        """
        owner = cls(path)
        try:
            owner.verify_handle(handle)
        except BaseException:
            owner.close()
            raise
        return owner

    def verify_handle(self, handle) -> None:
        """Prove an actual I/O handle before use, while it excludes replacement.

        Callers retain their non-delete-sharing I/O handle throughout the phase;
        this proof never authorizes a subsequent unverified pathname reopen.
        """
        if self._handle is None:
            raise FileOwnershipError("Original creation handle is unavailable")
        original = self._identity(self._handle)
        current = self._identity(handle)
        if original != self.identity or current != self.identity:
            raise FileOwnershipError(
                f"I/O identity changed; expected={self.identity!r}; "
                f"original_now={original!r}; handle_now={current!r}"
            )

    def _bind(self) -> None:
        signatures = {
            "CreateFileW": (
                [W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE],
                W.HANDLE,
            ),
            "GetFileInformationByHandle": ([W.HANDLE, C.POINTER(_FileInfo)], W.BOOL),
            "GetFileInformationByHandleEx": (
                [W.HANDLE, C.c_int, W.LPVOID, W.DWORD],
                W.BOOL,
            ),
            "GetFinalPathNameByHandleW": (
                [W.HANDLE, W.LPWSTR, W.DWORD, W.DWORD],
                W.DWORD,
            ),
            "SetFileInformationByHandle": (
                [W.HANDLE, C.c_int, W.LPVOID, W.DWORD],
                W.BOOL,
            ),
            "CloseHandle": ([W.HANDLE], W.BOOL),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = arguments, result

    def _open(self, path: Path, *, deleting: bool, prevent_rename: bool = False):
        handle = self.kernel.CreateFileW(
            str(path),
            0x80 | (0x10000 if deleting else 0) | (0x1 if prevent_rename else 0),
            3 if deleting or prevent_rename else 7,
            None,
            3,
            0x00200000,
            None,
        )  # READ_ATTRIBUTES [+ DELETE / READ_DATA], OPEN_EXISTING, OPEN_REPARSE_POINT
        if handle in (None, C.c_void_p(-1).value):
            raise FileOwnershipError(
                f"Cannot open exact cleanup object {path}: {C.WinError(C.get_last_error())}"
            )
        return handle

    def _identity(self, handle) -> FileIdentity:
        info, extended = _FileInfo(), _FileIdInfo()
        if not self.kernel.GetFileInformationByHandle(handle, C.byref(info)):
            raise FileOwnershipError(
                f"File identity lookup failed: {C.WinError(C.get_last_error())}"
            )
        # Never follow a leaf reparse point, adopt a directory, or remove a
        # hard link whose ownership is ambiguous. No weaker identity fallback.
        if info.attributes & 0x410 or info.links != 1:
            raise FileOwnershipError(
                "Cleanup object is redirected, hard-linked or not a regular file"
            )
        if not self.kernel.GetFileInformationByHandleEx(
            handle, 18, C.byref(extended), C.sizeof(extended)
        ):
            raise FileOwnershipError(
                f"128-bit file identity unavailable: {C.WinError(C.get_last_error())}"
            )
        identifier = bytes(extended.identifier)
        index = (info.index_high << 32) | info.index_low
        if not any(identifier) or not index:
            raise FileOwnershipError("Missing native cleanup file identifier")
        if (extended.volume & 0xFFFFFFFF) != info.volume or int.from_bytes(
            identifier[:8], "little"
        ) != index:
            raise FileOwnershipError("Conflicting native file identity evidence")
        final = C.create_unicode_buffer(32768)
        length = self.kernel.GetFinalPathNameByHandleW(handle, final, len(final), 1)
        if (
            not length
            or length >= len(final)
            or not re.match(r"^\\\\\?\\Volume\{[0-9a-fA-F-]{36}\}\\", final.value)
        ):
            raise FileOwnershipError(
                "Authoritative Volume GUID file path is unavailable"
            )
        return FileIdentity(
            final.value.casefold(),
            extended.volume,
            identifier,
            info.volume,
            index,
            (info.created.dwHighDateTime << 32) | info.created.dwLowDateTime,
        )

    @contextmanager
    def guard(self):
        """Prove and pin the original pathname for an attach/detach dispatch.

        READ_DATA makes Windows enforce delete-sharing exclusion; a metadata-only
        handle does not prevent leaf rename. No DELETE access is requested, so an
        attached driver's handle need only share read access. Release this guard
        before delete(), which obtains its own verified deletion handle. The
        creation anchor remains retained here.
        """
        if self._handle is None:
            raise FileOwnershipError("Original creation handle is unavailable")
        candidate = self._open(self.path, deleting=False, prevent_rename=True)
        try:
            original = self._identity(self._handle)
            current = self._identity(candidate)
            if original != self.identity or current != self.identity:
                raise FileOwnershipError(
                    f"Lifecycle identity changed; expected={self.identity!r}; "
                    f"original_now={original!r}; path_now={current!r}"
                )
            yield
        finally:
            if not self.kernel.CloseHandle(candidate):
                raise FileOwnershipError("Lifecycle guard could not be closed")

    @logged_operation
    def delete(self) -> None:
        log_event("Temporary file ownership", f"Deletion requested; expected identity: {getattr(self, 'identity', None)!r}")
        if self._handle is None:
            raise FileOwnershipError(
                "Original creation handle is unavailable; cleanup unproven"
            )
        candidate = None
        try:
            # This OPEN_EXISTING handle denies delete sharing, preventing a
            # rename/replacement between the final proof and disposition call.
            original = self._identity(self._handle)
            if original != self.identity:
                raise FileOwnershipError(
                    f"Original object changed or moved; expected={self.identity!r}; original_now={original!r}"
                )
            candidate = self._open(self.path, deleting=True)
            current = self._identity(candidate)
            if original != self.identity or current != self.identity:
                raise FileOwnershipError(
                    f"Cleanup identity changed; expected={self.identity!r}; "
                    f"original_now={original!r}; path_now={current!r}"
                )
            disposition = _Disposition(1)
            if not self.kernel.SetFileInformationByHandle(
                candidate, 4, C.byref(disposition), C.sizeof(disposition)
            ):
                raise FileOwnershipError(
                    f"Exact-object deletion failed: {C.WinError(C.get_last_error())}"
                )
        finally:
            # Keep the deletion handle until the original anchor is closed;
            # classic FileDispositionInfo removes the name on the last close.
            try:
                self.close()
            finally:
                if candidate is not None and not self.kernel.CloseHandle(candidate):
                    raise FileOwnershipError(
                        "Deletion handle could not be closed; cleanup incomplete"
                    )

    def close(self) -> None:
        if self._handle is not None:
            handle, self._handle = self._handle, None
            if not self.kernel.CloseHandle(handle):
                raise FileOwnershipError(
                    "Original ownership handle could not be closed"
                )

    def __del__(self):
        # Last-resort handle release only; never delete during garbage collection.
        if getattr(self, "_handle", None) is not None:
            self.kernel.CloseHandle(self._handle)
            self._handle = None
