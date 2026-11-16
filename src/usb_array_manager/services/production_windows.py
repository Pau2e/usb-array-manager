"""Windows production VHDX adapter. No DiskPart, format, partition or delete API.

CreateVirtualDisk(flags=0) creates a new dynamic image. Attachments normally
follow session handles. Explicit deployment can retain an attachment beyond
handle closure. Startup attachment is separate. Provider queries are read only.
"""

from __future__ import annotations

import ctypes as C
import json
import os
import re
import struct
import subprocess
import tempfile
import uuid
from ctypes import wintypes as W
from pathlib import Path

from usb_array_manager.services.application_logging import logged_operation, run_logged, safety_event, log_event

from usb_array_manager.services.production_vhdx import ProductionError, token


class Guid(C.Structure):
    _fields_ = [
        ("data1", W.DWORD),
        ("data2", W.WORD),
        ("data3", W.WORD),
        ("data4", C.c_ubyte * 8),
    ]

    @classmethod
    def parse(cls, value):
        return cls.from_buffer_copy(uuid.UUID(str(value)).bytes_le)


class StorageType(C.Structure):
    _fields_ = [("device_id", W.DWORD), ("vendor", Guid)]


class CreateV2(C.Structure):
    _fields_ = [
        ("unique_id", Guid),
        ("maximum_size", C.c_uint64),
        ("block_size", W.DWORD),
        ("sector_size", W.DWORD),
        ("physical_sector_size", W.DWORD),
        ("parent", W.LPCWSTR),
        ("source", W.LPCWSTR),
        ("open_flags", W.DWORD),
        ("parent_type", StorageType),
        ("source_type", StorageType),
        ("resiliency", Guid),
    ]


class CreateParameters(C.Structure):
    _fields_ = [("version", W.DWORD), ("v2", CreateV2)]


class OpenV2(C.Structure):
    _fields_ = [("info_only", W.BOOL), ("read_only", W.BOOL), ("resiliency", Guid)]


class OpenParameters(C.Structure):
    _fields_ = [("version", W.DWORD), ("v2", OpenV2)]


class AttachParameters(C.Structure):
    _fields_ = [("version", W.DWORD), ("reserved", W.DWORD)]


class FileInfo(C.Structure):
    _fields_ = [
        ("attributes", W.DWORD),
        ("creation", W.FILETIME),
        ("access", W.FILETIME),
        ("write", W.FILETIME),
        ("volume", W.DWORD),
        ("size_high", W.DWORD),
        ("size_low", W.DWORD),
        ("links", W.DWORD),
        ("index_high", W.DWORD),
        ("index_low", W.DWORD),
    ]


def ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def image_path(path):
    if not re.fullmatch(
        r"\\\\\?\\Volume\{[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}\\USBArrayManager\\slot[1-4](?:-[0-9a-f]{32})?\.vhdx",
        str(path),
    ):
        raise ProductionError(
            "Production paths must be exact Volume GUID/USBArrayManager/slotN.vhdx paths."
        )
    return Path(path)


