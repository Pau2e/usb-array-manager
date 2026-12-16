from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from usb_array_manager.models.storage_device import StorageDevice
from usb_array_manager.services.physical_identity import (
    PROOF_FIELDS, STRONG_FIELDS, compare_physical, identity_values,
    normalize_field, valid_container,
)
from usb_array_manager.services.state_file import StateFile, StateSnapshot

SLOT_COUNT = 4
SCHEMA_VERSION = 1
_IDENTITY_MATCH_ORDER = (
    "storage_unique_id",
    "container_id",
    "usb_device_id",
    "pnp_device_id",
    "fingerprint",
    "location_paths",
)


class SlotStoreError(RuntimeError):
    """Raised when slot configuration cannot be read or written safely."""


class SlotConflictError(SlotStoreError):
    """Raised when a requested slot is already reserved."""


@dataclass(frozen=True)
class SlotConnectionReview:
    assignments: StateSnapshot
    candidates: tuple[tuple[int, StorageDevice], ...]


def default_slot_config_path() -> Path:
    return Path.home() / "Documents" / "USBArrayManager" / "slots.json"


def legacy_slot_config_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    base_directory = (
        Path(local_app_data)
        if local_app_data
        else Path.home() / "AppData" / "Local"
    )
    return base_directory / "USBArrayManager" / "slots.json"


