"""Read-only polling snapshots; never mutate operation/proof state in a worker."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path

from usb_array_manager.services.production_vhdx import token
from usb_array_manager.services.application_logging import log_exception


@dataclass(frozen=True)
class InventorySnapshot:
    devices: tuple
    production: dict | None = None


def inventory_key(devices):
    # Enumeration order is not a device change. Preserve every observed value.
    return tuple(sorted(json.dumps(asdict(d), sort_keys=True) for d in devices))


def safety_key(device):
    value = asdict(device)
    for field in ("slot", "drive_letters", "disk_number", "device_path"):
        value.pop(field, None)
    for volume in value["host_volumes"]:
        volume.pop("free_bytes", None)
        volume.pop("drive_letter", None)
    return json.dumps(value, sort_keys=True)


def describe_safety_change(previous, current):
    changes = []
    for fields, label in (
        (
            (
                "serial_number",
                "pnp_device_id",
                "usb_device_id",
                "container_id",
                "storage_unique_id",
            ),
            "physical identity changed",
        ),
        (
            ("capacity_bytes", "partition_count", "partition_style"),
            "capacity/partition layout changed",
        ),
        (
            ("health_status", "health_details_json", "operational_status"),
            "disk health evidence changed",
        ),
        (
            ("is_boot_disk", "is_system_disk", "is_read_only", "is_offline"),
            "disk safety flags changed",
        ),
    ):
        if any(getattr(previous, name) != getattr(current, name) for name in fields):
            changes.append(label)
    for attribute, label in (
        ("identity", "Volume GUID changed"),
        ("filesystem", "filesystem changed"),
        ("health_status", "volume health changed"),
        ("health_details_json", "volume health evidence changed"),
        ("capacity_bytes", "volume capacity changed"),
        ("is_system", "volume system flag changed"),
        ("is_boot", "volume boot flag changed"),
    ):
        if tuple(getattr(v, attribute) for v in previous.host_volumes) != tuple(
            getattr(v, attribute) for v in current.host_volumes
        ):
            changes.append(label)
    return ", ".join(changes) or "physical/provider safety evidence changed"


def file_stamp(path):
    value = Path(path).stat()
    return (value.st_size, value.st_mtime_ns)


def observe_production_files(manifest, runner_factory, *, previous=None):
    """Use existing native ownership checks on a private manifest snapshot only."""
    data = manifest.load()
    if not data:
        return dict(manifest=None, observations={}, stamps={})
    observations = {}
    stamps = {}
    runner = runner_factory()
    try:
        paths = [m["path"] for m in data["members"].values()]
        runner.check_paths(paths)
        for slot, member in data["members"].items():
            try:
                recorded = bool(member.get("ownership") and member.get("created_at"))
                exists = runner.file_exists(member["path"])
                if not exists and not recorded:
                    observations[slot] = dict(
                        status="NOT CREATED", owned=False, detached=False
                    )
                    continue
                if not recorded or not exists:
                    raise ValueError(
                        "Production file existence differs from manifest ownership."
                    )
                if token(member["ownership"].get("image_id")) != token(
                    member.get("expected_image_id")
                ):
                    raise ValueError(
                        "Manifest native identity differs from expected image identity."
                    )
                runner.assert_owned(member)
                if runner.is_attached(member["path"]):
                    raise ValueError(
                        "Production attachment state changed; unexpected active attachment."
                    )
                stamps[slot] = file_stamp(member["path"])
                observations[slot] = dict(
                    status="CREATED — OWNERSHIP PROVEN", owned=True, detached=True
                )
            except Exception as error:
                observations[slot] = dict(
                    status="NEEDS REVIEW",
                    owned=False,
                    detached=False,
                    reason=str(error),
                )
                prior = previous or {}
                prior_member = (prior.get("manifest") or {}).get("members", {}).get(slot)
                if (prior_member != member
                        or prior.get("observations", {}).get(slot) != observations[slot]):
                    log_exception("Production inventory", f"Slot {slot}: read-only file observation failed.", error)
    finally:
        runner.close()
    return dict(manifest=data, observations=observations, stamps=stamps)