def inspection_script(paths):
    values = ",".join(ps_quote(p) for p in paths)
    return r"""
$ErrorActionPreference='Stop'
function IdentityKey($value) {
    $g=[guid]::Empty
    if([guid]::TryParse(([string]$value).Trim(),[ref]$g)){return $g.ToString().ToUpperInvariant()}
    return ([string]$value).Trim().ToUpperInvariant()
}
$all = @(Get-PhysicalDisk -ErrorAction Stop)
$rows=@(foreach($path in @(__PATHS__)) {
    $image=@(Get-DiskImage -ImagePath $path -ErrorAction Stop)
    if($image.Count -ne 1 -or -not $image[0].Attached) { throw 'Expected exactly one attached image' }
    $disks=@($image[0] | Get-Disk -ErrorAction Stop)
    if($disks.Count -ne 1) { throw 'Image backing disk relationship is ambiguous' }
    $disk=$disks[0]
    [pscustomobject]@{
        requested_path=$path; image_path=[string]$image[0].ImagePath; image_size=$image[0].Size
        device_path=[string]$image[0].DevicePath; attached=$image[0].Attached; image_type=[string]$image[0].StorageType
        disk_number=$disk.Number; disk_size=$disk.Size; disk_unique_id=[string]$disk.UniqueId
        bus_type=[string]$disk.BusType; health=[string]$disk.HealthStatus
        partition_style=[string]$disk.PartitionStyle; partition_count=$disk.NumberOfPartitions
        is_system=$disk.IsSystem; is_boot=$disk.IsBoot; is_offline=$disk.IsOffline; is_read_only=$disk.IsReadOnly
        physical=@($all | Where-Object { (IdentityKey $_.UniqueId) -eq (IdentityKey $disk.UniqueId) } | ForEach-Object { [pscustomobject]@{
            unique_id=[string]$_.UniqueId; device_id=[string]$_.DeviceId; object_id=[string]$_.ObjectId
            bus_type=[string]$_.BusType; size=$_.Size; health=[string]$_.HealthStatus
            can_pool=$_.CanPool; cannot_pool=@($_.CannotPoolReason | Where-Object { $null -ne $_ -and ([string]$_).Trim() } | ForEach-Object { [string]$_ })
            other=[string]$_.OtherCannotPoolReasonDescription
        } })
    }
})
ConvertTo-Json -InputObject $rows -Depth 6 -Compress
""".replace("__PATHS__", values)


