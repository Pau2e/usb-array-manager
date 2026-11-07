from __future__ import annotations

import base64
import json
import re
import subprocess
from collections.abc import Mapping
from typing import Any

from usb_array_manager.services.application_logging import logged_operation, run_logged

from usb_array_manager.models.storage_device import HostVolume, StorageDevice


class DeviceDetectionError(RuntimeError):
    """Raised when Windows device inventory cannot be queried or parsed."""


_POWERSHELL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$canReadPnpProperties = $null -ne (
    Get-Command -Name Get-PnpDeviceProperty -ErrorAction SilentlyContinue
)

# The Storage provider can be unavailable or broken on otherwise working systems.
# Missing provider data is handled per field instead of failing the whole USB scan.
$physicalDisks = @()
$physicalQueryError = $null
try {
    $physicalDisks = @(Get-PhysicalDisk -ErrorAction Stop)
}
catch {
    $physicalDisks = @()
    $physicalQueryError = $_.Exception.Message
}

$storageDisks = @()
$diskQueryError = $null
try {
    $storageDisks = @(Get-Disk -ErrorAction Stop)
}
catch {
    $storageDisks = @()
    $diskQueryError = $_.Exception.Message
}

$systemDrive = $null
$storageVolumes = @()
$volumeQueryError = $null
try { $storageVolumes = @(Get-Volume -ErrorAction Stop) }
catch { $storageVolumes = @(); $volumeQueryError = $_.Exception.Message }
$hostVolumes = @()
try { $hostVolumes = @(Get-CimInstance -ClassName Win32_Volume -ErrorAction Stop) }
catch { $hostVolumes = @() }
try {
    $systemDrive = (Get-CimInstance -ClassName Win32_OperatingSystem).SystemDrive
}
catch {
    $systemDrive = $null
}

function Get-NormalizedIdentityText {
    param([object]$Value)

    if ($null -eq $Value) {
        return ''
    }

    return (([string]$Value -replace '[\x00-\x1F\x7F]', '').Trim().ToUpperInvariant())
}

function Get-RawCimValue($obj, $name) {
    if ($null -ne $obj -and $obj.CimInstanceProperties) {
        $p = $obj.CimInstanceProperties[$name]
        if ($null -ne $p) { return $p.Value }
    }
    return $null
}
function Get-HealthView($obj) {
    if ($null -eq $obj) { return $null }
    [PSCustomObject]@{
        health_value = $obj.HealthStatus
        health_cim_raw = (Get-RawCimValue $obj 'HealthStatus')
        operational_value = @($obj.OperationalStatus)
        operational_cim_raw = @(Get-RawCimValue $obj 'OperationalStatus')
    }
}

function Find-PhysicalDisk {
    param(
        [object]$Disk,
        [object[]]$PhysicalDisks
    )

    $numberMatches = @(
        $PhysicalDisks | Where-Object {
            ([string]$_.DeviceId -eq [string]$Disk.Index) -and
            (($null -eq $_.Size) -or ([UInt64]$_.Size -eq [UInt64]$Disk.Size))
        }
    )
    if ($numberMatches.Count -eq 1) {
        return $numberMatches[0]
    }

    $serial = Get-NormalizedIdentityText $Disk.SerialNumber
    if ($serial) {
        $serialMatches = @(
            $PhysicalDisks | Where-Object {
                (Get-NormalizedIdentityText $_.SerialNumber) -eq $serial -and
                (($null -eq $_.Size) -or ([UInt64]$_.Size -eq [UInt64]$Disk.Size))
            }
        )
        if ($serialMatches.Count -eq 1) {
            return $serialMatches[0]
        }
    }

    return $null
}

