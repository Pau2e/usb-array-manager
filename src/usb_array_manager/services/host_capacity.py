"""Shared, read-only host capacity evidence; never a physical identity matcher."""

from __future__ import annotations

import json

from usb_array_manager.models.storage_device import StorageDevice


def capacity_problem(device: StorageDevice) -> str | None:
    """Compare free space with its volume, and the volume with its backing disk.

    Win32_DiskDrive.Size may be geometry-rounded. A uniquely associated current
    Get-Disk.Size is the preferred bound; it never replaces saved identity size.
    """
    if len(device.host_volumes) != 1:
        return "Host capacity requires one uniquely associated volume."
    volume = device.host_volumes[0]
    if type(device.capacity_bytes) is not int or device.capacity_bytes <= 0:
        return "Physical capacity is unknown or invalid."
    if type(volume.capacity_bytes) is not int or volume.capacity_bytes <= 0:
        return "Current host volume capacity is unknown or invalid."
    if (
        type(volume.free_bytes) is not int
        or not 0 <= volume.free_bytes <= volume.capacity_bytes
    ):
        return "Current host free space is unknown or outside [0, volume capacity]."
    raw = {}
    if device.health_details_json is not None:
        try:
            raw = json.loads(device.health_details_json)
        except (TypeError, ValueError):
            return "Backing disk capacity provenance is malformed."
        if not isinstance(raw, dict):
            return "Backing disk capacity provenance is malformed."
    bound = device.capacity_bytes
    source = "Win32_DiskDrive.Size (legacy observation; refresh for Get-Disk.Size)"
    if "get_disk_size" in raw:
        if (
            type(raw.get("get_disk_size")) is not int
            or raw["get_disk_size"] <= 0
            or type(raw.get("get_disk_match_count")) is not int
            or raw["get_disk_match_count"] != 1
            or type(device.disk_number) is not int
            or type(raw.get("get_disk_number")) is not int
            or raw.get("get_disk_number") != device.disk_number
            or raw.get("get_disk_error")
        ):
            return "Current Get-Disk capacity association is unknown, ambiguous or inconsistent."
        bound = raw["get_disk_size"]
        source = "current uniquely associated Get-Disk.Size"
    if volume.capacity_bytes > bound:
        return f"Host volume capacity {volume.capacity_bytes} exceeds {source} {bound}; refresh and review."
    return None


def usable_host_capacity(device: StorageDevice) -> int:
    return (
        device.host_volumes[0].capacity_bytes if capacity_problem(device) is None else 0
    )


def capacity_description(device: StorageDevice) -> str:
    volume = device.host_volumes[0] if len(device.host_volumes) == 1 else None
    problem = capacity_problem(device)
    return (
        f"Identity-provider physical bytes={device.capacity_bytes}; "
        f"current volume bytes={volume.capacity_bytes if volume else None}; "
        f"current free bytes={volume.free_bytes if volume else None}; "
        f"capacity/free decision: {problem or 'PROVEN — free space is bounded by the current volume; volume fits its backing disk'}. "
        "NTFS metadata/user data consume volume space; free space need not equal disk or volume capacity."
    )
