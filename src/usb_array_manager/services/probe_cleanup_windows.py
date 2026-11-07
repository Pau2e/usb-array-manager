"""Read-only lookup of a recorded artifact by native file ID, never by pathname."""

import ctypes as C
import os
import re
from ctypes import wintypes as W


class _FileIdInfo(C.Structure):
    _fields_ = [("volume", C.c_uint64), ("file_id", C.c_ubyte * 16)]


class _Identifier(C.Union):
    _fields_ = [("alignment", C.c_int64), ("file_id", C.c_ubyte * 16)]


class _Descriptor(C.Structure):
    _fields_ = [("size", W.DWORD), ("kind", C.c_int), ("identifier", _Identifier)]


def ntfs_record_absent(file_id: bytes, output: bytes, record_size: int) -> bool:
    """Validate the documented downward, in-use NTFS file record result.

    A lower ordinal or changed sequence at the same ordinal proves that the
    original full NTFS ID no longer names an in-use record. An unsuccessful
    OpenFileById or a missing pathname is never sufficient for this proof.
    """
    if len(file_id) != 16 or any(file_id[8:]) or len(output) < 12 + record_size:
        raise OSError("Incomplete NTFS file record identity proof")
    requested = int.from_bytes(file_id[:8], "little")
    returned = int.from_bytes(output[:8], "little")
    length = int.from_bytes(output[8:12], "little")
    record = output[12 : 12 + record_size]
    mask = (1 << 48) - 1
    sequence = int.from_bytes(record[16:18], "little")
    if (
        record_size < 512
        or record_size > 65536
        or length != record_size
        or record[:4] != b"FILE"
        or not int.from_bytes(record[22:24], "little") & 1
        or not requested >> 48
        or not sequence
        or returned >> 48 not in (0, sequence)
        or (returned & mask) > (requested & mask)
    ):
        raise OSError("Conflicting NTFS in-use file record evidence")
    # FSCTL_GET_NTFS_FILE_RECORD can return only the MFT ordinal in its
    # outer reference. The FILE header carries the sequence number; zero in
    # the outer reference must not fabricate a different file identity.
    # Any supplied nonzero outer sequence still has to agree with the header.
    # https://learn.microsoft.com/windows/win32/devnotes/file-record-segment-header
    return (returned & mask) != (requested & mask) or sequence != requested >> 48