$devices = @(
    Get-CimInstance -ClassName Win32_DiskDrive |
        Where-Object {
            $_.InterfaceType -eq 'USB' -or $_.PNPDeviceID -like 'USB*'
        } |
        ForEach-Object {
            $disk = $_
            $usbDeviceId = $null
            $containerId = $null
            $locationPaths = @()
            $physicalDisk = Find-PhysicalDisk $disk $physicalDisks
            $storageDiskMatches = @(
                $storageDisks | Where-Object { [string]$_.Number -eq [string]$disk.Index }
            )
            $storageDisk = $storageDiskMatches | Select-Object -First 1

            if ($canReadPnpProperties) {
                try {
                    $parentProperty = Get-PnpDeviceProperty `
                        -InstanceId $disk.PNPDeviceID `
                        -KeyName 'DEVPKEY_Device_Parent' `
                        -ErrorAction Stop
                    $usbDeviceId = $parentProperty.Data

                    $identityProperties = @(
                        Get-PnpDeviceProperty `
                            -InstanceId $usbDeviceId `
                            -KeyName @(
                                'DEVPKEY_Device_ContainerId',
                                'DEVPKEY_Device_LocationPaths'
                            ) `
                            -ErrorAction Stop
                    )
                    $containerId = (
                        $identityProperties |
                            Where-Object KeyName -eq 'DEVPKEY_Device_ContainerId' |
                            Select-Object -First 1 -ExpandProperty Data
                    )
                    $locationPaths = @(
                        $identityProperties |
                            Where-Object KeyName -eq 'DEVPKEY_Device_LocationPaths' |
                            Select-Object -First 1 -ExpandProperty Data
                    )
                }
                catch {
                    # Some USB bridges do not expose a readable parent property.
                }
            }

            $partitions = @(
                Get-CimAssociatedInstance -InputObject $disk `
                    -Association Win32_DiskDriveToDiskPartition `
                    -ResultClassName Win32_DiskPartition
            )
            $logicalDisks = @(
                $partitions | ForEach-Object {
                    Get-CimAssociatedInstance -InputObject $_ `
                        -Association Win32_LogicalDiskToPartition `
                        -ResultClassName Win32_LogicalDisk
                }
            )
            $letters = @(
                $logicalDisks | Where-Object { $_.DeviceID } |
                    Select-Object -ExpandProperty DeviceID -Unique | Sort-Object
            )
            $fileSystems = @(
                $logicalDisks | Where-Object { $_.FileSystem } |
                    Select-Object -ExpandProperty FileSystem -Unique | Sort-Object
            )

            [PSCustomObject]@{
                model          = $disk.Model
                serial_number  = $disk.SerialNumber
                capacity_bytes = $disk.Size
                drive_letters  = $letters
                device_path    = $disk.DeviceID
                pnp_device_id  = $disk.PNPDeviceID
                usb_device_id  = $usbDeviceId
                bus_type       = if ($physicalDisk) { $physicalDisk.BusType } else { $disk.InterfaceType }
                media_type     = if ($physicalDisk) { $physicalDisk.MediaType } else { $disk.MediaType }
                can_pool       = if ($physicalDisk) { $physicalDisk.CanPool } else { $null }
                health_status  = if ($physicalDisk) { $physicalDisk.HealthStatus } else { $disk.Status }
                health_diagnostics = [PSCustomObject]@{
                    source = if ($physicalDisk) { 'Get-PhysicalDisk.HealthStatus' } else { 'Win32_DiskDrive.Status' }
                    selected_raw = if ($physicalDisk) { $physicalDisk.HealthStatus } else { $disk.Status }
                    win32_status = $disk.Status
                    get_disk = (Get-HealthView $storageDisk)
                    get_disk_size = $storageDisk.Size
                    get_disk_number = $storageDisk.Number
                    get_disk_match_count = $storageDiskMatches.Count
                    get_disk_error = $diskQueryError
                    get_physical_disk_error = $physicalQueryError
                    physical_selection = 'number+exact-size, then serial+exact-size; no relaxed matching'
                    win32_size = $disk.Size
                    physical_candidates = @($physicalDisks | Where-Object {
                        [string]$_.DeviceId -eq [string]$disk.Index -or
                        ((Get-NormalizedIdentityText $_.SerialNumber) -and
                         (Get-NormalizedIdentityText $_.SerialNumber) -eq (Get-NormalizedIdentityText $disk.SerialNumber))
                    } | ForEach-Object { [PSCustomObject]@{
                        device_id=$_.DeviceId; size=$_.Size; size_matches=($_.Size -eq $disk.Size)
                        health=(Get-HealthView $_)
                    } })
                }
                storage_unique_id = if ($physicalDisk) { $physicalDisk.UniqueId } else { $null }
                storage_unique_id_format = if ($physicalDisk) { $physicalDisk.UniqueIdFormat } else { $null }
                container_id   = $containerId
                location_paths = $locationPaths
                disk_number    = $disk.Index
                is_removable   = if ($disk.MediaType) { $disk.MediaType -match 'Removable' } else { $null }
                is_boot_disk   = if ($storageDisk) {
                    $storageDisk.IsBoot
                } else {
                    @($partitions | Where-Object { $_.BootPartition }).Count -gt 0
                }
                is_system_disk = if ($storageDisk) {
                    $storageDisk.IsSystem
                } elseif ($systemDrive) {
                    @($logicalDisks | Where-Object { $_.DeviceID -eq $systemDrive }).Count -gt 0
                } else {
                    $null
                }
                is_read_only   = if ($storageDisk) { $storageDisk.IsReadOnly } else { $null }
                is_offline     = if ($storageDisk) { $storageDisk.IsOffline } else { $null }
                partition_count = $partitions.Count
                partition_style = if ($storageDisk) { $storageDisk.PartitionStyle } else { $null }
                filesystem_types = $fileSystems
                host_volumes = @($logicalDisks | ForEach-Object {
                    $logical = $_
                    $matches = @($hostVolumes | Where-Object { $_.DriveLetter -eq $logical.DeviceID })
                    # Keep every match: ambiguity is rejected by the production planner.
                    foreach ($volume in $matches) {
                        $sv = @($storageVolumes | Where-Object { $_.Path -eq $volume.DeviceID })
                        [PSCustomObject]@{
                            identity = $volume.DeviceID
                            drive_letter = $logical.DeviceID
                            filesystem = $volume.FileSystem
                            capacity_bytes = $volume.Capacity
                            free_bytes = $volume.FreeSpace
                            is_system = $volume.SystemVolume
                            is_boot = $volume.BootVolume
                            health_status = $(
                                if ($sv.Count -eq 1) { [string]$sv[0].HealthStatus }
                                else { [string]$volume.Status }
                            )
                            health_diagnostics = [PSCustomObject]@{
                                source = if ($sv.Count -eq 1) { 'Get-Volume.HealthStatus' } else { 'Win32_Volume.Status' }
                                selected_raw = if ($sv.Count -eq 1) { [string]$sv[0].HealthStatus } else { [string]$volume.Status }
                                storage_match_count = $sv.Count
                                storage = if ($sv.Count -eq 1) { Get-HealthView $sv[0] } else { $null }
                                storage_query_error = $volumeQueryError
                                win32_status = $volume.Status
                                dirty_bit_set = $volume.DirtyBitSet
                                logical_disk_dirty = $logical.VolumeDirty
                                file_system = $volume.FileSystem
                                file_system_type_raw = if ($sv.Count -eq 1) { Get-RawCimValue $sv[0] 'FileSystemType' } else { $null }
                                drive_letter = $logical.DeviceID
                                automount = $volume.Automount
                            }
                        }
                    }
                })
                operational_status = if ($storageDisk) { $storageDisk.OperationalStatus } else { $disk.Status }
            }
        }
)