class WindowsProductionRunner:
    def __init__(self):
        if os.name != "nt":
            raise ProductionError("Production VHDX operations require Windows.")
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self.virtual = C.WinDLL("virtdisk", use_last_error=True)
        self.storage_type = StorageType(
            3, Guid.parse("EC984AEC-A0F9-47E9-901F-71415A66345B")
        )
        self.directories = {}
        self.files = {}
        self.handles = {}
        self.owned_attachments = set()
        self._bind()

    def _enable_privilege(self):
        from usb_array_manager.services.vhdx_probe import windows_elevation_status

        if windows_elevation_status() is not True:
            raise ProductionError(
                "Run USB Array Manager as administrator for production file creation/attachment."
            )

        class Luid(C.Structure):
            _fields_ = [("low", W.DWORD), ("high", W.LONG)]

        class Privileges(C.Structure):
            _fields_ = [("count", W.DWORD), ("luid", Luid), ("attributes", W.DWORD)]

        api = C.WinDLL("advapi32", use_last_error=True)
        self.kernel.GetCurrentProcess.restype = W.HANDLE
        api.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)]
        api.LookupPrivilegeValueW.argtypes = [W.LPCWSTR, W.LPCWSTR, C.POINTER(Luid)]
        api.AdjustTokenPrivileges.argtypes = [
            W.HANDLE,
            W.BOOL,
            C.POINTER(Privileges),
            W.DWORD,
            W.LPVOID,
            W.LPVOID,
        ]
        handle = W.HANDLE()
        if not api.OpenProcessToken(
            self.kernel.GetCurrentProcess(), 0x28, C.byref(handle)
        ):
            raise C.WinError(C.get_last_error())
        try:
            privileges = Privileges()
            privileges.count, privileges.attributes = 1, 2
            if not api.LookupPrivilegeValueW(
                None, "SeManageVolumePrivilege", C.byref(privileges.luid)
            ):
                raise C.WinError(C.get_last_error())
            C.set_last_error(0)
            if (
                not api.AdjustTokenPrivileges(
                    handle, False, C.byref(privileges), 0, None, None
                )
                or C.get_last_error()
            ):
                raise ProductionError(
                    "Windows volume-management privilege is unavailable."
                )
        finally:
            self.kernel.CloseHandle(handle)

    def _bind(self):
        signatures = {
            "CreateVirtualDisk": (
                [
                    C.POINTER(StorageType),
                    W.LPCWSTR,
                    W.DWORD,
                    W.LPVOID,
                    W.DWORD,
                    W.DWORD,
                    C.POINTER(CreateParameters),
                    W.LPVOID,
                    C.POINTER(W.HANDLE),
                ],
                W.DWORD,
            ),
            "OpenVirtualDisk": (
                [
                    C.POINTER(StorageType),
                    W.LPCWSTR,
                    W.DWORD,
                    W.DWORD,
                    C.POINTER(OpenParameters),
                    C.POINTER(W.HANDLE),
                ],
                W.DWORD,
            ),
            "AttachVirtualDisk": (
                [
                    W.HANDLE,
                    W.LPVOID,
                    W.DWORD,
                    W.DWORD,
                    C.POINTER(AttachParameters),
                    W.LPVOID,
                ],
                W.DWORD,
            ),
            "DetachVirtualDisk": ([W.HANDLE, W.DWORD, W.DWORD], W.DWORD),
            "GetVirtualDiskInformation": (
                [W.HANDLE, C.POINTER(W.ULONG), W.LPVOID, C.POINTER(W.ULONG)],
                W.DWORD,
            ),
            "GetVirtualDiskPhysicalPath": (
                [W.HANDLE, C.POINTER(W.ULONG), W.LPWSTR],
                W.DWORD,
            ),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.virtual, name)
            fn.argtypes, fn.restype = args, result
        self.kernel.CreateFileW.argtypes = [
            W.LPCWSTR,
            W.DWORD,
            W.DWORD,
            W.LPVOID,
            W.DWORD,
            W.DWORD,
            W.HANDLE,
        ]
        self.kernel.CreateFileW.restype = W.HANDLE
        self.kernel.CloseHandle.argtypes, self.kernel.CloseHandle.restype = (
            [W.HANDLE],
            W.BOOL,
        )
        self.kernel.GetFileInformationByHandle.argtypes = [
            W.HANDLE,
            C.POINTER(FileInfo),
        ]
        self.kernel.GetFileInformationByHandle.restype = W.BOOL
        self.kernel.GetFinalPathNameByHandleW.argtypes = [
            W.HANDLE,
            W.LPWSTR,
            W.DWORD,
            W.DWORD,
        ]
        self.kernel.GetFinalPathNameByHandleW.restype = W.DWORD

    def _check(self, error, action):
        if error:
            raise ProductionError(
                f"{action}: Windows error {error}: {C.FormatError(error).strip()}"
            )

    def _query(self, script, *, mutation=False):
        prefix = "usb-production-mutation-" if mutation else "usb-production-readonly-"
        with tempfile.TemporaryDirectory(prefix=prefix) as folder:
            path = Path(folder) / "query.ps1"
            path.write_text(
                "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n" + script,
                encoding="utf-8-sig",
            )
            result = run_logged(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(path),
                ],
                capture_output=True,
                check=False,
                timeout=300 if mutation else 90,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        if result.returncode:
            raise ProductionError(
                ("Windows storage mutation failed: " if mutation else "Read-only Windows verification failed: ")
                + (result.stderr or result.stdout).decode("utf-8", errors="replace")
            )
        return json.loads(result.stdout.decode("utf-8-sig"))

    def _file_handle(self, path, directory=False):
        # Share read/write for the virtual disk driver, never share deletion.
        handle = self.kernel.CreateFileW(
            str(path),
            0x80000000,
            3,
            None,
            3,
            0x00200000 | (0x02000000 if directory else 0),
            None,
        )
        if handle in (None, C.c_void_p(-1).value):
            raise ProductionError(
                f"Cannot lock exact production path: {path}: {C.WinError(C.get_last_error())}"
            )
        try:
            info = FileInfo()
            if not self.kernel.GetFileInformationByHandle(handle, C.byref(info)):
                raise C.WinError(C.get_last_error())
            if (
                info.attributes & 0x400
                or bool(info.attributes & 0x10) != directory
                or (not directory and info.links != 1)
            ):
                raise ProductionError(
                    "Reparse points, unexpected file type or hard-linked production files require review."
                )
            final = C.create_unicode_buffer(32768)
            length = self.kernel.GetFinalPathNameByHandleW(
                handle, final, len(final), 1
            )  # VOLUME_NAME_GUID
            if not length or length >= len(final):
                raise ProductionError(
                    "Authoritative final Volume GUID path is unavailable."
                )
            if token(final.value.rstrip("\\")) != token(str(path).rstrip("\\")):
                raise ProductionError(
                    "Production path resolved outside its exact authoritative Volume GUID path."
                )
            key = {
                "volume_serial": info.volume,
                "file_index": (info.index_high << 32) | info.index_low,
                "created": (info.creation.dwHighDateTime << 32)
                | info.creation.dwLowDateTime,
            }
            return handle, key
        except Exception:
            self.kernel.CloseHandle(handle)
            raise

    def file_exists(self, path):
        image_path(path)
        try:
            Path(path).lstat()
        except FileNotFoundError:
            return False
        return True

    def check_paths(self, paths):
        if len(paths) != 4 or len(set(map(token, paths))) != 4:
            raise ProductionError(
                "Exactly four distinct authoritative production paths are required."
            )
        for value in paths:
            path = image_path(value)
            root = Path(path.drive + "\\")
            for folder in (root, path.parent):
                try:
                    folder.lstat()
                except FileNotFoundError:
                    if folder == root:
                        raise ProductionError(
                            "Proven host Volume GUID is no longer mounted."
                        )
                    continue
                if str(folder) not in self.directories:
                    self.directories[str(folder)] = self._file_handle(folder, True)[0]

    def prepare_paths(self, paths):
        self.check_paths(paths)
        # No directory modifications until all destination files were checked.
        if any(self.file_exists(path) for path in paths):
            raise ProductionError("EXISTING PRODUCTION FILE REQUIRES REVIEW")
        for value in paths:
            folder = image_path(value).parent
            if str(folder) not in self.directories:
                folder.mkdir(exist_ok=False)
                self.directories[str(folder)] = self._file_handle(folder, True)[0]

    @logged_operation
    def validate_hosts(self, hosts, protected):
        payload = json.dumps(
            [
                dict(number=h.disk_number, volume=h.host_volumes[0].identity)
                for h in hosts
            ]
        )
        script = (
            "$ErrorActionPreference='Stop'; $hosts="
            + ps_quote(payload)
            + "|ConvertFrom-Json; "
        )
        script += r"""
foreach($hostRecord in $hosts){
    $v=@(Get-Volume -FilePath $hostRecord.volume -ErrorAction Stop)
    $d=@($v | Get-Partition -ErrorAction Stop | Get-Disk -ErrorAction Stop)
    if($v.Count-ne 1 -or $d.Count-ne 1 -or $v[0].Path-ine $hostRecord.volume -or
       $v[0].FileSystem-ne 'NTFS' -or $v[0].HealthStatus-ne 'Healthy' -or
       $d[0].Number-ne $hostRecord.number -or $d[0].IsSystem-ne $false -or
       $d[0].IsBoot-ne $false -or $d[0].IsOffline-ne $false -or $d[0].IsReadOnly-ne $false -or
       $d[0].HealthStatus-ne 'Healthy' -or $d[0].BusType-ne 'USB'){throw 'Host relationship/safety changed'}
}
"""
        script += (
            "$protected=" + ps_quote(json.dumps(protected)) + "|ConvertFrom-Json; "
        )
        script += r"""
foreach($path in $protected){
    $v=@(Get-Volume -FilePath $path -ErrorAction Stop)
    $d=@($v | Get-Partition -ErrorAction Stop | Get-Disk -ErrorAction Stop)
    if($v.Count-ne 1 -or $d.Count-ne 1 -or $d[0].Number -in @($hosts.number)){throw 'Application/Windows/state exclusion unproven'}
}
'{"safe":true}'
"""
        if self._query(script) != {"safe": True}:
            raise ProductionError("Host/exclusion safety evidence is unproven.")

    def _open_image(self, path, *, info_only=False):
        params = OpenParameters(2, OpenV2(info_only, info_only, Guid()))
        handle = W.HANDLE()
        error = self.virtual.OpenVirtualDisk(
            C.byref(self.storage_type),
            str(path),
            0,
            0,
            C.byref(params),
            C.byref(handle),
        )
        if error == 5 and info_only:
            from usb_array_manager.services.vhdx_header_diagnostics import inspect_vhdx_headers

            # Evidence only: never retry with a writable handle. Even opening a
            # dirty VHDX for write can replay its log before human confirmation.
            evidence = inspect_vhdx_headers(Path(path))
            safety_event("unexpected_device_state", precondition="native_readonly_vhdx_open",
                         result="blocked", details=dict(path=str(path), windows_error=error, headers=evidence))
            log_event("Read-only VHDX open blocked", json.dumps(evidence, sort_keys=True))
            if evidence["status"] == "NONZERO_LOG_GUID":
                raise ProductionError(
                    "Read-only VHDX inspection blocked (Windows error 5: Access is denied). "
                    "A validated VHDX header has a nonzero log GUID; log recovery may be required after shutdown, restart or power interruption. "
                    "Native ownership proof is unavailable. Preserve the original files for a separately authorized recovery review; "
                    "no writable retry, repair or log replay was performed."
                )
        self._check(error, "Open exact production VHDX")
        return handle

    def _info(self, handle, version):
        buffer = C.create_string_buffer(256)
        struct.pack_into("<I", buffer, 0, version)
        size, used = W.ULONG(len(buffer)), W.ULONG()
        self._check(
            self.virtual.GetVirtualDiskInformation(
                handle, C.byref(size), buffer, C.byref(used)
            ),
            "Read VHDX identity",
        )
        return buffer.raw

    @logged_operation
    def _image_info(self, path):
        # Preserve the existing production manifest's identifier namespace.
        # Temporary VHDX probes use the explicit stable-ID reader below.
        return self._read_image_info(path, identifier_version=2)

    @logged_operation
    def _probe_image_info(self, path):
        """Read VHDX VirtualDiskId, not the write-dependent Identifier value."""
        from usb_array_manager.services.vhdx_write_target import VHDX_IMAGE_ID_KIND

        info = self._read_image_info(path, identifier_version=14)
        info["image_id_kind"] = VHDX_IMAGE_ID_KIND
        return info

    def _read_image_info(self, path, *, identifier_version):
        handle = self.handles.get(str(path))
        temporary = handle is None
        handle = handle or self._open_image(path, info_only=True)
        try:
            return {
                "logical_bytes": struct.unpack_from("<Q", self._info(handle, 1), 8)[0],
                "image_id": str(uuid.UUID(bytes_le=self._info(handle, identifier_version)[8:24])),
                "dynamic": struct.unpack_from("<I", self._info(handle, 7), 8)[0] == 3,
                "vhdx": struct.unpack_from("<I", self._info(handle, 6), 8)[0] == 3,
                "attached": bool(
                    struct.unpack_from("<I", self._info(handle, 13), 8)[0]
                ),
            }
        finally:
            if temporary:
                self.kernel.CloseHandle(handle)

    @logged_operation
    def create(self, path, logical_bytes, image_id):
        self._enable_privilege()
        image_path(path)
        if logical_bytes < 1024**3 or logical_bytes % (256 * 1024**2):
            raise ProductionError(
                "Production logical size must be recalculated and aligned."
            )
        if str(Path(path).parent) not in self.directories or self.file_exists(path):
            raise ProductionError(
                "EXISTING PRODUCTION FILE REQUIRES REVIEW or unlocked parent directory"
            )
        params = CreateParameters()
        params.version = 2
        params.v2.unique_id = Guid.parse(image_id)
        params.v2.maximum_size = logical_bytes
        params.v2.sector_size, params.v2.physical_sector_size = 512, 4096
        handle = W.HANDLE()
        # Flags=0: dynamically expanding, no parent/source. CreateVirtualDisk never replaces a target.
        self._check(
            self.virtual.CreateVirtualDisk(
                C.byref(self.storage_type),
                str(path),
                0,
                None,
                0,
                0,
                C.byref(params),
                None,
                C.byref(handle),
            ),
            "Create new dynamic production VHDX",
        )
        self.kernel.CloseHandle(handle)
        file_handle, key = self._file_handle(path)
        self.files[str(path)] = file_handle
        info = self._image_info(path)
        if (
            info["image_id"] != image_id
            or info["logical_bytes"] != logical_bytes
            or not info["dynamic"]
            or not info["vhdx"]
            or info["attached"]
        ):
            raise ProductionError(
                "Created production VHDX header/size/type identity is unproven; file retained."
            )
        return {
            "file_key": key,
            "image_id": info["image_id"],
            "logical_bytes": logical_bytes,
            "dynamic": True,
        }

    def assert_owned(self, member):
        path = image_path(member["path"])
        handle, key = self._file_handle(path)
        if str(path) in self.files:
            self.kernel.CloseHandle(handle)
        else:
            self.files[str(path)] = handle
        info = self._image_info(path)
        expected = member["ownership"]
        if (
            key != expected["file_key"]
            or token(info["image_id"]) != token(expected["image_id"])
            or info["logical_bytes"] != member["logical_bytes"]
            or not info["dynamic"]
            or not info["vhdx"]
        ):
            evidence = dict(
                path=str(path), expected_file_key=expected["file_key"], observed_file_key=key,
                expected_image_id=expected["image_id"], observed_image_id=info["image_id"],
                image_id_kind=info.get("image_id_kind", "GET_VIRTUAL_DISK_INFO_IDENTIFIER"),
                expected_logical_bytes=member["logical_bytes"],
                observed_logical_bytes=info["logical_bytes"],
                dynamic=info["dynamic"], vhdx=info["vhdx"],
            )
            log_event("Production ownership mismatch", json.dumps(evidence, sort_keys=True))
            safety_event("identity_conflict", slot=member.get("slot"),
                         precondition="production_file_ownership", result="blocked", details=evidence)
            raise ProductionError(
                "Production file ownership/native identifier/logical size changed; review required."
            )

    def is_attached(self, path):
        return self._image_info(path)["attached"]

    @logged_operation
    def attach(self, member, *, permanent=False):
        self._enable_privilege()
        path = member["path"]
        self.assert_owned(member)
        if self.is_attached(path):
            raise ProductionError(
                "Production VHDX is already attached; no automatic adoption."
            )
        handle = self._open_image(path)
        self.handles[path] = handle
        params = AttachParameters(1, 0)
        # Deployment explicitly retains attachments after handle/process closure.
        flags = 2 | (4 if permanent else 0)
        self._check(
            self.virtual.AttachVirtualDisk(handle, None, flags, 0, C.byref(params), None),
            "Attach exact owned production VHDX",
        )
        self.owned_attachments.add(path)
        self._physical_path(path)

    def _physical_path(self, path):
        if path not in self.owned_attachments:
            raise ProductionError("No session-owned production attachment handle.")
        buffer, size = C.create_unicode_buffer(1024), W.ULONG(2048)
        self._check(
            self.virtual.GetVirtualDiskPhysicalPath(
                self.handles[path], C.byref(size), buffer
            ),
            "Read exact virtual backing relationship",
        )
        if not re.fullmatch(r"\\\\\.\\PhysicalDrive\d+", buffer.value, re.I):
            raise ProductionError("Unknown virtual physical-path relationship.")
        return buffer.value

    @logged_operation
    def inspect_together(self, members):
        if len(members) != 4:
            raise ProductionError("Exactly four production images required.")
        paths = [m["path"] for m in members.values()]
        rows = self._query(inspection_script(paths))
        if not isinstance(rows, list) or len(rows) != 4:
            raise ProductionError("Shared production snapshot is incomplete.")
        result = []
        for member in members.values():
            path = member["path"]
            self.assert_owned(member)
            matching = [
                r for r in rows if token(r.get("requested_path")) == token(path)
            ]
            if len(matching) != 1:
                raise ProductionError("Duplicate/missing image mapping.")
            row = matching[0]
            native = self._image_info(path)
            if (
                token(row["device_path"]) != token(self._physical_path(path))
                or (
                    row.get("image_size") is not None
                    and row["image_size"] != member["logical_bytes"]
                )
                or row.get("image_type") not in {"VHDX", "3"}
                or row.get("is_offline") is not False
                or row.get("is_read_only") is not False
            ):
                raise ProductionError(
                    "Image/native handle/disk safety relationship conflicts."
                )
            # Resolve any returned display alias through NTFS file identity + final GUID path.
            alias_handle = self.kernel.CreateFileW(
                row["image_path"], 0x80000000, 3, None, 3, 0x00200000, None
            )
            if alias_handle in (None, C.c_void_p(-1).value):
                raise ProductionError("Image path alias cannot be proven.")
            try:
                final = C.create_unicode_buffer(32768)
                size = self.kernel.GetFinalPathNameByHandleW(
                    alias_handle, final, len(final), 1
                )
                if not size or size >= len(final) or token(final.value) != token(path):
                    raise ProductionError(
                        "Image path does not resolve to the owned authoritative GUID path."
                    )
            finally:
                self.kernel.CloseHandle(alias_handle)
            pd = [
                p
                for p in row["physical"]
                if token(p.get("unique_id")) == token(row.get("disk_unique_id"))
                and token(p.get("unique_id"))
            ]
            if len(pd) != 1:
                raise ProductionError(
                    "Storage PhysicalDisk unique identity is missing or ambiguous."
                )
            physical = pd[0]
            result.append(
                dict(
                    path=path,
                    attached=row["attached"],
                    image_id=native["image_id"],
                    image_type="VHDX",
                    logical_bytes=native["logical_bytes"],
                    disk_size=row["disk_size"],
                    device_path=row["device_path"],
                    disk_number=row["disk_number"],
                    disk_unique_id=row["disk_unique_id"],
                    bus_type=row["bus_type"],
                    health=row["health"],
                    physical_size=physical["size"],
                    physical_unique_id=physical["unique_id"],
                    physical_object_id=physical["object_id"],
                    physical_device_id=physical["device_id"],
                    physical_bus_type=physical["bus_type"],
                    physical_health=physical["health"],
                    partition_style=row["partition_style"],
                    partition_count=row["partition_count"],
                    is_system=row["is_system"],
                    is_boot=row["is_boot"],
                    can_pool=physical["can_pool"],
                    cannot_pool=physical["cannot_pool"],
                    other_cannot_pool=physical["other"],
                )
            )
        return result

    @logged_operation
    def detach(self, path):
        if path not in self.owned_attachments:
            if self.is_attached(path):
                raise ProductionError("Unowned attachment must be reviewed manually.")
            return
        self._check(
            self.virtual.DetachVirtualDisk(self.handles[path], 0, 0),
            "Detach session-owned production image",
        )
        self.owned_attachments.remove(path)

    def close(self):
        # Session handle closure is a final safety net, never reported as proven detach.
        for handle in (
            list(self.handles.values())
            + list(self.files.values())
            + list(self.directories.values())
        ):
            self.kernel.CloseHandle(handle)
        self.handles.clear()
        self.files.clear()
        self.directories.clear()