class ArtifactAbsenceReader:
    def absent(self, evidence: dict, *, require_ntfs_record: bool = False) -> bool:
        if os.name != "nt":
            raise OSError("Native artifact reconciliation is unavailable")
        match = re.match(
            r"^(\\\\\?\\Volume\{[0-9a-fA-F-]{36}\}\\)",
            evidence.get("canonical_path", ""),
            re.IGNORECASE,
        )
        file_id = bytes.fromhex(evidence.get("file_id", ""))
        if (
            not match
            or len(file_id) != 16
            or not any(file_id)
            or any(file_id[8:])  # NTFS full file reference, never a GUID/object-ID lookup.
            or type(evidence.get("volume")) is not int
        ):
            raise ValueError(
                "Missing strong creation-time file identity; review required"
            )
        if evidence.get("legacy_volume") != evidence[
            "volume"
        ] & 0xFFFFFFFF or evidence.get("legacy_index") != int.from_bytes(
            file_id[:8], "little"
        ):
            raise ValueError("Conflicting persisted native file identity evidence")
        kernel = C.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateFileW": (
                [W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE],
                W.HANDLE,
            ),
            "GetFileInformationByHandleEx": (
                [W.HANDLE, C.c_int, W.LPVOID, W.DWORD],
                W.BOOL,
            ),
            "GetFinalPathNameByHandleW": (
                [W.HANDLE, W.LPWSTR, W.DWORD, W.DWORD],
                W.DWORD,
            ),
            "OpenFileById": (
                [W.HANDLE, C.POINTER(_Descriptor), W.DWORD, W.DWORD, W.LPVOID, W.DWORD],
                W.HANDLE,
            ),
            "GetVolumeInformationByHandleW": (
                [
                    W.HANDLE,
                    W.LPWSTR,
                    W.DWORD,
                    C.POINTER(W.DWORD),
                    C.POINTER(W.DWORD),
                    C.POINTER(W.DWORD),
                    W.LPWSTR,
                    W.DWORD,
                ],
                W.BOOL,
            ),
            "CloseHandle": ([W.HANDLE], W.BOOL),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(kernel, name)
            function.argtypes, function.restype = arguments, result
        root = match[1]
        invalid = (None, C.c_void_p(-1).value)
        volume = kernel.CreateFileW(root, 0x80, 7, None, 3, 0x02200000, None)
        if volume in invalid:
            raise OSError(
                f"Original volume unavailable: {C.WinError(C.get_last_error())}"
            )
        try:

            def prove_volume():
                info, final = _FileIdInfo(), C.create_unicode_buffer(32768)
                if not kernel.GetFileInformationByHandleEx(
                    volume, 18, C.byref(info), C.sizeof(info)
                ):
                    raise OSError("Original volume identity unavailable")
                length = kernel.GetFinalPathNameByHandleW(volume, final, len(final), 1)
                if (
                    not length
                    or length >= len(final)
                    or final.value.casefold() != root.casefold()
                    or info.volume != evidence["volume"]
                ):
                    raise OSError(
                        "Original volume identity changed; absence is unproven"
                    )
                serial, maximum, flags, filesystem = (
                    W.DWORD(),
                    W.DWORD(),
                    W.DWORD(),
                    C.create_unicode_buffer(32),
                )
                if not kernel.GetVolumeInformationByHandleW(
                    volume,
                    None,
                    0,
                    C.byref(serial),
                    C.byref(maximum),
                    C.byref(flags),
                    filesystem,
                    len(filesystem),
                ):
                    raise OSError("Filesystem identity capabilities unavailable")
                # NTFS keeps its file ID until deletion. FAT IDs can move during
                # defragmentation: absence of an old FAT ID is insufficient.
                if filesystem.value != "NTFS" or not flags.value & 0x01000000:
                    raise OSError(
                        "Stable file-ID absence proof requires NTFS with open-by-ID support"
                    )

            prove_volume()
            descriptor = _Descriptor()
            descriptor.size, descriptor.kind = C.sizeof(descriptor), 2
            descriptor.identifier.file_id[:] = file_id
            handle = kernel.OpenFileById(
                volume, C.byref(descriptor), 0x80, 7, None, 0x02200000
            )
            if handle not in invalid:
                kernel.CloseHandle(handle)
                return False  # Includes renamed files and reused IDs: keep blocked.
            error = C.get_last_error()
            if error not in (2, 87):
                raise OSError(f"File-ID absence cannot be proven: {C.WinError(error)}")
            if (require_ntfs_record or error == 87) and not self._ntfs_absent(kernel, root, evidence, file_id):
                raise OSError("The original NTFS file record is still in use")
            prove_volume()
            return True
        finally:
            kernel.CloseHandle(volume)

    def _ntfs_absent(self, kernel, root, evidence, file_id):
        # Windows can return ERROR_INVALID_PARAMETER for a deleted NTFS ID.
        # Independently query the in-use record through READ-ONLY FSCTLs; that
        # error alone is not accepted. No filesystem repair or mutation API.
        if any(file_id[8:]):
            raise OSError("Original ID is not a full NTFS file reference")
        kernel.DeviceIoControl.argtypes = [
            W.HANDLE,
            W.DWORD,
            W.LPVOID,
            W.DWORD,
            W.LPVOID,
            W.DWORD,
            C.POINTER(W.DWORD),
            W.LPVOID,
        ]
        kernel.DeviceIoControl.restype = W.BOOL
        handle = kernel.CreateFileW(root.rstrip("\\"), 0x80000000, 7, None, 3, 0, None)
        if handle in (None, C.c_void_p(-1).value):
            raise OSError(
                "Read-only NTFS volume access unavailable; cleanup remains blocked"
            )
        try:
            returned, data = W.DWORD(), C.create_string_buffer(96)
            if (
                not kernel.DeviceIoControl(
                    handle,
                    0x00090064,
                    None,
                    0,
                    data,
                    len(data),
                    C.byref(returned),
                    None,
                )
                or returned.value < 96
            ):
                raise OSError("NTFS volume metadata is unavailable")
            if int.from_bytes(data.raw[:8], "little") != evidence["volume"]:
                raise OSError("NTFS volume serial conflicts with original identity")
            size = int.from_bytes(data.raw[48:52], "little")
            if not 512 <= size <= 65536:
                raise OSError("Invalid NTFS file record size")
            request = C.c_uint64(int.from_bytes(file_id[:8], "little"))
            output = C.create_string_buffer(16 + size)
            if not kernel.DeviceIoControl(
                handle,
                0x00090068,
                C.byref(request),
                C.sizeof(request),
                output,
                len(output),
                C.byref(returned),
                None,
            ):
                raise OSError("NTFS original file record could not be queried")
            return ntfs_record_absent(file_id, output.raw[: returned.value], size)
        finally:
            kernel.CloseHandle(handle)