ConvertTo-Json -InputObject $devices -Depth 8 -Compress
"""

_VID_PID_PATTERN = re.compile(
    r"VID_([0-9A-F]{4}).*?PID_([0-9A-F]{4})",
    flags=re.IGNORECASE,
)

_BUS_TYPES = {
    0: "Unknown",
    1: "SCSI",
    2: "ATAPI",
    3: "ATA",
    4: "IEEE 1394",
    5: "SSA",
    6: "Fibre Channel",
    7: "USB",
    8: "RAID",
    9: "iSCSI",
    10: "SAS",
    11: "SATA",
    12: "SD",
    13: "MMC",
    15: "File-backed virtual",
    16: "Storage Spaces",
    17: "NVMe",
}

_MEDIA_TYPES = {
    0: "Unspecified",
    3: "HDD",
    4: "SSD",
    5: "SCM",
}

_HEALTH_STATUSES = {
    0: "Healthy",
    1: "Warning",
    2: "Unhealthy",
    5: "Unknown",
}


@logged_operation
def detect_usb_storage_devices(timeout_seconds: int = 20) -> list[StorageDevice]:
    """Return the USB storage disks currently reported by Windows."""
    encoded_script = base64.b64encode(
        _POWERSHELL_SCRIPT.encode("utf-16-le")
    ).decode("ascii")

    try:
        result = run_logged(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                encoded_script,
            ],
            capture_output=True,
            check=False,
            timeout=timeout_seconds,
        )
    except FileNotFoundError as error:
        raise DeviceDetectionError(
            "Windows PowerShell was not found. This detector requires Windows 10 "
            "with powershell.exe available."
        ) from error
    except subprocess.TimeoutExpired as error:
        raise DeviceDetectionError(
            f"The Windows device query did not finish within {timeout_seconds} seconds."
        ) from error
    except OSError as error:
        raise DeviceDetectionError(f"PowerShell could not be started: {error}") from error

    stdout = _decode_process_output(result.stdout)
    stderr = _decode_process_output(result.stderr).strip()

    if result.returncode != 0:
        detail = stderr or f"PowerShell exited with code {result.returncode}."
        raise DeviceDetectionError(detail)

    if not stdout.strip():
        raise DeviceDetectionError("Windows returned an empty device-inventory response.")

    try:
        records = json.loads(stdout.lstrip("\ufeff"))
    except json.JSONDecodeError as error:
        raise DeviceDetectionError(
            "Windows returned device information in an unexpected format."
        ) from error

    if not isinstance(records, list):
        raise DeviceDetectionError("Windows returned an invalid device list.")

    devices: list[StorageDevice] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise DeviceDetectionError("Windows returned an invalid device record.")
        devices.append(_record_to_device(record))

    return devices


def _decode_process_output(output: bytes) -> str:
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError:
        # Older Windows PowerShell configurations can still use the active code page.
        return output.decode(errors="replace")


def _record_to_device(record: Mapping[str, Any]) -> StorageDevice:
    pnp_device_id = _clean_text(record.get("pnp_device_id"))
    usb_device_id = _clean_text(record.get("usb_device_id"))
    vid, pid = _extract_vid_pid(usb_device_id or pnp_device_id)

    raw_letters = record.get("drive_letters")
    if isinstance(raw_letters, str):
        raw_letters = [raw_letters]
    if not isinstance(raw_letters, list):
        raw_letters = []

    raw_location_paths = record.get("location_paths")
    if isinstance(raw_location_paths, str):
        raw_location_paths = [raw_location_paths]
    if not isinstance(raw_location_paths, list):
        raw_location_paths = []

    capacity = record.get("capacity_bytes")
    try:
        capacity_bytes = int(capacity) if capacity is not None else None
    except (TypeError, ValueError):
        capacity_bytes = None

    return StorageDevice(
        model=_clean_text(record.get("model")),
        serial_number=_clean_text(record.get("serial_number")),
        capacity_bytes=capacity_bytes,
        drive_letters=tuple(
            letter
            for value in raw_letters
            if (letter := _clean_text(value)) is not None
        ),
        device_path=_clean_text(record.get("device_path")),
        pnp_device_id=pnp_device_id,
        usb_vid=vid,
        usb_pid=pid,
        is_connected=True,
        bus_type=_enum_text(record.get("bus_type"), _BUS_TYPES),
        media_type=_enum_text(record.get("media_type"), _MEDIA_TYPES),
        can_pool=_optional_bool(record.get("can_pool")),
        health_status=_enum_text(record.get("health_status"), _HEALTH_STATUSES),
        health_details_json=_health_details_json(record.get("health_diagnostics")),
        usb_device_id=usb_device_id,
        storage_unique_id=_clean_text(record.get("storage_unique_id")),
        storage_unique_id_format=_clean_text(
            record.get("storage_unique_id_format")
        ),
        container_id=_clean_text(record.get("container_id")),
        location_paths=tuple(
            location
            for value in raw_location_paths
            if (location := _clean_text(value)) is not None
        ),
        disk_number=_optional_int(record.get("disk_number")),
        is_removable=_optional_bool(record.get("is_removable")),
        is_boot_disk=_optional_bool(record.get("is_boot_disk")),
        is_system_disk=_optional_bool(record.get("is_system_disk")),
        is_read_only=_optional_bool(record.get("is_read_only")),
        is_offline=_optional_bool(record.get("is_offline")),
        partition_count=_optional_int(record.get("partition_count")),
        partition_style=_clean_text(record.get("partition_style")),
        filesystem_types=tuple(
            filesystem
            for value in _list_value(record.get("filesystem_types"))
            if (filesystem := _clean_text(value)) is not None
        ),
        operational_status=_enum_or_list_text(record.get("operational_status")),
        host_volumes=tuple(
            HostVolume(
                identity=_clean_text(volume.get("identity")),
                drive_letter=_clean_text(volume.get("drive_letter")),
                filesystem=_clean_text(volume.get("filesystem")),
                capacity_bytes=_optional_int(volume.get("capacity_bytes")),
                free_bytes=_optional_int(volume.get("free_bytes")),
                is_system=_optional_bool(volume.get("is_system")),
                is_boot=_optional_bool(volume.get("is_boot")),
                health_status=_enum_text(volume.get("health_status"), _HEALTH_STATUSES),
                health_details_json=_health_details_json(volume.get("health_diagnostics")),
            )
            for volume in _list_value(record.get("host_volumes"))
            if isinstance(volume, Mapping)
        ),
    )


def _health_details_json(value: Any) -> str | None:
    """Immutable raw evidence; never interpreted as a normalized health result."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")) if isinstance(value, Mapping) else None


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = "".join(character for character in str(value) if character.isprintable())
    cleaned = cleaned.strip()
    return cleaned or None


def _extract_vid_pid(pnp_device_id: str | None) -> tuple[str | None, str | None]:
    if not pnp_device_id:
        return None, None

    match = _VID_PID_PATTERN.search(pnp_device_id)
    if not match:
        return None, None

    return match.group(1).upper(), match.group(2).upper()


def _enum_text(value: Any, names: Mapping[int, str]) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)

    try:
        number = int(value)
    except (TypeError, ValueError):
        return _clean_text(value)

    return names.get(number, f"Unknown ({number})")


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "true":
            return True
        if normalized == "false":
            return False
    return None


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _list_value(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


def _enum_or_list_text(value: Any) -> str | None:
    values = [text for item in _list_value(value) if (text := _clean_text(item))]
    return ", ".join(values) or None
