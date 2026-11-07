"""Read-only local Windows inventory for an explicitly reviewed legacy probe."""

import ctypes as C
import json

from usb_array_manager.services.host_write_target import VOLUME_GUID
from usb_array_manager.services.production_vhdx import token
from usb_array_manager.services.vhdx_probe import DiskPartVhdxRunner


def _load_loopback_query():
    try:
        library = C.WinDLL("virtdisk.dll", winmode=0x800, use_last_error=True)  # System32
        query = library.GetAllAttachedVirtualDiskPhysicalPaths
    except (AttributeError, OSError) as error:
        raise OSError("The native local VHD attachment inventory is unavailable") from error
    query.argtypes = [C.POINTER(C.c_uint32), C.POINTER(C.c_uint16)]
    query.restype = C.c_uint32
    return query


def require_no_loopback_disks() -> bool:
    """Require an explicit empty Windows loopback-attachment MULTI_SZ."""
    query = _load_loopback_query()
    capacity = 64
    for _ in range(6):
        size = C.c_uint32(capacity)
        buffer = (C.c_uint16 * (capacity // 2))()
        C.memset(buffer, 0xA5, capacity)
        status = query(C.byref(size), buffer)
        if status == 122:  # ERROR_INSUFFICIENT_BUFFER
            if size.value <= capacity or size.value > 1024 * 1024 or size.value % 2:
                raise OSError("Invalid native VHD attachment inventory buffer size")
            capacity = size.value
            continue
        if status != 0:
            raise OSError(f"Native VHD attachment inventory failed with Windows error {status}")
        if size.value < 2 or size.value > capacity or size.value % 2:
            raise OSError("Incomplete native VHD attachment inventory")
        # Microsoft's sample uses the first WCHAR as the empty-list marker.
        # Windows may leave the rest of a successful empty buffer untouched.
        if buffer[0] != 0:
            raise OSError("Native inventory did not prove zero local loopback virtual disks")
        return True
    raise OSError("Native VHD attachment inventory size did not stabilize")


_PHYSICAL_INVENTORY = r"""
$volumes = @(Get-Volume -FilePath $requestedVolume -ErrorAction Stop)
if ($volumes.Count -ne 1 -or $volumes[0].Path -ine $requestedVolume -or
    $volumes[0].FileSystem -ine 'NTFS' -or -not $volumes[0].ObjectId) {
    throw 'The original NTFS Volume GUID is unavailable or ambiguous'
}
$partitions = @($volumes[0] | Get-Partition -ErrorAction Stop)
if ($partitions.Count -ne 1) { throw 'The original volume lacks one proven partition' }
$hosts = @($partitions[0] | Get-Disk -ErrorAction Stop)
if ($hosts.Count -ne 1 -or [string]$hosts[0].BusType -ine 'USB' -or
    $hosts[0].IsBoot -ne $false -or $hosts[0].IsSystem -ne $false -or
    $hosts[0].Number -ne $partitions[0].DiskNumber) {
    throw 'The original volume lacks one proven non-system USB host disk'
}
$disks = @(Get-Disk -ErrorAction Stop | ForEach-Object {
    [pscustomobject]@{number=$_.Number; bus=[string]$_.BusType; size=$_.Size;
        uid=[string]$_.UniqueId; object_id=[string]$_.ObjectId;
        boot=$_.IsBoot; system=$_.IsSystem}
})
$physical = @(Get-PhysicalDisk -ErrorAction Stop | ForEach-Object {
    [pscustomobject]@{number=[string]$_.DeviceId; bus=[string]$_.BusType;
        size=$_.Size; uid=[string]$_.UniqueId; object_id=[string]$_.ObjectId}
})
[pscustomobject]@{disks=$disks; physical=$physical; volume=[string]$volumes[0].Path;
    host_number=$hosts[0].Number; host_uid=[string]$hosts[0].UniqueId;
    host_object=[string]$hosts[0].ObjectId} | ConvertTo-Json -Depth 4 -Compress
"""


def _strong_id(value):
    if not isinstance(value, str) or any(ord(char) < 32 for char in value):
        raise OSError("Physical storage inventory lacks a usable identity")
    key = token(value)
    literal = key.strip("{} ").removeprefix("0X")
    if literal in {"", "UNKNOWN", "NONE", "NULL", "N/A"} or not literal.strip("- 0"):
        raise OSError("Physical storage inventory lacks a usable identity")
    return key


def _physical_rows(rows, *, physical):
    if not isinstance(rows, list) or not rows:
        raise OSError("Physical storage inventory is empty or incomplete")
    by_number, ids, objects = {}, set(), set()
    for row in rows:
        if not isinstance(row, dict):
            raise OSError("Malformed physical storage inventory row")
        number = row.get("number")
        if physical and isinstance(number, str) and number.isascii() and number.isdecimal():
            number = int(number)
        if type(number) is not int or number < 0:
            raise OSError("Invalid disk number in physical storage inventory")
        uid = _strong_id(row.get("uid"))
        obj = _strong_id(row.get("object_id"))
        if number in by_number or uid in ids or obj in objects:
            raise OSError("Duplicate disk identity in physical storage inventory")
        if row.get("bus") not in {"USB", "SATA", "NVMe"}:
            raise OSError("A virtual, unknown, or unsupported storage bus prevents absence proof")
        if type(row.get("size")) is not int or row["size"] <= 0:
            raise OSError("Disk size is missing from physical storage inventory")
        if not physical and any(type(row.get(field)) is not bool for field in ("boot", "system")):
            raise OSError("System/boot disk classification is incomplete")
        by_number[number] = row
        ids.add(uid)
        objects.add(obj)
    return by_number


def require_physical_inventory(volume_root: str) -> dict:
    """Corroborate the local inventory and its original NTFS/USB association."""
    if not isinstance(volume_root, str) or not VOLUME_GUID.fullmatch(volume_root):
        raise OSError("The original authoritative Volume GUID is required")
    script = f"$requestedVolume = '{volume_root}'\n" + _PHYSICAL_INVENTORY
    try:
        result = json.loads(DiskPartVhdxRunner()._run_powershell(script))
    except (OSError, ValueError, RuntimeError) as error:
        raise OSError(f"Read-only physical storage inventory failed: {error}") from error
    if not isinstance(result, dict) or str(result.get("volume", "")).casefold() != volume_root.casefold():
        raise OSError("The physical inventory does not identify the original volume")
    disks = _physical_rows(result.get("disks"), physical=False)
    physical = _physical_rows(result.get("physical"), physical=True)
    if disks.keys() != physical.keys() or any(
        (disk["bus"], disk["size"]) != (physical[number]["bus"], physical[number]["size"])
        for number, disk in disks.items()
    ):
        raise OSError("The two physical storage inventories disagree")
    if not any(d["boot"] for d in disks.values()) or not any(d["system"] for d in disks.values()):
        raise OSError("The operating system and boot disk evidence is incomplete")
    number = result.get("host_number")
    host = disks.get(number) if type(number) is int else None
    if (host is None or host["bus"] != "USB" or host["boot"] or host["system"]
            or _strong_id(result.get("host_uid")) != _strong_id(host["uid"])
            or _strong_id(result.get("host_object")) != _strong_id(host["object_id"])):
        raise OSError("The original NTFS volume does not match its enumerated physical USB disk")
    return {"disks": len(disks), "physical": len(physical)}
