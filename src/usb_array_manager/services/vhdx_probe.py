from __future__ import annotations

import base64
import ctypes
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from usb_array_manager.services.application_logging import logged_operation, run_logged, log_event, safety_failure

from usb_array_manager.models.raid_backend import (
    NEEDS_ADMINISTRATOR,
    PROBE_FAILED,
    SUPPORTED,
    UNKNOWN,
    UNSUPPORTED,
)
from usb_array_manager.models.storage_device import StorageDevice
from usb_array_manager.models.vhdx_probe import (
    VhdxBenchmarkComparison,
    VhdxDiskInfo,
    VhdxProbeResult,
)
from usb_array_manager.services.benchmark import BenchmarkSettings, run_benchmark
from usb_array_manager.services.host_write_target import HostWriteTarget
from usb_array_manager.services.probe_attachment import ProbeAttachment
from usb_array_manager.services.temporary_file_owner import OwnedTemporaryFile
from usb_array_manager.services.vhdx_write_target import IDENTITY_FIELDS, guarded_script

MEBIBYTE = 1024 * 1024
# A conservative test floor, not a claim that every Windows version accepts VHDX.
MIN_ELIGIBILITY_PROBE_BYTES = 4 * 1024**3
ELIGIBILITY_PROBE_BYTES = 8 * 1024**3
_CANNOT_POOL_REASONS = {
    0: "Unknown", 1: "Other", 2: "In a Pool", 3: "Not Healthy",
    4: "Removable Media", 5: "In Use by Cluster", 6: "Offline",
    7: "Insufficient Capacity", 8: "Spare Disk", 9: "Reserved by subsystem",
    10: "Starting",
}
TEST_FOLDER_NAME = ".usb-array-manager-vhdx-test"
ADMINISTRATOR_MESSAGE = (
    "VHDX testing requires Administrator privileges. Restart USB Array Manager "
    "as Administrator, then run the capability probe again."
)


class VhdxProbeError(RuntimeError):
    """Raised when a temporary VHDX operation cannot complete safely."""

    def __init__(
        self,
        message: str,
        *,
        details: str = "",
        unavailable: bool = False,
        needs_administrator: bool = False,
        operation_not_started: bool = False,
    ) -> None:
        super().__init__(message)
        self.details = details
        self.unavailable = unavailable
        self.needs_administrator = needs_administrator
        self.operation_not_started = operation_not_started


@dataclass(frozen=True, slots=True)
class VhdxProbeSettings:
    vhdx_size_bytes: int = ELIGIBILITY_PROBE_BYTES
    free_space_reserve_bytes: int = 512 * MEBIBYTE
    benchmark_settings: BenchmarkSettings = field(
        default_factory=lambda: BenchmarkSettings(
            file_size_bytes=128 * MEBIBYTE,
            block_size_bytes=4 * MEBIBYTE,
            sample_size_bytes=32 * MEBIBYTE,
            burst_size_bytes=16 * MEBIBYTE,
            free_space_reserve_bytes=64 * MEBIBYTE,
            random_4k_operations=0,
        )
    )


@dataclass(frozen=True, slots=True)
class _StoragePhysicalDisk:
    provider: str
    device_id: str
    friendly_name: str
    unique_id: str
    object_id: str
    bus_type: str
    media_type: str
    can_pool: bool | None
    health_status: str
    operational_status: str
    size_bytes: int | None = None
    cannot_pool_reasons: tuple[str, ...] = ()
    other_cannot_pool_reason_description: str = ""


