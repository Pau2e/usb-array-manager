"""Explicit read-only storage recovery for an absent legacy DiskPart probe."""

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import PureWindowsPath

from usb_array_manager.services.probe_cleanup_windows import ArtifactAbsenceReader
from usb_array_manager.services.state_file import ProcessFileLock


ABSENT_LEGACY = "NTFS file record absent and no local loopback virtual disks attached"
_PROBE_PATH = re.compile(
    r"\\\\\?\\Volume\{[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\}"
    r"\\\.usb-array-manager-vhdx-test\\probe-[0-9a-f]{32}\.vhdx",
    re.IGNORECASE,
)


def _operation_digest(record):
    original = {key: record[key] for key in ("id", "started", "source", "performance", "result")}
    raw = json.dumps(original, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _original_file(record):
    """Only the known unconfirmed, local, single-member performance probe shape."""
    try:
        source, result = record["source"], record["result"]
        file, attachment = result["cleanup_identity"], result["cleanup_attachment_identity"]
        source_id = (source.get("storage_unique_id") or source.get("container_id")
                     or source.get("pnp_device_id") or source.get("device_path"))
        path = file["canonical_path"]
        root = PureWindowsPath(path).anchor
        reference = bytes.fromhex(file["file_id"])
        if not (
            record["performance"] is True and "kind" not in record
            and source["bus_type"] == "USB" and source["is_system_disk"] is False
            and source["is_boot_disk"] is False and type(source["slot"]) is int
            and source["slot"] in range(1, 5) and type(result["slot"]) is int and source["slot"] == result["slot"]
            and isinstance(source_id, str) and source_id.strip()
            and source_id.strip("{}").casefold() == result["source_identity"].strip("{}").casefold()
            and result["status"] == "PROBE FAILED" and result["filesystem"] == "NTFS"
            and result["virtual_disk"] is None and attachment["attachment_verified"] is False
            and "disk_unique_id" not in attachment and "image_id_kind" not in attachment
            and uuid.UUID(attachment["image_id"]).int != 0
            and attachment["logical_bytes"] == 8 * 1024**3
            and _PROBE_PATH.fullmatch(path)
            and all(p.casefold() == path.casefold() for p in
                    (result["vhdx_path"], result["leftover_path"], attachment["path"]))
            and sum(v["identity"].casefold() == root.casefold() and v["filesystem"] == "NTFS"
                    for v in source["host_volumes"]) == 1
            and all(type(file[k]) is int and file[k] > 0 for k in
                    ("volume", "legacy_volume", "legacy_index", "created"))
            and len(reference) == 16 and not any(reference[8:])
            and file["legacy_index"] == int.from_bytes(reference[:8], "little")
            and file["legacy_volume"] == file["volume"] & 0xffffffff
            and attachment["file_index"] == file["legacy_index"]
            and attachment["file_volume"] == file["legacy_volume"]
        ):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("The original legacy probe identity cannot be proven") from error
    return file


def validate_resolution(record):
    """Bind the new observations to the original operation every time it is loaded."""
    _original_file(record)
    evidence = record.get("recovery")
    if not isinstance(evidence, dict):
        raise ValueError("Missing legacy recovery evidence")
    observed = evidence.get("physical_inventory")
    if not (
        type(evidence.get("version")) is int and evidence["version"] == 1
        and evidence.get("record_id") == record["id"]
        and evidence.get("original_operation_sha256") == _operation_digest(record)
        and all(type(evidence.get(k)) is int and evidence[k] == 2 for k in
                ("ntfs_file_record_absence_checks", "empty_loopback_enumerations"))
        and isinstance(observed, dict)
        and all(type(observed.get(k)) is int and observed[k] >= 2 for k in ("disks", "physical"))
        and observed["disks"] == observed["physical"]
        and record.get("resolved_at") and evidence.get("verified_at") == record["resolved_at"]
    ):
        raise ValueError("Legacy recovery evidence is incomplete or inconsistent")


def recover_absent_legacy(gate, record_id, *, authorized=False, reader=None,
                          no_loopbacks=None, physical_inventory=None):
    """Inspect storage, then commit just this record under the application's writer lock."""
    from usb_array_manager.services.probe_cleanup import ProbeCleanupBlocked
    from usb_array_manager.services.probe_recovery_windows import (
        require_no_loopback_disks, require_physical_inventory,
    )

    if authorized is not True or gate._fault:
        raise ProbeCleanupBlocked(gate._fault or "Explicit legacy recovery is required")
    reader = reader or ArtifactAbsenceReader()
    no_loopbacks = no_loopbacks or require_no_loopback_disks
    physical_inventory = physical_inventory or require_physical_inventory
    with ProcessFileLock(gate.store.path.parent / "application.writer.lock", timeout=0), gate.store.exclusive():
        data = gate.store.load()
        records = gate._journal(data)["records"]
        if gate._seen_pending - {r["id"] for r in records}:
            raise ProbeCleanupBlocked("Previously observed cleanup records disappeared")
        matches = [r for r in records if r["id"] == record_id]
        if len(matches) != 1 or matches[0]["state"] != "UNRESOLVED":
            raise ProbeCleanupBlocked("An unresolved original operation is required")
        record = matches[0]
        identity = _original_file(record)
        if reader.absent(identity, require_ntfs_record=True) is not True or no_loopbacks() is not True:
            raise ProbeCleanupBlocked("Original file or local virtual-disk absence is unproven")
        inventory = physical_inventory(PureWindowsPath(identity["canonical_path"]).anchor)
        if no_loopbacks() is not True or reader.absent(identity, require_ntfs_record=True) is not True:
            raise ProbeCleanupBlocked("Absence changed during legacy recovery")
        verified = datetime.now(UTC).isoformat()
        evidence = {
            "version": 1, "record_id": record_id, "verified_at": verified,
            "original_operation_sha256": _operation_digest(record),
            "ntfs_file_record_absence_checks": 2, "empty_loopback_enumerations": 2,
            "physical_inventory": inventory,
        }
        record.update(state="RESOLVED", resolution=ABSENT_LEGACY, resolved_at=verified, recovery=evidence)
        validate_resolution(record)
        gate.store.save(data)
        gate._seen_pending.discard(record_id)
        return evidence