class SlotStore:
    def __init__(
        self,
        path: Path | None = None,
        *,
        legacy_path: Path | None = None,
    ) -> None:
        uses_default_path = path is None
        self.path = path or default_slot_config_path()
        self._legacy_path = (
            legacy_path
            if legacy_path is not None
            else legacy_slot_config_path() if uses_default_path else None
        )

    def reconcile(self, devices: list[StorageDevice], *, persist: bool = True) -> list[StorageDevice]:
        """Apply the same slot matching to the GUI or a read-only diagnostic."""
        assignments = self._load_assignments(migrate=persist)
        matches = _match_assignments(devices, assignments)
        blocked = _blocked_reservations(devices, assignments, matches)
        if blocked:
            raise SlotConflictError(
                "Slot identity reconciliation blocked; saved reservations unchanged. "
                + "; ".join(
                    f"Slot {slot}: {reason}" for slot, reason in sorted(blocked.items())
                )
            )

        displayed: list[StorageDevice] = []
        matched_slots: set[int] = set()
        changed = False

        for index, device in enumerate(devices):
            slot = matches.get(index)
            displayed.append(replace(device, slot=slot))
            if slot is None:
                continue

            matched_slots.add(slot)
            if _strong_conflicts(device, assignments[slot]):
                # Explicit connection profiles recognize the logical member only.
                # Never refresh the original preparation evidence from an alias.
                continue
            if not _has_saved_anchor(assignments[slot]):
                # Retain the deliberate fingerprint/location legacy display
                # policy, but never turn that weak match into saved strong proof.
                continue
            updated_record = {
                **assignments[slot],
                "last_known_device": _snapshot_from_device(device),
                # Keep assignment-time evidence for destructive preparation even
                # as ordinary inventory reconciliation refreshes its snapshot.
                "preparation_reference": assignments[slot].get(
                    "preparation_reference", assignments[slot]["last_known_device"]
                ),
            }
            if assignments.get(slot) != updated_record:
                assignments[slot] = updated_record
                changed = True

        for slot, record in assignments.items():
            if slot in matched_slots:
                continue
            disconnected = _device_from_snapshot(record["last_known_device"])
            displayed.append(replace(disconnected, slot=slot, is_connected=False))

        if changed and persist:
            self._save_assignments(assignments)

        return sorted(
            displayed,
            key=lambda device: (
                device.slot is None,
                device.slot if device.slot is not None else SLOT_COUNT + 1,
                device.device_path or "",
            ),
        )

    def assign(self, device: StorageDevice, slot: int | None) -> None:
        if slot is not None and not 1 <= slot <= SLOT_COUNT:
            raise ValueError(f"Slot must be between 1 and {SLOT_COUNT}.")

        assignments = self._load_assignments()
        current_slot = device.slot

        if slot is not None and slot in assignments and slot != current_slot:
            raise SlotConflictError(f"Slot {slot} is already reserved.")

        existing = assignments.get(current_slot)
        if existing is not None:
            matched = _match_assignments([device], assignments).get(0)
            if matched != current_slot:
                conflicts = _strong_conflicts(device, existing)
                detail = (
                    "conflicting strong evidence: " + ", ".join(conflicts)
                    if conflicts
                    else "identity is unavailable or ambiguous"
                )
                raise SlotConflictError(
                    f"Slot {current_slot} reservation unchanged: {detail}."
                )
            if slot == current_slot:
                return

        if current_slot is not None:
            assignments.pop(current_slot, None)

        if slot is not None:
            assignments[slot] = (
                existing
                if existing is not None
                else {
                    "identity": _identity_from_device(device),
                    "last_known_device": _snapshot_from_device(device),
                    "preparation_reference": _snapshot_from_device(device),
                }
            )

        self._save_assignments(assignments)

    def reserved_slots(self) -> set[int]:
        return set(self._load_assignments())

    def review_connections(self, devices: list[StorageDevice]) -> SlotConnectionReview:
        """Read-only proposal; a changed Container ID is never learned by polling."""
        assignments = self._read_assignments(self.path)
        candidates = _connection_candidates(devices, assignments)
        if not candidates:
            raise SlotConflictError(
                "No unique connection change can be reviewed. Full USB device ID, "
                "PnP ID and serial must agree; only Container ID may change. "
                "Missing or shared identity evidence requires further investigation."
            )
        return SlotConnectionReview(assignments, candidates)

    def approve_connections(
        self, review: SlotConnectionReview, devices: list[StorageDevice]
    ) -> tuple[int, ...]:
        """Commit confirmed profiles after a NEW inventory, using the reviewed revision.

        This changes slot recognition, not host preparation or production consent.
        Callers must obtain explicit confirmation before invoking this method.
        """
        if not isinstance(review, SlotConnectionReview) or not review.candidates:
            raise SlotStoreError("Missing connection review; review again.")
        assignments = review.assignments
        if not isinstance(assignments, StateSnapshot):
            raise SlotStoreError("Missing reviewed state revision.")
        candidates = _connection_candidates(devices, assignments)
        expected = {slot: identity_values(device) for slot, device in review.candidates}
        current = {slot: identity_values(device) for slot, device in candidates}
        if expected != current:
            raise SlotConflictError("Drive identity changed after confirmation; review again.")
        # Work on a detached copy so a rejected CAS cannot mutate the review.
        import copy

        updated = assignments.project(copy.deepcopy(dict(assignments)))
        at = datetime.now(timezone.utc).isoformat()
        for slot, device in candidates:
            profiles = updated[slot].setdefault("connection_profiles", [])
            profiles.append({
                "policy_version": 1,
                "approved_at": at,
                "reference": _snapshot_from_device(device),
            })
        self._save_assignments(updated)
        return tuple(slot for slot, _ in candidates)

    def preparation_reference(self, slot: int) -> StorageDevice:
        """Assignment evidence, never refreshed from a weaker inventory match."""
        record = self.preparation_record(slot)
        snapshot = record.get("preparation_reference", record["last_known_device"])
        proof = record.get("preparation_identity")
        if proof is not None:
            if not isinstance(proof, dict) or proof.get("policy_version") != 1 or not isinstance(proof.get("reference"), dict):
                raise SlotStoreError("Unrecognized preparation identity proof; explicit review required.")
            snapshot = proof["reference"]
        return replace(_device_from_snapshot(snapshot), slot=slot)

    def preparation_record(self, slot: int) -> dict[str, Any]:
        """Read without reconciliation, migration or saved-file mutation."""
        if not self.path.exists():
            raise SlotStoreError("No saved slot file; assign/review slots explicitly first.")
        assignments = self._read_assignments(self.path)
        if slot not in assignments:
            raise SlotStoreError(f"Slot {slot} is not assigned.")
        return assignments[slot]

    def record_preparation_identity(self, slot: int, devices: list[StorageDevice]) -> dict:
        """Explicit metadata-only upgrade after unique physical proof; preserve originals."""
        from datetime import datetime, timezone

        from usb_array_manager.services.physical_identity import (
            POLICY_VERSION,
            PROVEN,
            reconcile_physical,
        )

        assignments = self._read_assignments(self.path)
        reference = self.preparation_reference(slot)
        other = tuple(self.preparation_reference(number) for number in assignments if number != slot)
        result = reconcile_physical(slot, reference, devices, other_references=other)
        if result.result != PROVEN:
            raise SlotStoreError(f"Identity upgrade refused: {result.result}: {result.reason}")
        candidate = result.proven_candidates[0]
        # Re-read before saving; never replace a concurrently edited reservation.
        if assignments != self._read_assignments(self.path):
            raise SlotStoreError("Slot records changed during identity review. Review again.")
        proof = {"policy_version": POLICY_VERSION, "policy": candidate.policy,
                 "recorded_at": datetime.now(timezone.utc).isoformat(),
                 "evidence_fields": list(candidate.matched),
                 "reference": _snapshot_from_device(candidate.device)}
        assignments[slot]["preparation_identity"] = proof
        self._save_assignments(assignments)
        return proof

    def ambiguous_slots(self, devices: list[StorageDevice]) -> set[int]:
        """Return reserved slots that have identity evidence but no unique match."""
        assignments = self._load_assignments()
        identities = [_identity_from_device(device) for device in devices]
        matches = _match_assignments(devices, assignments)
        unmatched_devices = set(range(len(devices))) - set(matches)
        unmatched_slots = set(assignments) - set(matches.values())
        ambiguous: set[int] = set(_blocked_reservations(devices, assignments, matches))
        for field in _IDENTITY_MATCH_ORDER:
            device_values = _group_identity_values(
                {index: identities[index] for index in unmatched_devices}, field
            )
            slot_values = _group_identity_values(
                {slot: assignments[slot]["identity"] for slot in unmatched_slots},
                field,
            )
            for value in device_values.keys() & slot_values.keys():
                if len(device_values[value]) != 1 or len(slot_values[value]) != 1:
                    ambiguous.update(slot_values[value])
        return ambiguous

    def _load_assignments(self, *, migrate: bool = True) -> dict[int, dict[str, Any]]:
        assignments = self._read_assignments(self.path)
        if assignments._revision is None and self._legacy_path is not None and self._legacy_path.exists():
            legacy = self._read_assignments(self._legacy_path)
            assignments = assignments.project(legacy, root=legacy._root)
            if migrate:
                self._save_assignments(assignments)
        return assignments

    def _read_assignments(self, path: Path) -> dict[int, dict[str, Any]]:
        try:
            raw_data = StateFile(path).read({"schema_version": SCHEMA_VERSION, "slots": {}})
        except (OSError, json.JSONDecodeError) as error:
            raise SlotStoreError(
                f"Could not read slot configuration: {path}: {error}"
            ) from error

        if not isinstance(raw_data, dict) or raw_data.get("schema_version") != 1:
            raise SlotStoreError("The slot configuration has an unsupported format.")

        raw_slots = raw_data.get("slots")
        if not isinstance(raw_slots, dict):
            raise SlotStoreError("The slot configuration is missing its slot records.")

        assignments: dict[int, dict[str, Any]] = {}
        for raw_slot, record in raw_slots.items():
            try:
                slot = int(raw_slot)
            except (TypeError, ValueError) as error:
                raise SlotStoreError("The slot configuration contains an invalid slot.") from error

            if not 1 <= slot <= SLOT_COUNT:
                raise SlotStoreError("The slot configuration contains an invalid slot.")
            if not isinstance(record, dict):
                raise SlotStoreError("The slot configuration contains an invalid record.")
            if not isinstance(record.get("identity"), dict) or not isinstance(
                record.get("last_known_device"), dict
            ):
                raise SlotStoreError("The slot configuration contains an invalid record.")
            assignments[slot] = record
            _connection_profiles(record)  # Unsupported/untrusted profiles fail closed.

        return raw_data.project(assignments)

    def _save_assignments(self, assignments: dict[int, dict[str, Any]]) -> None:
        if not isinstance(assignments, StateSnapshot):
            raise SlotStoreError("Missing slot state revision; reload before saving.")
        data = {
            **assignments._root,
            "schema_version": SCHEMA_VERSION,
            "slots": {
                str(slot): assignments[slot] for slot in sorted(assignments)
            },
        }

        try:
            StateFile(self.path).commit(assignments, data)
        except OSError as error:
            raise SlotStoreError(
                f"Could not save slot configuration: {self.path}: {error}"
            ) from error