class DiskPartVhdxRunner:
    """Manage one temporary VHDX with built-in DiskPart and inspect it via PowerShell."""

    def __init__(
        self,
        timeout_seconds: int = 60,
        diagnostic_callback: Callable[[str], None] | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._attached_disk_numbers: dict[str, int] = {}
        self._write_targets: dict[str, dict] = {}
        self._diagnostic_callback = diagnostic_callback
        self._diagnostics: list[str] = []
        self._storage_provider_available: bool | None = None
        self.storage_inspection_warning = ""
        self.before_host_write: Callable[[Path], None] | None = None

    @property
    def diagnostic_details(self) -> str:
        return "\n\n".join(self._diagnostics)

    def _record_diagnostic(self, message: str) -> None:
        log_event("VHDX diagnostic", message)
        self._diagnostics.append(message)
        if self._diagnostic_callback is not None:
            self._diagnostic_callback(message)

    @logged_operation
    def create(
        self, path: Path, size_bytes: int, *,
        created_file_callback: Callable[[Path], None] | None = None,
    ) -> None:
        size_mebibytes = max(1, (size_bytes + MEBIBYTE - 1) // MEBIBYTE)
        if self.before_host_write is not None:
            self.before_host_write(path)
        output = self._run_diskpart(
            (
                f"create vdisk file={_diskpart_quote(str(path))} "
                f"maximum={size_mebibytes} type=expandable",
            )
        )
        if not path.exists():
            raise VhdxProbeError(
                "DiskPart did not create the temporary VHDX.",
                details=output,
            )
        if created_file_callback is not None:
            created_file_callback(path)

    @logged_operation
    def create_and_attach(
        self,
        path: Path,
        size_bytes: int,
        *,
        prepare_filesystem: bool,
        created_file_callback: Callable[[Path], None] | None = None,
    ) -> VhdxDiskInfo:
        """Create and attach with one explicit DiskPart script."""
        if prepare_filesystem:
            raise VhdxProbeError(
                "Performance preparation requires a confirmed attachment receipt; "
                "attach without filesystem preparation first.", operation_not_started=True,
            )
        before = self._enumerate_disks()
        size_mebibytes = max(1, (size_bytes + MEBIBYTE - 1) // MEBIBYTE)
        # Enumeration can be slow; its old host observation cannot authorize
        # the later create/attach dispatch.
        if self.before_host_write is not None:
            self.before_host_write(path)
        output = self._run_diskpart(
            (
                f"create vdisk file={_diskpart_quote(str(path))} "
                f"maximum={size_mebibytes} type=expandable",
                f"select vdisk file={_diskpart_quote(str(path))}",
                "attach vdisk",
            )
        )
        if not path.exists():
            raise VhdxProbeError(
                "DiskPart did not create the temporary VHDX.",
                details=self.diagnostic_details or output,
            )
        if created_file_callback is not None:
            # Capture before inventory, provider queries or filesystem setup can
            # delay cleanup. An unsuccessful create is never adopted by exists().
            created_file_callback(path)
        return self._identify_attached_disk(
            path,
            before,
            output,
            prepare_filesystem=prepare_filesystem,
        )

    @logged_operation
    def attach(self, path: Path, *, prepare_filesystem: bool) -> VhdxDiskInfo:
        if prepare_filesystem:
            raise VhdxProbeError(
                "Performance preparation requires a confirmed attachment receipt; "
                "attach without filesystem preparation first.", operation_not_started=True,
            )
        before = self._enumerate_disks()
        if self.before_host_write is not None:
            self.before_host_write(path)
        output = self._run_diskpart(
            (
                f"select vdisk file={_diskpart_quote(str(path))}",
                "attach vdisk",
            )
        )
        return self._identify_attached_disk(
            path,
            before,
            output,
            prepare_filesystem=prepare_filesystem,
        )

    def _identify_attached_disk(
        self,
        path: Path,
        before: dict[int, VhdxDiskInfo],
        output: str,
        *,
        prepare_filesystem: bool,
    ) -> VhdxDiskInfo:
        after = self._enumerate_disks()
        new_numbers = sorted(set(after) - set(before))
        if len(new_numbers) != 1:
            raise VhdxProbeError(
                "Windows could not identify exactly one new disk after attaching the VHDX.",
                details=(
                    f"DiskPart output:\n{output}\n"
                    f"Before disk numbers: {sorted(before)}\n"
                    f"After disk numbers: {sorted(after)}"
                ),
            )
        disk = after[new_numbers[0]]
        self._attached_disk_numbers[str(path).casefold()] = disk.disk_number
        if disk.bus_type.casefold() != "file backed virtual":
            raise VhdxProbeError(
                "The newly attached disk was not verified as File Backed Virtual.",
                details=(
                    f"Detected Disk {disk.disk_number} with BusType={disk.bus_type}, "
                    f"identity={disk.identity}."
                ),
            )
        # Inventory identifies the newly attached disk; only an independently
        # matched physical-disk record may supply its Storage Spaces capability.
        disk = self._inspect_attached_storage_disk(replace(
            disk, can_pool=None, cannot_pool_reasons=(),
            other_cannot_pool_reason_description="",
        ))
        return disk

    @logged_operation
    def prepare_performance_filesystem(self, path: Path, disk: VhdxDiskInfo, attachment) -> VhdxDiskInfo:
        """Prepare only after independent owned-attachment cleanup proof exists."""
        if (
            attachment is None
            or attachment.owner.path != path
            or attachment.receipt.get("attachment_verified") is not True
        ):
            raise VhdxProbeError("Missing confirmed attachment receipt; refusing performance writes.")
        if disk.can_pool is not True:
            raise VhdxProbeError(
                "VHDX performance testing requires a successful capability probe with CanPool=True."
            )
        with attachment.owner.guard():
            attachment.revalidate()
            self._capture_write_target(path, disk, ownership=attachment.receipt)
            return replace(disk, volume_root=self._prepare_filesystem(path))

    def _inspect_attached_storage_disk(self, disk: VhdxDiskInfo) -> VhdxDiskInfo:
        diagnostics = [
            f"Disk inventory: Disk {disk.disk_number} verified as the single newly "
            f"attached file-backed virtual disk; identity={disk.identity}; "
            f"size={disk.size_bytes!r} bytes (exact={disk.size_is_exact})."
        ]
        get_disk_script = f"""
$disk = Get-Disk -Number {disk.disk_number} -ErrorAction Stop
[PSCustomObject]@{{
    DeviceId = [string]$disk.Number
    FriendlyName = [string]$disk.FriendlyName
    UniqueId = [string]$disk.UniqueId
    ObjectId = [string]$disk.ObjectId
    BusType = [string]$disk.BusType
    Size = $disk.Size
    MediaType = ''
    CanPool = $null
    HealthStatus = 'Unknown'
    OperationalStatus = [string]$disk.OperationalStatus
}} | ConvertTo-Json -Depth 3 -Compress
"""
        get_physical_script = _physical_disk_query_script(
            "@(Get-PhysicalDisk -ErrorAction Stop)"
        )
        primordial_script = _physical_disk_query_script(
            "@(Get-StoragePool -IsPrimordial $true -ErrorAction Stop | "
            "Get-PhysicalDisk -ErrorAction Stop)"
        )
        cim_script = _physical_disk_query_script(
            "@(Get-CimInstance -Namespace 'root/Microsoft/Windows/Storage' "
            "-ClassName MSFT_PhysicalDisk -ErrorAction Stop)"
        )
        candidates: list[_StoragePhysicalDisk] = []
        query_specs = (
            ("Get-Disk", get_disk_script, False),
            ("Get-PhysicalDisk", get_physical_script, True),
            ("Primordial Storage Pool", primordial_script, True),
            ("MSFT_PhysicalDisk CIM", cim_script, True),
        )
        for provider, script, supplies_can_pool in query_specs:
            try:
                raw = self._run_powershell(script)
                rows = _storage_physical_disks(raw, provider)
            except VhdxProbeError as error:
                full_diagnostic = error.details or str(error)
                concise = _first_diagnostic_line(full_diagnostic)
                diagnostics.append(f"{provider}: FAILED — {concise}")
                self._record_diagnostic(
                    f"{provider} capability-query failure details:\n"
                    f"{full_diagnostic}"
                )
                continue
            diagnostics.append(f"{provider}: READY — {len(rows)} object(s)")
            if supplies_can_pool:
                candidates.extend(rows)
            elif len(rows) == 1:
                anchor = rows[0]
                if (
                    anchor.device_id == str(disk.disk_number)
                    and _is_file_backed_virtual(anchor.bus_type)
                    and (not disk.size_is_exact or disk.size_bytes is None
                         or anchor.size_bytes == disk.size_bytes)
                    and (not disk.storage_unique_id or
                         _identity_token(anchor.unique_id) == _identity_token(disk.storage_unique_id))
                ):
                    disk = replace(
                        disk, identity=anchor.unique_id or disk.identity,
                        storage_unique_id=anchor.unique_id or disk.storage_unique_id,
                        size_bytes=anchor.size_bytes or disk.size_bytes,
                        size_is_exact=anchor.size_bytes is not None,
                    )

        matches = [
            candidate
            for candidate in candidates
            if _matches_verified_virtual_disk(disk, candidate)
        ]
        for candidate in candidates:
            diagnostics.append(
                f"{candidate.provider}: "
                f"{'MATCH' if candidate in matches else 'IGNORED'} "
                f"DeviceId={candidate.device_id!r}; UniqueId={candidate.unique_id!r}; "
                f"ObjectId={candidate.object_id!r}; BusType={candidate.bus_type!r}; "
                f"Size={candidate.size_bytes!r}; CanPool={candidate.can_pool!r}; "
                f"CannotPoolReason={candidate.cannot_pool_reasons!r}; "
                f"OtherCannotPoolReasonDescription={candidate.other_cannot_pool_reason_description!r}"
            )
        result, resolution = _resolve_storage_match(disk, matches)
        if result.can_pool is True:
            diagnostics.append("CanPool: True")
            self.storage_inspection_warning = ""
        elif result.can_pool is False:
            diagnostics.append("CanPool: False")
            diagnostics.append(f"Rejection details: {result.pool_rejection_details}")
            self.storage_inspection_warning = ""
        elif matches:
            diagnostics.append(f"CanPool: UNKNOWN — {resolution}")
            self.storage_inspection_warning = (
                "The verified VHDX matched a Storage Spaces physical disk, but "
                "Windows did not expose CanPool. See Logs / Details."
            )
        else:
            diagnostics.append(
                "CanPool: UNKNOWN — no provider object safely matched Disk "
                f"{disk.disk_number}"
            )
            self.storage_inspection_warning = (
                "Windows Storage providers could not expose a safely matching "
                "physical-disk object for the verified VHDX. See Logs / Details."
            )
        self._record_diagnostic(
            "Storage Spaces capability inspection:\n" + "\n".join(diagnostics)
        )
        return result

    @logged_operation
    def detach(self, path: Path) -> None:
        output = self._run_diskpart(
            (
                f"select vdisk file={_diskpart_quote(str(path))}",
                "detach vdisk",
            )
        )
        expected = self._attached_disk_numbers.pop(str(path).casefold(), None)
        if expected is not None and expected in self._enumerate_disks():
            raise VhdxProbeError(
                f"DiskPart reported detach, but Disk {expected} is still present.",
                details=output,
            )

    @logged_operation
    def capture_probe_attachment(self, path: Path, owner: OwnedTemporaryFile):
        if owner.path != path:
            raise VhdxProbeError("Probe file ownership path conflicts with attachment request.")
        return ProbeAttachment(owner, self._query_write_target)

    def _run_diskpart(self, commands: tuple[str, ...]) -> str:
        executable = shutil.which("diskpart.exe") or shutil.which("diskpart")
        if executable is None:
            raise VhdxProbeError(
                "DiskPart is unavailable on this Windows installation.",
                unavailable=True,
                operation_not_started=True,
            )
        script = _render_diskpart_script(commands)
        self._record_diagnostic(f"DiskPart script to execute:\n{script.rstrip()}")
        descriptor, script_name = tempfile.mkstemp(prefix="uam-vhdx-", suffix=".scr")
        script_path = Path(script_name)
        try:
            os.close(descriptor)
            script_path.write_bytes(script.encode("utf-8"))
            result = run_logged(
                [executable, "/s", str(script_path)],
                capture_output=True,
                check=False,
                timeout=self.timeout_seconds,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            self._record_diagnostic(
                "DiskPart invocation failed before a process result was available: "
                f"{error!r}"
            )
            if _requires_elevation(error):
                raise VhdxProbeError(
                    ADMINISTRATOR_MESSAGE,
                    details=repr(error),
                    needs_administrator=True,
                ) from error
            raise VhdxProbeError(
                "DiskPart could not complete the temporary VHDX operation.",
                details=str(error),
            ) from error
        finally:
            script_path.unlink(missing_ok=True)
        stdout = _clean_output_stream(result.stdout)
        stderr = _clean_output_stream(result.stderr)
        output = "\n".join(item for item in (stdout, stderr) if item).strip()
        self._record_diagnostic(
            "DiskPart invocation: diskpart.exe /s <temporary probe script>\n"
            f"Exit code: {result.returncode}\n"
            f"Stdout:\n{stdout or '<empty>'}\n"
            f"Stderr:\n{stderr or '<empty>'}"
        )
        if result.returncode != 0:
            if _requires_elevation(output):
                raise VhdxProbeError(
                    ADMINISTRATOR_MESSAGE,
                    details=output,
                    needs_administrator=True,
                )
            raise VhdxProbeError(
                "DiskPart reported an error during the temporary VHDX operation.",
                details=self.diagnostic_details,
            )
        if _looks_like_diskpart_error(output):
            raise VhdxProbeError(
                "DiskPart reported that the VHDX script could not be completed.",
                details=self.diagnostic_details,
            )
        if _looks_like_diskpart_help(output):
            raise VhdxProbeError(
                "DiskPart displayed command help instead of executing the VHDX script.",
                details=self.diagnostic_details,
            )
        return output

    def _enumerate_disks(self) -> dict[int, VhdxDiskInfo]:
        if self._storage_provider_available is not False:
            try:
                disks = self._enumerate_storage_disks()
                if not disks:
                    raise VhdxProbeError("Get-Disk returned no disk objects.")
            except VhdxProbeError as error:
                self._storage_provider_available = False
                decoded = error.details or str(error)
                self.storage_inspection_warning = (
                    "The Windows Storage provider could not enumerate disks; "
                    "CanPool is unavailable until a physical-disk object can be matched. "
                    "See Logs / Details."
                )
                self._record_diagnostic(
                    "Primary Windows Storage inspection failed; using the read-only "
                    "Win32_DiskDrive inventory fallback.\n"
                    f"{decoded}"
                )
            else:
                self._storage_provider_available = True
                return disks
        return self._enumerate_win32_disks()

    def _enumerate_storage_disks(self) -> dict[int, VhdxDiskInfo]:
        script = r"""
$disks = try {
    @(Get-Disk -ErrorAction Stop)
} catch {
    throw "Get-Disk failed: $($_.Exception.Message) [FullyQualifiedErrorId: $($_.FullyQualifiedErrorId)]"
}
@(
    $disks | ForEach-Object {
        $disk = $_
        [PSCustomObject]@{
            disk_number = $disk.Number
            identity = $disk.UniqueId
            storage_unique_id = $disk.UniqueId
            size_bytes = $disk.Size
            bus_type = [string]$disk.BusType
            media_type = 'Unspecified'
            can_pool = $null
            operational_status = [string]$disk.OperationalStatus
            health_status = [string]$disk.HealthStatus
        }
    }
) | ConvertTo-Json -Depth 3 -Compress
"""
        return _disk_records(self._run_powershell(script))

    def _enumerate_win32_disks(self) -> dict[int, VhdxDiskInfo]:
        script = r"""
@(
    Get-CimInstance -ClassName Win32_DiskDrive -ErrorAction Stop |
        ForEach-Object {
            $disk = $_
            $model = [string]$disk.Model
            $pnpId = [string]$disk.PNPDeviceID
            $isMicrosoftVirtual =
                ($model -match '(?i)Microsoft Virtual Disk') -and
                ($pnpId -match '(?i)(VEN_MSFT|VIRTUAL_DISK)')
            [PSCustomObject]@{
                disk_number = [int]$disk.Index
                identity = if ($pnpId) { $pnpId } else { [string]$disk.DeviceID }
                size_bytes = $disk.Size
                size_is_exact = $false
                bus_type = if ($isMicrosoftVirtual) { 'File Backed Virtual' } else { [string]$disk.InterfaceType }
                media_type = [string]$disk.MediaType
                can_pool = $null
                operational_status = [string]$disk.Status
                health_status = if ([string]$disk.Status -eq 'OK') { 'Healthy' } else { [string]$disk.Status }
            }
        }
) | ConvertTo-Json -Depth 3 -Compress
"""
        try:
            return _disk_records(self._run_powershell(script))
        except VhdxProbeError as error:
            raise VhdxProbeError(
                "Pre-probe disk inventory failed before any VHDX was created.",
                details=error.details or str(error),
                unavailable=error.unavailable,
                needs_administrator=error.needs_administrator,
            ) from error

    def _query_write_target(self, path: Path, expected: dict, operation: str) -> dict:
        output = self._run_powershell(guarded_script(str(path), expected, operation))
        try:
            evidence = json.loads(output)
            if not isinstance(evidence, dict) or any(
                evidence.get(key) in (None, "", "Unknown") for key in IDENTITY_FIELDS
            ):
                raise ValueError("Incomplete exact VHDX identity evidence")
        except (ValueError, TypeError) as error:
            raise VhdxProbeError("Exact VHDX write target could not be proven.") from error
        return evidence

    @safety_failure("write_target_revalidation_failed", precondition="capture_owned_vhdx_write_target")
    def _capture_write_target(self, path: Path, disk: VhdxDiskInfo, *, ownership: dict | None = None) -> None:
        # Require the strongest provider identity from the capability check.
        # No fallback to the inventory number, model, size, or drive letter.
        if not disk.storage_unique_id or disk.storage_unique_id.casefold() in (
            "unknown", "none", "null",
        ):
            raise VhdxProbeError("Missing Storage UniqueId for exact VHDX write target.")
        if not disk.identity or _identity_token(disk.identity) != _identity_token(disk.storage_unique_id):
            raise VhdxProbeError("Conflicting capability and inventory VHDX identities; refusing to write.")
        expected = dict(ownership or {})
        if ownership is not None:
            if ownership.get("attachment_verified") is not True:
                raise VhdxProbeError("The attachment was not confirmed; refusing to write.")
            missing = [key for key in IDENTITY_FIELDS if ownership.get(key) in (None, "", "Unknown")]
            if missing:
                raise VhdxProbeError("Missing confirmed attachment fields: " + ", ".join(missing))
            if _identity_token(ownership["disk_unique_id"]) != _identity_token(disk.storage_unique_id):
                raise VhdxProbeError(
                    "Confirmed attachment Storage UniqueId differs from the capability probe; refusing to write.",
                    details=f"Attachment: {ownership['disk_unique_id']!r}; capability: {disk.storage_unique_id!r}",
                )
        expected["disk_unique_id"] = disk.storage_unique_id
        if disk.size_is_exact and disk.size_bytes is not None:
            if ownership is not None and ownership["logical_bytes"] != disk.size_bytes:
                raise VhdxProbeError("Confirmed attachment size conflicts with capability evidence; refusing to write.")
            expected["logical_bytes"] = disk.size_bytes
        evidence = self._query_write_target(
            path, expected, "(Assert-VhdxTarget -RequireRaw -Stage 'performance-capture').Evidence | ConvertTo-Json -Compress",
        )
        self._write_targets[str(path).casefold()] = evidence

    def _expected_write_target(self, path: Path) -> dict:
        expected = self._write_targets.get(str(path).casefold())
        if expected is None or any(
            expected.get(key) in (None, "", "Unknown") for key in IDENTITY_FIELDS
        ):
            raise VhdxProbeError("Missing exact VHDX write target proof; refusing to write.")
        return expected

    def _prepare_filesystem(self, path: Path) -> str:
        # Re-resolve inside the dispatch process before EACH mutation, after
        # any UI confirmation. Never dispatch a write by a cached disk number.
        operation = r"""
$phase='initialize'
try {
$target=Assert-VhdxTarget -RequireRaw -Stage 'before-initialize'
$target.Disk | Initialize-Disk -PartitionStyle GPT -ErrorAction Stop | Out-Null
$phase='inspect initialized GPT'
# Initialize-Disk can add an MSR. Wait only for a consistent read of the
# original VHDX; never retry a mutation, accept a data partition or format the MSR.
$ready=$false
$emptyReads=0
for($attempt=0; $attempt -lt 3; $attempt++){
    $target=Assert-VhdxTarget -Stage 'after-initialize-before-partition'
    $disk=$target.Disk
    $style=[string]$disk.PartitionStyle
    $count=$disk.NumberOfPartitions
    if($null -eq $count -or $count -notin @(0,1) -or $style -notin @('GPT','RAW')){
        throw "Unexpected initialized layout: style=$style, reported partitions=$count"
    }
    # The all-partition query can return an empty selection without raising
    # the Storage provider's "no matching partition" error.
    $parts=@(Get-Partition -ErrorAction Stop | Where-Object { $_.DiskNumber -eq $disk.Number })
    if($parts.Count -gt 1){throw "Unexpected initialized VHDX partition count: $($parts.Count)"}
    if($parts.Count -eq 1){
        $p=$parts[0]
        $id=[guid]::Empty
        if((IdentityKey $p.GptType) -ne 'E3C9E316-0B5C-4DB8-817D-F92DF00215AE' -or
           -not [guid]::TryParse([string]$p.Guid,[ref]$id) -or $id -eq [guid]::Empty -or
           $p.PartitionNumber -ne 1 -or $p.IsBoot -ne $false -or $p.IsSystem -ne $false -or
           $p.Offset -le 0 -or $p.Offset -gt 1MB -or $p.Size -le 0 -or $p.Size -gt 32MB -or
           ([string]$p.DriveLetter).Trim([char]0) -or @($p.AccessPaths | Where-Object { $_ }).Count -gt 0){
            throw "Unexpected VHDX partition before data creation: type=$($p.GptType), number=$($p.PartitionNumber), offset=$($p.Offset), bytes=$($p.Size)"
        }
    }
    if($style -eq 'GPT' -and $count -eq 0 -and $parts.Count -eq 0){$emptyReads++}else{$emptyReads=0}
    if($style -eq 'GPT' -and $count -eq $parts.Count -and ($count -eq 1 -or $emptyReads -ge 2)){
        $ready=$true; break
    }
    if($attempt -lt 2){Start-Sleep -Milliseconds 250}
}
if(-not $ready){throw "GPT layout did not settle: style=$style, reported=$count, observed=$($parts.Count)"}
$phase='create data partition'
$new=@($target.Disk | New-Partition -UseMaximumSize -ErrorAction Stop)
$id=[guid]::Empty
if($new.Count -ne 1 -or $new[0].DiskNumber -ne $target.Disk.Number -or
   (IdentityKey $new[0].GptType) -ne 'EBD0A0A2-B9E5-4433-87C0-68B6B72699C7' -or
   -not [guid]::TryParse([string]$new[0].Guid,[ref]$id) -or $id -eq [guid]::Empty -or
   $new[0].IsBoot -ne $false -or $new[0].IsSystem -ne $false){
    throw 'New-Partition did not return one identifiable Basic Data partition on the verified VHDX'
}
$request.expected.partition_guid=RequireIdentity $new[0].Guid
$phase='format verified data partition'
$target=Assert-VhdxTarget -Stage 'after-partition-before-format'
$target.Partition | Format-Volume -FileSystem NTFS -NewFileSystemLabel 'UAM_VHDX_TEST' -Confirm:$false -ErrorAction Stop | Out-Null
$phase='resolve formatted NTFS volume'
$target=Assert-VhdxTarget -RequireVolume -Stage 'after-format'
$request.expected.volume_path=$target.Evidence.volume_path
(Assert-VhdxTarget -RequireVolume -Stage 'verify-benchmark-volume').Evidence | ConvertTo-Json -Compress
} catch {throw "VHDX preparation ($phase): $($_.Exception.Message)"}
"""
        try:
            evidence = self._query_write_target(path, self._expected_write_target(path), operation)
        except VhdxProbeError as error:
            reason = next((line.strip() for line in error.details.splitlines()
                           if line.startswith("VHDX preparation (")), "")
            if reason and str(error) == "Windows storage inspection failed.":
                raise VhdxProbeError(reason[:350], details=error.details) from error
            raise
        if not evidence.get("volume_path") or not evidence.get("partition_guid"):
            raise VhdxProbeError("The exact temporary VHDX filesystem could not be proven.")
        self._write_targets[str(path).casefold()] = evidence
        return evidence["volume_path"]

    @safety_failure("write_target_revalidation_failed", precondition="revalidate_vhdx_benchmark_volume")
    def revalidate_benchmark_target(self, path: Path) -> None:
        expected = self._expected_write_target(path)
        if not expected.get("volume_path") or not expected.get("partition_guid"):
            raise VhdxProbeError("Missing exact VHDX benchmark volume identity.")
        self._query_write_target(
            path, expected, "(Assert-VhdxTarget -RequireVolume -Stage 'benchmark-revalidation').Evidence | ConvertTo-Json -Compress",
        )

    @contextmanager
    def benchmark_target(self, path: Path, root: Path):
        expected = self._expected_write_target(path)
        if str(root).casefold() != str(expected.get("volume_path", "")).casefold():
            raise VhdxProbeError("Benchmark root differs from the exact VHDX volume.")
        # Keep a read-only, non-delete-sharing handle for the entire virtual
        # benchmark, including each pre-open check. Cleanup remains unchanged.
        with path.open("rb"):
            self.revalidate_benchmark_target(path)
            yield lambda: self.revalidate_benchmark_target(path)

    def _run_powershell(self, script: str) -> str:
        script = (
            "$ErrorActionPreference='Stop'\n"
            "$ProgressPreference='SilentlyContinue'\n"
            "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)\n"
            "try {\n"
            + script
            + "\n} catch {\n"
            "  $message = [string]$_.Exception.Message\n"
            "  [Console]::Error.WriteLine($message)\n"
            "  if ($message -notmatch 'FullyQualifiedErrorId:') {\n"
            "    [Console]::Error.WriteLine('FullyQualifiedErrorId: ' + $_.FullyQualifiedErrorId)\n"
            "  }\n"
            "  exit 1\n"
            "}"
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        process_input = {}
        if len(encoded) > 30000:
            # Full native/file/provider evidence can exceed CreateProcess's
            # command-line limit. Keep the same wrapper/error handling, passing
            # its text on stdin instead of truncating or dropping identity data.
            bootstrap = (
                "[Console]::InputEncoding=[Text.UTF8Encoding]::new($false); "
                "& ([scriptblock]::Create([Console]::In.ReadToEnd()))"
            )
            encoded = base64.b64encode(bootstrap.encode("utf-16-le")).decode("ascii")
            process_input["input"] = script.encode("utf-8")
        try:
            result = run_logged(
                [
                    "powershell.exe",
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-EncodedCommand",
                    encoded,
                ],
                capture_output=True,
                check=False,
                timeout=self.timeout_seconds,
                **process_input,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            if _requires_elevation(error):
                raise VhdxProbeError(
                    ADMINISTRATOR_MESSAGE,
                    details=repr(error),
                    needs_administrator=True,
                ) from error
            raise VhdxProbeError(
                "Windows storage inspection could not be started.",
                details=str(error),
            ) from error
        stdout = result.stdout.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
        details = _clean_process_output(result.stdout, result.stderr)
        if result.returncode != 0:
            if _requires_elevation(details):
                raise VhdxProbeError(
                    ADMINISTRATOR_MESSAGE,
                    details=details,
                    needs_administrator=True,
                )
            raise VhdxProbeError(
                "Windows storage inspection failed.",
                details=details or f"PowerShell exited with code {result.returncode}.",
            )
        return stdout


@logged_operation
def probe_vhdx_backend(
    device: StorageDevice,
    *,
    performance: bool = False,
    root: Path | None = None,
    settings: VhdxProbeSettings | None = None,
    runner: DiskPartVhdxRunner | None = None,
    name_factory: Callable[[], str] | None = None,
    cancel_event: threading.Event | None = None,
    elevation_checker: Callable[[], bool | None] | None = None,
    diagnostic_callback: Callable[[str], None] | None = None,
) -> VhdxProbeResult:
    active_settings = settings or VhdxProbeSettings()
    active_runner = runner or DiskPartVhdxRunner(
        diagnostic_callback=diagnostic_callback
    )
    filesystem = ", ".join(device.filesystem_types) or "Unknown"
    source_identity = _device_identity(device)
    slot = device.slot or 0
    initial_blocker = _device_blocker(device)
    if initial_blocker:
        return _failure(
            slot,
            source_identity,
            "",
            filesystem,
            initial_blocker,
            "Not started",
            "Not needed",
            status=UNSUPPORTED,
        )
    elevated = (elevation_checker or windows_elevation_status)()
    if elevated is not True:
        if elevated is False:
            return _failure(
                slot,
                source_identity,
                "",
                filesystem,
                ADMINISTRATOR_MESSAGE,
                "Not started",
                "Not needed",
                status=NEEDS_ADMINISTRATOR,
                details="Windows elevation preflight returned non-elevated.",
            )
        return _failure(
            slot,
            source_identity,
            "",
            filesystem,
            "Windows could not determine whether the application has Administrator privileges. The VHDX probe was not started.",
            "Not started",
            "Not needed",
            status=UNKNOWN,
            details="Windows elevation preflight was unavailable or failed.",
        )
    # The supplied device is the immutable pre-confirmation authorization.
    # An injected root may only select the same proven volume (tests inject the
    # read-only proof adapter as well as their filesystem/runner adapters).
    try:
        host_target = HostWriteTarget(device)
        host_target.revalidate()
        if root is not None and root != host_target.root:
            raise VhdxProbeError("Requested root differs from the authorized USB volume.")
        drive_root = host_target.root
        if isinstance(active_runner, DiskPartVhdxRunner):
            active_runner.before_host_write = lambda _path: host_target.revalidate()
    except Exception as error:
        return _failure(slot, source_identity, "", filesystem, str(error), "Not started", "Not needed")
    if not drive_root.exists() or not drive_root.is_dir():
        return _failure(slot, source_identity, "", filesystem, f"Mounted drive is unavailable: {drive_root}", "Not started", "Not needed")
    required = active_settings.vhdx_size_bytes + active_settings.free_space_reserve_bytes
    if performance:
        required += active_settings.benchmark_settings.file_size_bytes * 2
    try:
        free = shutil.disk_usage(drive_root).free
    except OSError as error:
        return _failure(slot, source_identity, "", filesystem, f"Could not read free space: {error}", "Not started", "Not needed")
    if free < required:
        return _failure(
            slot,
            source_identity,
            "",
            filesystem,
            f"Insufficient free space: {required / MEBIBYTE:.0f} MiB required; {free / MEBIBYTE:.0f} MiB available.",
            "Not started",
            "Not needed",
        )

    folder = drive_root / TEST_FOLDER_NAME
    created_folder = False
    token = (name_factory or (lambda: uuid.uuid4().hex))()
    path = folder / f"probe-{token}.vhdx"
    attach_attempted = False
    attach_status = "Not attached"
    cleanup_status = "Pending"
    disk_info: VhdxDiskInfo | None = None
    comparison: VhdxBenchmarkComparison | None = None
    owns_path = False
    created_file: OwnedTemporaryFile | None = None
    attachment = None
    creation_completed = False
    deletion_proven = False
    creation_attempted = False
    operation_error: str | None = None
    operation_details = ""
    failure_status = PROBE_FAILED
    detach_error: str | None = None
    delete_error: str | None = None

    def remember_created_file(created_path: Path) -> None:
        nonlocal created_file, creation_completed, owns_path, attachment
        if created_path != path or creation_completed:
            raise VhdxProbeError(
                "Conflicting creation receipt; original cleanup identity was not replaced.",
                details=f"Expected one receipt for {path}; received {created_path}.",
            )
        creation_completed = True
        try:
            created_file = OwnedTemporaryFile(created_path)
        except Exception as error:
            raise VhdxProbeError(
                "Creation-time file identity is UNPROVEN; automatic deletion is forbidden.",
                details=str(error),
            ) from error
        owns_path = True
        capture = getattr(active_runner, "capture_probe_attachment", None)
        if not callable(capture):
            raise VhdxProbeError("Runner cannot retain exact probe attachment ownership.")
        attachment = capture(path, created_file)

    try:
        folder_preexisted = folder.exists()
        if folder_preexisted and (
            folder.is_symlink()
            or (hasattr(folder, "is_junction") and folder.is_junction())
        ):
            raise VhdxProbeError(
                f"Refusing redirected VHDX test folder: {folder}"
            )
        host_target.revalidate()
        folder.mkdir(exist_ok=True)
        created_folder = not folder_preexisted
        if path.exists():
            raise VhdxProbeError(f"Refusing to overwrite existing test file: {path}")
        creation_attempted = True
        if cancel_event is not None and cancel_event.is_set():
            raise VhdxProbeError("VHDX probe cancelled before create/attach.")
        host_target.revalidate()
        combined_create_attach = getattr(active_runner, "create_and_attach", None)
        if callable(combined_create_attach):
            # This records a potentially mutating attempt, never permission to
            # detach. A failed combined script can leave an unknown attachment.
            attach_attempted = True
            attach_status = "Attachment attempted; identity not yet confirmed"
            disk_info = combined_create_attach(
                path,
                active_settings.vhdx_size_bytes,
                prepare_filesystem=False,
                created_file_callback=remember_created_file,
            )
        else:
            active_runner.create(
                path, active_settings.vhdx_size_bytes,
                created_file_callback=remember_created_file,
            )
            if not path.exists():
                raise VhdxProbeError(
                    "VHDX creation command completed but the file was not found."
                )
            if created_file is None:
                raise VhdxProbeError("Creation did not return exact file ownership evidence.")
            attach_attempted = True
            attach_status = "Attachment attempted; identity not yet confirmed"
            disk_info = active_runner.attach(path, prepare_filesystem=False)
        if created_file is None or attachment is None:
            raise VhdxProbeError("Missing original file/attachment ownership receipt.")
        attachment.confirm(disk_info)
        attach_status = f"Attached as Disk {disk_info.disk_number}"
        if disk_info.bus_type.casefold() != "file backed virtual":
            raise VhdxProbeError(
                f"Attached disk reported unexpected BusType {disk_info.bus_type!r}."
            )
        if performance:
            prepare = getattr(active_runner, "prepare_performance_filesystem", None)
            if not callable(prepare):
                raise VhdxProbeError("Runner cannot prepare performance tests after attachment confirmation.")
            disk_info = prepare(path, disk_info, attachment)
            if not disk_info.volume_root:
                raise VhdxProbeError("The temporary VHDX filesystem did not return a verified volume GUID path.")
            comparison = _benchmark_comparison(
                device,
                drive_root,
                Path(disk_info.volume_root),
                active_settings.benchmark_settings,
                cancel_event,
                lambda: active_runner.benchmark_target(path, Path(disk_info.volume_root)),
                host_target.revalidate,
            )
    except VhdxProbeError as error:
        operation_error = str(error)
        operation_details = error.details
        if error.operation_not_started and created_file is None:
            attach_attempted = False
        failure_status = (
            NEEDS_ADMINISTRATOR
            if error.needs_administrator
            else UNKNOWN if error.unavailable
            else PROBE_FAILED
        )
    except Exception as error:
        operation_error = "The temporary VHDX probe failed unexpectedly."
        operation_details = repr(error)
    finally:
        if attach_attempted:
            try:
                if created_file is None or attachment is None:
                    raise VhdxProbeError("No original file/attachment receipt; detach is forbidden.")
                attachment.detach()
                attach_status += "; detached"
            except Exception as error:
                detach_error = f"UNPROVEN / INCOMPLETE: {error}"
                operation_details = "\n".join(
                    item
                    for item in (
                        operation_details,
                        getattr(error, "details", "") or str(error),
                    )
                    if item
                )
                failure_status = PROBE_FAILED
        if attachment is not None:
            try:
                attachment.close()
            except Exception as error:
                detach_error = f"UNPROVEN / INCOMPLETE: {error}"
                failure_status = PROBE_FAILED
        if detach_error:
            operation_details += (
                f"\nCleanup expected file identity: {created_file.identity if created_file else None!r}"
                f"\nCleanup attachment receipt: {attachment.receipt if attachment else None!r}"
            )
        if created_file is not None and detach_error is None:
            try:
                created_file.delete()
                deletion_proven = True
            except Exception as error:
                delete_error = f"UNPROVEN / INCOMPLETE: {error}"
                operation_details += f"\nCleanup expected identity: {created_file.identity!r}\n{delete_error}"
                failure_status = PROBE_FAILED
        elif created_file is None and (
            creation_completed or (creation_attempted and os.path.lexists(path))
        ):
            delete_error = "UNPROVEN / INCOMPLETE: no creation-time file identity; path was not deleted."
            operation_details += f"\nCleanup unproven at {path}; no creation receipt. File may remain or have moved."
            failure_status = PROBE_FAILED
        if created_file is not None:
            try:
                created_file.close()
            except Exception as error:
                delete_error = f"UNPROVEN / INCOMPLETE: {error}"
                failure_status = PROBE_FAILED
        try:
            if delete_error is None and created_folder and folder.exists() and not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass

    runner_details = getattr(active_runner, "diagnostic_details", "")
    operation_details = "\n\n".join(
        item
        for index, item in enumerate((operation_details, runner_details))
        if item and item not in (operation_details, runner_details)[:index]
    )

    ambiguous_creation_residue = creation_attempted and not owns_path and os.path.lexists(path)
    leftover = str(path) if detach_error or delete_error or (owns_path and (not deletion_proven or os.path.lexists(path))) or ambiguous_creation_residue else None
    if detach_error:
        cleanup_status = f"FAILED to detach: {detach_error}"
    elif delete_error or leftover:
        cleanup_status = f"FAILED to delete: {delete_error or 'file remains'}"
    elif owns_path:
        cleanup_status = "Detached and temporary file deleted"
    else:
        cleanup_status = "No temporary file created"
    blockers = [item for item in (operation_error, detach_error, delete_error) if item]
    # Report the existing immutable receipt for durable recovery authorization.
    # This does not change ownership capture, validation, or deletion behavior.
    cleanup_identity = None
    if created_file is not None:
        identity = created_file.identity
        cleanup_identity = {
            "canonical_path": identity.canonical_path,
            "volume": identity.volume, "file_id": identity.file_id.hex(),
            "legacy_volume": identity.legacy_volume,
            "legacy_index": identity.legacy_index, "created": identity.created,
        }
    if leftover:
        blockers.append(
            "Cleanup requires review; the original artifact may remain or have moved: "
            f"{leftover}"
        )
    if blockers:
        return VhdxProbeResult(
            slot=slot,
            status=failure_status,
            vhdx_path=str(path),
            attach_status=attach_status,
            virtual_disk=disk_info,
            cleanup_status=cleanup_status,
            filesystem=filesystem,
            explanation=blockers[0],
            blockers=tuple(blockers),
            leftover_path=leftover,
            benchmark=comparison,
            source_identity=source_identity,
            diagnostic_details=operation_details,
            cleanup_identity=cleanup_identity,
            cleanup_attachment_identity=attachment.receipt if attachment is not None else None,
        )
    if disk_info is None:
        return _failure(slot, source_identity, str(path), filesystem, "No virtual disk information was returned.", attach_status, cleanup_status)
    if disk_info.can_pool is False:
        status, explanation = _rejected_probe_assessment(
            disk_info, active_settings.vhdx_size_bytes
        )
    elif disk_info.can_pool is None:
        status = UNKNOWN
        explanation = (
            getattr(active_runner, "storage_inspection_warning", "")
            or "Windows did not report Storage Spaces CanPool for the temporary virtual disk."
        )
    else:
        status = SUPPORTED
        explanation = "Temporary VHDX creation, attach, Storage Spaces detection, detach, and cleanup succeeded."
    return VhdxProbeResult(
        slot=slot,
        status=status,
        vhdx_path=str(path),
        attach_status=attach_status,
        virtual_disk=disk_info,
        cleanup_status=cleanup_status,
        filesystem=filesystem,
        explanation=explanation,
        benchmark=comparison,
        source_identity=source_identity,
        diagnostic_details=operation_details,
        cleanup_identity=cleanup_identity,
        cleanup_attachment_identity=attachment.receipt if attachment is not None else None,
    )


def _device_blocker(device: StorageDevice) -> str | None:
    if device.is_system_disk is True or device.is_boot_disk is True:
        return "The selected USB disk is a Windows system or boot disk and is forbidden."
    if device.is_system_disk is None or device.is_boot_disk is None:
        return "Windows could not prove that the selected USB disk is not a system or boot disk."
    if not device.is_connected:
        return "The selected USB disk is disconnected."
    if not device.drive_letters:
        return "The selected USB disk has no mounted filesystem."
    if device.is_read_only is True:
        return "The selected USB disk is read-only."
    return None


def windows_elevation_status() -> bool | None:
    """Return the Windows Administrator-token state without changing it."""
    if os.name != "nt":
        return None
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return None


def _device_identity(device: StorageDevice) -> str:
    return (
        device.storage_unique_id
        or device.container_id
        or device.pnp_device_id
        or device.device_path
        or ""
    )


def _benchmark_comparison(
    device: StorageDevice,
    direct_root: Path,
    vhdx_root: Path,
    settings: BenchmarkSettings,
    cancel_event: threading.Event | None,
    target_guard,
    before_host_write=None,
) -> VhdxBenchmarkComparison:
    slot = device.slot or 0
    with target_guard() as before_write:
        if not callable(before_write):
            raise VhdxProbeError("Missing exact VHDX pre-write revalidation.")
        before_write()
        direct = run_benchmark(
            direct_root,
            slot,
            str(direct_root),
            settings=settings,
            cancel_event=cancel_event,
            before_write=before_host_write,
        )
        # Direct measurements can take minutes; their pre-existing observation
        # must never authorize the later virtual write.
        before_write()
        virtual = run_benchmark(
            vhdx_root,
            slot,
            str(vhdx_root),
            settings=settings,
            cancel_event=cancel_event,
            before_write=before_write,
        )
    return VhdxBenchmarkComparison(
        direct.sequential_read_mbps,
        direct.sequential_write_mbps,
        direct.sustained_write_mbps,
        virtual.sequential_read_mbps,
        virtual.sequential_write_mbps,
        virtual.sustained_write_mbps,
    )


def _physical_disk_query_script(source_expression: str) -> str:
    return f"""
$physicalDisks = {source_expression}
@(
    $physicalDisks | ForEach-Object {{
        [PSCustomObject]@{{
            DeviceId = [string]$_.DeviceId
            FriendlyName = [string]$_.FriendlyName
            UniqueId = [string]$_.UniqueId
            ObjectId = [string]$_.ObjectId
            BusType = [string]$_.BusType
            MediaType = [string]$_.MediaType
            CanPool = $_.CanPool
            Size = $_.Size
            CannotPoolReason = @($_.CannotPoolReason | ForEach-Object {{ [string]$_ }})
            OtherCannotPoolReasonDescription = [string]$_.OtherCannotPoolReasonDescription
            HealthStatus = [string]$_.HealthStatus
            OperationalStatus = [string]$_.OperationalStatus
        }}
    }}
) | ConvertTo-Json -Depth 3 -Compress
"""


def _storage_physical_disks(
    raw: str,
    provider: str,
) -> list[_StoragePhysicalDisk]:
    if not raw.strip():
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise VhdxProbeError(
            f"{provider} returned invalid JSON capability data.",
            details=raw,
        ) from error
    records = payload if isinstance(payload, list) else [payload]
    candidates: list[_StoragePhysicalDisk] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise VhdxProbeError(
                f"{provider} returned an invalid physical-disk record."
            )
        candidates.append(
            _StoragePhysicalDisk(
                provider=provider,
                device_id=str(record.get("DeviceId") or ""),
                friendly_name=str(record.get("FriendlyName") or ""),
                unique_id=str(record.get("UniqueId") or ""),
                object_id=str(record.get("ObjectId") or ""),
                bus_type=str(record.get("BusType") or "Unknown"),
                media_type=str(record.get("MediaType") or "Unknown"),
                can_pool=_optional_bool(record.get("CanPool")),
                size_bytes=_positive_size(record.get("Size")),
                cannot_pool_reasons=_pool_reasons(record.get("CannotPoolReason")),
                other_cannot_pool_reason_description=str(
                    record.get("OtherCannotPoolReasonDescription") or ""
                ),
                health_status=str(record.get("HealthStatus") or "Unknown"),
                operational_status=str(
                    record.get("OperationalStatus") or "Unknown"
                ),
            )
        )
    return candidates


def _matches_verified_virtual_disk(
    disk: VhdxDiskInfo,
    candidate: _StoragePhysicalDisk,
) -> bool:
    device_number_match = candidate.device_id.strip() == str(disk.disk_number)
    if not _is_file_backed_virtual(candidate.bus_type):
        return False
    if disk.size_is_exact and disk.size_bytes is not None and candidate.size_bytes is not None:
        if disk.size_bytes != candidate.size_bytes:
            return False
    identity = _identity_token(disk.storage_unique_id)
    candidate_identity = _identity_token(candidate.unique_id)
    if identity and candidate_identity:
        return identity == candidate_identity
    # Legacy Win32 identity is a PnP path, not Storage UniqueId. Require both
    # disk number and observed size when no comparable Storage identity exists.
    return (
        device_number_match and disk.size_is_exact and disk.size_bytes is not None
        and disk.size_bytes == candidate.size_bytes
    )


def _resolve_storage_match(
    disk: VhdxDiskInfo,
    matches: list[_StoragePhysicalDisk],
) -> tuple[VhdxDiskInfo, str]:
    identities = {_identity_token(item.unique_id) for item in matches if item.unique_id}
    providers = [item.provider for item in matches]
    if len(identities) > 1 or len(providers) != len(set(providers)):
        return disk, "multiple physical-disk objects matched; identity is ambiguous"
    values = {candidate.can_pool for candidate in matches if candidate.can_pool is not None}
    if len(values) > 1:
        return disk, "matching providers returned conflicting values"
    can_pool = next(iter(values), None)
    selected = next(
        (candidate for candidate in matches if candidate.can_pool is can_pool),
        matches[0] if matches else None,
    )
    if selected is None:
        return disk, "no provider object safely matched the verified VHDX"
    resolved = VhdxDiskInfo(
        disk_number=disk.disk_number,
        identity=selected.unique_id or selected.object_id or disk.identity,
        bus_type=(
            selected.bus_type
            if selected.bus_type.casefold() == "file backed virtual"
            else disk.bus_type
        ),
        media_type=selected.media_type or disk.media_type,
        can_pool=can_pool,
        operational_status=selected.operational_status or disk.operational_status,
        health_status=selected.health_status or disk.health_status,
        volume_root=disk.volume_root,
        size_bytes=selected.size_bytes or disk.size_bytes,
        cannot_pool_reasons=tuple(dict.fromkeys(
            reason for candidate in matches for reason in candidate.cannot_pool_reasons
            if candidate.can_pool is False
        )),
        other_cannot_pool_reason_description="; ".join(dict.fromkeys(
            candidate.other_cannot_pool_reason_description for candidate in matches
            if candidate.can_pool is False and candidate.other_cannot_pool_reason_description
        )),
        storage_unique_id=disk.storage_unique_id or selected.unique_id,
        size_is_exact=selected.size_bytes is not None or disk.size_is_exact,
        storage_device_id=selected.device_id,
        storage_object_id=selected.object_id,
        friendly_name=selected.friendly_name,
    )
    return resolved, (
        "matched provider object has no CanPool value"
        if can_pool is None
        else f"matched by {selected.provider}"
    )


def _identity_token(value: str) -> str:
    """Compare Windows Storage IDs across inventory and confirmed VHDX evidence."""
    text = value.strip().casefold()
    try:
        identifier = uuid.UUID(text)
    except ValueError:
        return text
    # Get-Disk can emit 32 hex digits; the PowerShell guard emits a dashed GUID.
    # Only standard spellings are equivalent. Other provider IDs retain punctuation.
    dashed = str(identifier)
    return dashed if text in (identifier.hex, dashed, "{" + dashed + "}") else text


def _is_file_backed_virtual(value: str) -> bool:
    return value.strip().casefold() in {"file backed virtual", "15"}


def _positive_size(value: Any) -> int | None:
    try:
        size = int(value)
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None


def _pool_reasons(value: Any) -> tuple[str, ...]:
    values = value if isinstance(value, list) else [value]
    reasons = []
    for item in values:
        if item is None or not str(item).strip():
            continue
        text = str(item).strip()
        if text.isdigit():
            code = int(text)
            text = f"{_CANNOT_POOL_REASONS.get(code, 'Unrecognized reason')} ({code})"
        reasons.append(text)
    return tuple(dict.fromkeys(reasons))


def _rejected_probe_assessment(disk: VhdxDiskInfo, requested_size: int) -> tuple[str, str]:
    size = disk.size_bytes or requested_size
    reason = disk.pool_rejection_details
    summary = (
        f"Windows reported CanPool=False for this {size / MEBIBYTE:g} MiB "
        f"temporary VHDX. {reason} "
    )
    insufficient = any("insufficient capacity" in item.casefold()
                       for item in disk.cannot_pool_reasons)
    if size < MIN_ELIGIBILITY_PROBE_BYTES:
        return UNKNOWN, summary + (
            "This size-limited probe is inconclusive for larger VHDX files; "
            "a separate 8 GiB test on NTFS is needed to assess their eligibility."
        )
    if insufficient:
        return UNKNOWN, summary + (
            "This capacity-related rejection is inconclusive for other VHDX "
            "configurations; inspect the required capacity and allocation before retrying."
        )
    if not disk.cannot_pool_reasons or all(
        item.casefold() in {"unknown", "unknown (0)"} for item in disk.cannot_pool_reasons
    ):
        return UNKNOWN, summary + "The rejection reason must be established before judging backend support."
    return UNSUPPORTED, summary + (
        "This result applies to the tested disk in its current state; "
        "it does not establish that every VHDX configuration is unsupported."
    )


def _first_diagnostic_line(value: str) -> str:
    return next((line.strip() for line in value.splitlines() if line.strip()), "Unknown error")


def _failure(
    slot: int,
    source_identity: str,
    path: str,
    filesystem: str,
    message: str,
    attach_status: str,
    cleanup_status: str,
    *,
    status: str = PROBE_FAILED,
    details: str = "",
) -> VhdxProbeResult:
    return VhdxProbeResult(
        slot,
        status,
        path,
        attach_status,
        None,
        cleanup_status,
        filesystem,
        message,
        (message,),
        source_identity=source_identity,
        diagnostic_details=details,
    )


def _disk_records(raw: str) -> dict[int, VhdxDiskInfo]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise VhdxProbeError(
            "Windows returned invalid disk inventory data.",
            details=raw,
        ) from error
    records = payload if isinstance(payload, list) else [payload]
    disks: dict[int, VhdxDiskInfo] = {}
    for record in records:
        if not isinstance(record, Mapping):
            raise VhdxProbeError("Windows returned an invalid disk inventory record.")
        disk = _disk_info_from_record(record)
        disks[disk.disk_number] = disk
    return disks


def _disk_info_from_record(record: Mapping[str, Any]) -> VhdxDiskInfo:
    try:
        number = int(record["disk_number"])
    except (KeyError, TypeError, ValueError) as error:
        raise VhdxProbeError("The attached VHDX disk number was unavailable.") from error
    return VhdxDiskInfo(
        disk_number=number,
        identity=str(record.get("identity") or "Unknown"),
        bus_type=str(record.get("bus_type") or "Unknown"),
        media_type=str(record.get("media_type") or "Unknown"),
        can_pool=_optional_bool(record.get("can_pool")),
        operational_status=str(record.get("operational_status") or "Unknown"),
        health_status=str(record.get("health_status") or "Unknown"),
        volume_root=str(record["volume_root"]) if record.get("volume_root") else None,
        size_bytes=_positive_size(record.get("size_bytes")),
        storage_unique_id=str(record.get("storage_unique_id") or ""),
        size_is_exact=record.get("size_is_exact") is not False,
    )


def _clean_process_output(stdout: bytes, stderr: bytes) -> str:
    return "\n".join(
        item
        for item in (
            _clean_output_stream(stdout),
            _clean_output_stream(stderr),
        )
        if item
    ).strip()


def _clean_output_stream(raw: bytes) -> str:
    text = _decode_process_output(raw)
    return _clean_clixml(text) if text else ""


def _decode_process_output(raw: bytes) -> str:
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:32]:
        return raw.decode("utf-16", errors="replace").lstrip("\ufeff").strip()
    return raw.decode("utf-8", errors="replace").lstrip("\ufeff").strip()


def _clean_clixml(text: str) -> str:
    marker = "#< CLIXML"
    if marker not in text:
        return text
    payload = text.split(marker, 1)[1].strip()
    xml_start = payload.find("<Objs")
    plain_text = payload[:xml_start].strip() if xml_start >= 0 else payload
    xml_text = payload[xml_start:] if xml_start >= 0 else ""
    messages: list[str] = []
    if plain_text:
        messages.append(_decode_powershell_text(plain_text))
    if not xml_text:
        return "\n".join(item for item in messages if item)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        fallback = re.sub(r"<[^>]+>", " ", xml_text)
        fallback = " ".join(_decode_powershell_text(fallback).split())
        if fallback:
            messages.append(fallback)
        return "\n".join(item for item in messages if item) or (
            "PowerShell returned unreadable encoded diagnostic output."
        )
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == "S" and element.text:
            decoded = _decode_powershell_text(element.text)
            if decoded and decoded not in messages:
                messages.append(decoded)
    return "\n".join(messages) or "PowerShell returned unreadable encoded diagnostic output."


def _decode_powershell_text(text: str) -> str:
    return re.sub(
        r"_x([0-9A-Fa-f]{4})_",
        lambda match: chr(int(match.group(1), 16)),
        html.unescape(text),
    ).strip()


def _requires_elevation(value: object) -> bool:
    if getattr(value, "winerror", None) == 740:
        return True
    text = str(value).casefold()
    return any(
        marker in text
        for marker in (
            "winerror 740",
            "requires elevation",
            "requested operation requires elevation",
        )
    )


def _render_diskpart_script(commands: tuple[str, ...]) -> str:
    if not commands:
        raise VhdxProbeError("Refusing to run an empty DiskPart script.")
    rendered: list[str] = []
    for command in commands:
        clean = command.strip()
        if not clean or any(character in clean for character in ("\r", "\n")):
            raise VhdxProbeError("A DiskPart command contains invalid line breaks.")
        if clean.casefold() == "exit":
            continue
        rendered.append(clean)
    rendered.append("exit")
    return "\r\n".join(rendered) + "\r\n"


def _looks_like_diskpart_help(output: str) -> bool:
    normalized = output.casefold()
    help_markers = (
        "active      - marks the current partition as active",
        "assign      - assigns a drive letter",
        "create      - creates a volume, partition or virtual disk",
        "select      - shifts the focus to an object",
        "commands:",
    )
    marker_count = sum(marker in normalized for marker in help_markers)
    command_list_count = len(
        re.findall(
            r"(?im)^\s*(?:active|add|assign|attributes|attach|automount|break|clean|compact|convert|create|delete|detail|detach|exit|extend|filesystems|format|gpt|help|import|inactive|list|merge|online|offline|recover|remove|repair|rescan|retain|san|select|setid|shrink|uniqueid)\s+-",
            output,
        )
    )
    return command_list_count >= 5 or marker_count >= 2 or (
        "microsoft diskpart" in normalized
        and "list of commands" in normalized
    )


def _looks_like_diskpart_error(output: str) -> bool:
    normalized = output.casefold()
    return any(
        marker in normalized
        for marker in (
            "diskpart has encountered an error",
            "virtual disk service error",
            "the arguments specified for this command are not valid",
            "there is no virtual disk selected",
            "the system cannot find the file specified",
        )
    )


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.casefold() in {"true", "false"}:
        return value.casefold() == "true"
    return None


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _diskpart_quote(value: str) -> str:
    if any(character in value for character in ('"', "\r", "\n")):
        raise VhdxProbeError("The temporary VHDX path contains unsupported characters.")
    return f'"{value}"'
