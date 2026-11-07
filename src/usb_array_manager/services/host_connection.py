"""Explicit NTFS host recheck on an already approved USB connection.

Only PC preparation metadata is changed. Original slot evidence, format consent,
production manifests and temporary-file cleanup records are never replaced.
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, fields, replace

from usb_array_manager.models.storage_device import HostVolume, StorageDevice
from usb_array_manager.services.host_write_target import _assert_volume_link
from usb_array_manager.services.physical_identity import (
    PROVEN, STRONG_FIELDS, compare_physical, identity_values, normalize_field,
    reconcile_physical,
)
from usb_array_manager.services.production_planning import VOLUME_GUID
from usb_array_manager.services.slot_store import (
    _approved_connection_match, _connection_unique, _device_from_snapshot,
)
from usb_array_manager.services.state_file import StateSnapshot


@dataclass(frozen=True)
class HostConnectionReview:
    slot: int
    target: StorageDevice
    slots: StateSnapshot
    preparation: StateSnapshot
    original: dict
    volume: str


def _error(message):
    from usb_array_manager.services.host_preparation import PreparationError

    return PreparationError(message)


def _volume(device):
    if (len(device.host_volumes) != 1
            or (device.host_volumes[0].filesystem or "").upper() != "NTFS"
            or not VOLUME_GUID.fullmatch(device.host_volumes[0].identity or "")):
        raise _error("A previously proven, unique NTFS Volume GUID is required.")
    return device.host_volumes[0].identity.casefold()


def _snapshot(value):
    """Restore host evidence omitted intentionally by the slot display reader."""
    volumes = value.get("host_volumes")
    if not isinstance(volumes, list) or len(volumes) != 1 or not isinstance(volumes[0], dict):
        raise _error("Saved NTFS host observation is missing or ambiguous.")
    names = {f.name for f in fields(HostVolume)}
    volume = HostVolume(**{k: v for k, v in volumes[0].items() if k in names})
    return replace(_device_from_snapshot(value),
                   is_connected=value.get("is_connected") is True,
                   host_volumes=(volume,), health_details_json=value.get("health_details_json"))


def _approved(slot, device, assignments):
    return (slot in assignments
            and _approved_connection_match(device, assignments[slot])
            and _connection_unique(0, slot, [device], assignments))


def review_connection(service, slot, devices):
    from usb_array_manager.services.host_preparation import IN_PROGRESS, check_target, host_key

    assignments = service.slots._read_assignments(service.slots.path)
    state = service.store.load()
    if any(r.get("status") in IN_PROGRESS for r in state["members"].values()):
        raise _error("An unfinished host preparation requires review before connection recovery.")
    if state["members"].get(str(slot), {}).get("connection_authorization") is not None:
        authorized_reference(service, slot, devices)  # Never silently repair an untrusted receipt.
    original = service.slots.preparation_reference(slot)
    candidates = [d for i, d in enumerate(devices)
                  if _approved(slot, d, assignments)
                  and _connection_unique(i, slot, devices, assignments)]
    if len(candidates) != 1:
        raise _error("No unique, already-approved connection profile matches this member. Review its logical slot connection first.")
    target = check_target(slot, replace(candidates[0], slot=slot), devices,
                          filesystems=("NTFS",), protected=service.protected)
    member = state["members"].get(str(slot), {})
    saved = member.get("observation")
    if not isinstance(saved, dict):
        raise _error("No previous NTFS host observation is available; connection recovery cannot infer it.")
    saved = _snapshot(saved)
    previous_key, observed_key = member.get("key"), host_key(saved)
    if (not isinstance(previous_key, dict)
            or any(previous_key.get(k) != observed_key[k] for k in ("serial", "capacity", "host"))
            or not isinstance(previous_key.get("physical"), dict)
            or not set(STRONG_FIELDS).issubset(previous_key["physical"])):
        raise _error("Previous NTFS observation does not agree with its saved preparation proof.")
    # Old keys used braced Container UUIDs and omitted a redundant serial field.
    # Compare every available known field without promoting missing legacy data.
    for field, expected in previous_key["physical"].items():
        if field not in observed_key["physical"]:
            raise _error("Unrecognized saved physical proof; review required.")
        actual = observed_key["physical"][field]
        if field == "container_id":
            expected = normalize_field(field, expected)
        if expected != actual:
            raise _error("Previous NTFS observation conflicts with saved physical proof.")
    if not (compare_physical(original, saved).proven or _approved(slot, saved, assignments)):
        raise _error("Previous host observation conflicts with saved member evidence.")
    volume = _volume(saved)
    if _volume(target) != volume:
        raise _error("The NTFS Volume GUID changed; connection recovery is not authorized.")
    if service.slots._read_assignments(service.slots.path)._revision != assignments._revision:
        raise _error("Slot evidence changed during review; review again.")
    return HostConnectionReview(slot, target, assignments, state,
                                identity_values(original), volume)


def approve_connection(service, review, phrase, log):
    from usb_array_manager.services.host_preparation import host_key, now

    if (not isinstance(review, HostConnectionReview)
            or phrase != f"RECHECK SLOT {review.slot}"):
        raise _error("Exact connection-recheck confirmation is required.")
    with service.store.exclusive():
        # Neither polling nor a second writer may replace the reviewed snapshot.
        current = review_connection(service, review.slot, service.detector())
        if (current.slots._revision != review.slots._revision
                or current.preparation._revision != review.preparation._revision
                or current.original != review.original
                or current.volume != review.volume
                or host_key(current.target) != host_key(review.target)):
            raise _error("Host or saved safety state changed after confirmation; review again.")
        _assert_volume_link(current.target, current.volume)
        if service.slots._read_assignments(service.slots.path)._revision != review.slots._revision:
            raise _error("Slot evidence changed after confirmation; review again.")
        data = review.preparation.project(copy.deepcopy(dict(review.preparation)))
        member = data["members"][str(review.slot)]
        if member.get("connection_authorization") is not None:
            member.setdefault("connection_authorization_history", []).append(
                member["connection_authorization"])
        at = now()
        member["connection_authorization"] = {
            "policy_version": 1, "accepted_at": at, "phrase": phrase,
            "original": review.original, "volume": review.volume,
            "reference": asdict(current.target),
            "previous_host_key": copy.deepcopy(member["key"]),
            "previous_host_observation": copy.deepcopy(member["observation"]),
        }
        member.update(status="PREPARED", key=host_key(current.target),
                      observation=asdict(current.target), updated_at=at,
                      detail="Explicit NTFS connection recheck completed; no USB changes.")
        member["events"].append({"at": at, "status": "PREPARED", "detail": member["detail"]})
        data["generation"] += 1
        data["validation"] = None
        service.store.save(data)  # CAS preserves a concurrent RUNNING/UNRESOLVED record.
        log(f"Slot {review.slot}: {member['detail']} Fresh four-member validation required.")
        return current.target


def authorized_reference(service, slot, devices):
    """Use explicit NTFS authority only while its original/profile proof still holds."""
    original = service.slots.preparation_reference(slot)
    auth = service.store.load()["members"].get(str(slot), {}).get("connection_authorization")
    if auth is None:
        return original, False
    if (not isinstance(auth, dict) or auth.get("policy_version") != 1
            or not isinstance(auth.get("reference"), dict)
            or not auth.get("accepted_at")
            or auth.get("phrase") != f"RECHECK SLOT {slot}"
            or auth.get("original") != identity_values(original)):
        raise _error("Saved host connection authorization is untrusted; review required.")
    reference = replace(_snapshot(auth["reference"]), slot=slot)
    assignments = service.slots._read_assignments(service.slots.path)
    if not _approved(slot, reference, assignments) or _volume(reference) != auth.get("volume"):
        raise _error("The approved host connection or its Volume GUID changed; review required.")
    proof = reconcile_physical(slot, reference, devices)
    if proof.result == PROVEN:
        index = next(i for i, d in enumerate(devices) if d is proof.target)
        if not _connection_unique(index, slot, devices, assignments):
            raise _error("Authorized host connection is ambiguous; review required.")
        if _volume(proof.target) != auth["volume"]:
            raise _error("Authorized NTFS volume changed; connection recheck required.")
        return reference, True
    return original, False