def _identity_from_device(device: StorageDevice) -> dict[str, Any]:
    storage_unique_id = normalize_field("storage_unique_id", device.storage_unique_id)
    unique_id_format = normalize_field(
        "storage_unique_id_format", device.storage_unique_id_format
    )
    if storage_unique_id and unique_id_format:
        storage_unique_id = f"{unique_id_format}:{storage_unique_id}"

    fingerprint_parts = {
        "model": _normalize(device.model),
        "capacity_bytes": device.capacity_bytes,
        "usb_vid": _normalize(device.usb_vid),
        "usb_pid": _normalize(device.usb_pid),
        "serial_number": _normalize(device.serial_number),
    }
    fingerprint = None
    if fingerprint_parts["model"] and fingerprint_parts["capacity_bytes"] is not None:
        encoded = json.dumps(
            fingerprint_parts, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        fingerprint = hashlib.sha256(encoded).hexdigest()

    return {
        "storage_unique_id": storage_unique_id,
        "container_id": normalize_field("container_id", device.container_id),
        "usb_device_id": normalize_field("usb_device_id", device.usb_device_id),
        "pnp_device_id": normalize_field("pnp_device_id", device.pnp_device_id),
        "serial_number": normalize_field("serial_number", device.serial_number),
        "fingerprint": fingerprint,
        "location_paths": sorted(
            location
            for path in device.location_paths
            if (location := _normalize(path)) is not None
        ),
    }


def _match_assignments(
    devices: list[StorageDevice],
    assignments: dict[int, dict[str, Any]],
) -> dict[int, int]:
    device_identities = [_identity_from_device(device) for device in devices]
    unmatched_devices = set(range(len(devices)))
    unmatched_slots = set(assignments)
    matches: dict[int, int] = {}
    approved = {
        (index, slot)
        for index, device in enumerate(devices)
        for slot, record in assignments.items()
        if _approved_connection_match(device, record)
        and _connection_unique(index, slot, devices, assignments)
    }

    for field in _IDENTITY_MATCH_ORDER:
        candidate_pairs = {
            (index, slot)
            for index in unmatched_devices
            for slot in unmatched_slots
            if (not _strong_conflicts(devices[index], assignments[slot])
                or (index, slot) in approved)
            and (not assignments[slot].get("connection_profiles")
                 or _connection_unique(index, slot, devices, assignments))
            and (field in STRONG_FIELDS or not _has_saved_anchor(assignments[slot]))
            and _field_matches(
                devices[index], device_identities[index], assignments[slot], field
            )
        }

        device_candidates: dict[int, set[int]] = {}
        slot_candidates: dict[int, set[int]] = {}
        for device_index, slot in candidate_pairs:
            device_candidates.setdefault(device_index, set()).add(slot)
            slot_candidates.setdefault(slot, set()).add(device_index)

        for device_index, slots in device_candidates.items():
            if len(slots) != 1:
                continue
            slot = next(iter(slots))
            if len(slot_candidates.get(slot, set())) != 1:
                continue
            matches[device_index] = slot

        unmatched_devices.difference_update(matches)
        unmatched_slots.difference_update(matches.values())

    return matches


_CONFLICT_FIELDS = (*STRONG_FIELDS, "serial_number", "storage_unique_id_format")


def _connection_candidate(device, record) -> bool:
    """Narrow eligibility for an EXPLICIT review, never automatic strong proof."""
    if not device.is_connected or (device.bus_type or "").casefold() != "usb":
        return False
    current = identity_values(device)
    if not valid_container(current["container_id"]):
        return False
    sources = _saved_evidence(record)
    containers = {
        normalize_field("container_id", source.get("container_id"))
        for source in sources if source.get("container_id")
    }
    if len(containers) != 1 or not all(valid_container(c) for c in containers):
        return False
    if current["container_id"] in containers:
        return False
    required = {"usb_device_id", "pnp_device_id", "serial_number", "model", "capacity_bytes"}
    for field in PROOF_FIELDS:
        if field == "container_id":
            continue
        values = {
            value for source in sources
            if (value := normalize_field(field, source.get(field))) is not None
        }
        if (field in required and not values) or (values and values != {current[field]}):
            return False
        if field in (*STRONG_FIELDS, "storage_unique_id_format") and not values and current[field] is not None:
            # This review permits only a Container ID transition. A newly
            # appearing storage identity needs its separate physical-proof review.
            return False
    return compare_physical(device, device).proven


def _connection_profiles(record) -> tuple[StorageDevice, ...]:
    profiles = record.get("connection_profiles", [])
    if not isinstance(profiles, list):
        raise SlotStoreError("Untrusted connection profiles; explicit review required.")
    references = []
    seen = set()
    for profile in profiles:
        if (not isinstance(profile, dict) or profile.get("policy_version") != 1
                or not isinstance(profile.get("approved_at"), str)
                or not profile["approved_at"]
                or not isinstance(profile.get("reference"), dict)):
            raise SlotStoreError("Unsupported connection profile; explicit review required.")
        reference = replace(_device_from_snapshot(profile["reference"]), is_connected=True)
        container = normalize_field("container_id", reference.container_id)
        if not _connection_candidate(reference, record) or container in seen:
            raise SlotStoreError("Conflicting connection profile; explicit review required.")
        seen.add(container)
        references.append(reference)
    return tuple(references)


def _approved_connection_match(device, record) -> bool:
    return _connection_candidate(device, record) and any(
        compare_physical(reference, device).proven
        for reference in _connection_profiles(record)
    )


def _connection_unique(index, slot, devices, assignments) -> bool:
    current = identity_values(devices[index])
    fields = (*STRONG_FIELDS, "serial_number")
    for other_index, other in enumerate(devices):
        if other_index == index or not other.is_connected:
            continue
        if any(current[f] is not None and current[f] == normalize_field(f, getattr(other, f))
               for f in fields):
            return False
    for other_slot, record in assignments.items():
        if other_slot == slot:
            continue
        sources = [*_saved_evidence(record), *(identity_values(r) for r in _connection_profiles(record))]
        if any(current[f] is not None and current[f] == normalize_field(f, source.get(f))
               for source in sources for f in fields):
            return False
    return True


def _connection_candidates(devices, assignments):
    return tuple(
        (slot, device)
        for slot, record in sorted(assignments.items())
        for index, device in enumerate(devices)
        if _connection_candidate(device, record)
        and not _approved_connection_match(device, record)
        and _connection_unique(index, slot, devices, assignments)
    )


def _saved_evidence(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Use existing physical fields and immutable preparation evidence as vetoes.

    Old slot identities prefix Storage UniqueId with its format. Decode only a
    known saved prefix; never guess by splitting an arbitrary identifier.
    """
    sources = [record["last_known_device"]]
    if "preparation_reference" in record:
        sources.append(record["preparation_reference"])
    if "preparation_identity" in record:
        proof = record["preparation_identity"]
        if not isinstance(proof, dict) or proof.get("policy_version") != 1:
            raise SlotStoreError(
                "Unrecognized preparation identity proof; explicit review required."
            )
        sources.append(proof.get("reference"))
    if any(not isinstance(source, dict) for source in sources):
        raise SlotStoreError(
            "Invalid saved identity evidence; explicit review required."
        )
    identity = {field: record["identity"].get(field) for field in _CONFLICT_FIELDS}
    # Recover lossless snapshot values only when they encode to the historical
    # slot representation. This preserves distinguishing internal whitespace.
    decoded_storage = False
    for field in (*STRONG_FIELDS, "serial_number"):
        for source in sources:
            raw = source.get(field)
            if not isinstance(raw, str):
                continue
            encoded = _normalize(raw)
            if field == "storage_unique_id" and source.get("storage_unique_id_format"):
                encoded = f"{_normalize(source['storage_unique_id_format'])}:{encoded}"
            if identity[field] is not None and identity[field] == encoded:
                identity[field] = raw
                if field == "storage_unique_id":
                    decoded_storage = True
                break
    storage = identity["storage_unique_id"]
    if isinstance(storage, str) and not decoded_storage:
        for source in sources:
            prefix = _normalize(source.get("storage_unique_id_format"))
            if prefix and storage.startswith(prefix + ":"):
                identity["storage_unique_id"] = storage[len(prefix) + 1 :]
                break
    return [identity, *sources]


def _strong_conflicts(device: StorageDevice, record: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        field
        for field in _CONFLICT_FIELDS
        if any(
            (saved := normalize_field(field, source.get(field))) is not None
            and (current := normalize_field(field, getattr(device, field))) is not None
            and saved != current
            for source in _saved_evidence(record)
        )
    )


def _has_saved_anchor(record: dict[str, Any]) -> bool:
    return any(
        normalize_field(field, source.get(field)) is not None
        for source in _saved_evidence(record)
        for field in STRONG_FIELDS
    )


def _field_matches(device, identity, record, field) -> bool:
    if field in STRONG_FIELDS:
        current = normalize_field(field, getattr(device, field))
        return current is not None and any(
            current == normalize_field(field, source.get(field))
            for source in _saved_evidence(record)
        )
    return bool(
        _group_identity_values({0: identity}, field).keys()
        & _group_identity_values({0: record["identity"]}, field).keys()
    )


def _blocked_reservations(devices, assignments, matches) -> dict[int, str]:
    blocked = {}
    for index, device in enumerate(devices):
        if index in matches:
            continue
        identity = _identity_from_device(device)
        for slot, record in assignments.items():
            if slot in matches.values() or not any(
                _field_matches(device, identity, record, field)
                for field in _IDENTITY_MATCH_ORDER
            ):
                continue
            conflicts = _strong_conflicts(device, record)
            if conflicts:
                blocked[slot] = "conflicting strong evidence: " + ", ".join(conflicts)
            elif _has_saved_anchor(record) and not any(
                _field_matches(device, identity, record, field)
                for field in STRONG_FIELDS
            ):
                blocked[slot] = (
                    "strong identity unavailable; weak evidence cannot claim this reservation"
                )
    return blocked


def _group_identity_values(
    identities: dict[int, dict[str, Any]], field: str
) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {}
    for identifier, identity in identities.items():
        raw_value = identity.get(field)
        values = raw_value if isinstance(raw_value, list) else [raw_value]
        for value in values:
            if isinstance(value, str) and value:
                grouped.setdefault(value, []).append(identifier)
    return grouped


def _snapshot_from_device(device: StorageDevice) -> dict[str, Any]:
    snapshot = asdict(device)
    snapshot.pop("slot", None)
    return snapshot


def _device_from_snapshot(snapshot: dict[str, Any]) -> StorageDevice:
    return StorageDevice(
        model=_optional_text(snapshot.get("model")),
        serial_number=_optional_text(snapshot.get("serial_number")),
        capacity_bytes=_optional_int(snapshot.get("capacity_bytes")),
        drive_letters=_text_tuple(snapshot.get("drive_letters")),
        device_path=_optional_text(snapshot.get("device_path")),
        pnp_device_id=_optional_text(snapshot.get("pnp_device_id")),
        usb_vid=_optional_text(snapshot.get("usb_vid")),
        usb_pid=_optional_text(snapshot.get("usb_pid")),
        is_connected=False,
        bus_type=_optional_text(snapshot.get("bus_type")),
        media_type=_optional_text(snapshot.get("media_type")),
        can_pool=snapshot.get("can_pool") if isinstance(snapshot.get("can_pool"), bool) else None,
        health_status=_optional_text(snapshot.get("health_status")),
        usb_device_id=_optional_text(snapshot.get("usb_device_id")),
        storage_unique_id=_optional_text(snapshot.get("storage_unique_id")),
        storage_unique_id_format=_optional_text(
            snapshot.get("storage_unique_id_format")
        ),
        container_id=_optional_text(snapshot.get("container_id")),
        location_paths=_text_tuple(snapshot.get("location_paths")),
        disk_number=_optional_int(snapshot.get("disk_number")),
        is_removable=_optional_bool(snapshot.get("is_removable")),
        is_boot_disk=_optional_bool(snapshot.get("is_boot_disk")),
        is_system_disk=_optional_bool(snapshot.get("is_system_disk")),
        is_read_only=_optional_bool(snapshot.get("is_read_only")),
        is_offline=_optional_bool(snapshot.get("is_offline")),
        partition_count=_optional_int(snapshot.get("partition_count")),
        partition_style=_optional_text(snapshot.get("partition_style")),
        filesystem_types=_text_tuple(snapshot.get("filesystem_types")),
        operational_status=_optional_text(snapshot.get("operational_status")),
    )


def _normalize(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = " ".join(value.split()).upper()
    return normalized or None


def _optional_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _text_tuple(value: Any) -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(item for item in value if isinstance(item, str) and item)
    if isinstance(value, tuple):
        return tuple(item for item in value if isinstance(item, str) and item)
    return ()
