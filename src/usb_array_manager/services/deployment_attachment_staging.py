"""Read-only identity checks while an owned pool rediscovers attached members.

Missing-provider rows are observations only. Their PD GUIDs never become a
member's Storage UniqueId or attachment proof, and cannot satisfy final proof.
"""

import re

from usb_array_manager.services.production_vhdx import ProductionError, token


_SLOTS = {"1", "2", "3", "4"}
_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_PD_OBJECT = re.compile(r'SPACES_PhysicalDisk\.ObjectId="\{' + _GUID + r'\}:PD:\{(' + _GUID + r')\}"$')
_PD_ID = re.compile(r"(?:\{" + _GUID + r"\}|" + _GUID + r")")
_POOL_STATES = {
    ("Healthy", ("OK",)),
    ("Warning", ("Degraded",)),
    ("Warning", ("Read-only",)),
    ("Unhealthy", ("Degraded",)),
    ("Unhealthy", ("Read-only",)),
}


def _identifier(value):
    return isinstance(value, str) and bool(value.strip()) and token(value) not in {
        "NONE", "UNKNOWN", "NULL", "00000000-0000-0000-0000-000000000000",
    }


def _require(condition, message):
    if not condition:
        raise ProductionError(message)


def _missing_alias(object_id):
    """Extract a provider PD GUID only from the trusted saved full ObjectId."""
    match = _PD_OBJECT.search(object_id) if isinstance(object_id, str) else None
    return token(match.group(1)) if match else None


def verify_staging_pool(plan, d, proof, observation, *, allow_empty_recovery=False):
    """Verify exact live members and narrowly recognized missing-member rows.

    This permits continuing an already authorized attachment sequence. It does
    not prove a healthy final pool or authorize any Storage Spaces mutation.
    """
    _require(isinstance(plan, dict) and isinstance(d, dict) and isinstance(proof, dict),
             "Attachment staging evidence is untrusted.")
    backend = plan.get("backend_plan")
    source = plan.get("source")
    _require(isinstance(backend, dict) and isinstance(source, dict),
             "Attachment staging plan is untrusted.")
    members, old = backend.get("members"), d.get("member_proof")
    _require(isinstance(members, dict) and set(members) == _SLOTS
             and isinstance(old, dict) and set(old) == _SLOTS
             and (bool(proof) or allow_empty_recovery is True) and set(proof) <= _SLOTS,
             "Attachment staging requires four recorded members and a nonempty attached subset.")
    ids = d.get("identities")
    pool_id = source.get("pool_id")
    _require(isinstance(ids, dict) and _identifier(pool_id)
             and token(pool_id) == token(ids.get("pool_id")),
             "Attachment staging pool identity differs from the original deployment.")
    _require(isinstance(observation, dict), "The exact staging pool is absent or unproven.")
    operational = observation.get("operational")
    subsystems = observation.get("subsystem_ids")
    _require(token(observation.get("id")) == token(pool_id)
             and _identifier(backend.get("pool_name"))
             and observation.get("name") == backend["pool_name"]
             and observation.get("primordial") is False
             and observation.get("read_only") is False
             and _identifier(backend.get("subsystem_id"))
             and isinstance(subsystems, list) and len(subsystems) == 1
             and token(subsystems[0]) == token(backend["subsystem_id"])
             and observation.get("virtual_ids") == []
             and isinstance(observation.get("health"), str)
             and isinstance(operational, list)
             and all(isinstance(status, str) for status in operational)
             and (observation.get("health"), tuple(operational)) in _POOL_STATES,
             "Staging pool identity, subsystem, state or empty-pool proof changed.")

    expected = {}
    for slot, member in members.items():
        _require(isinstance(member, dict) and isinstance(member.get("virtual_identity"), dict)
                 and isinstance(old[slot], dict), "Recorded staging member evidence is untrusted.")
        identity = member["virtual_identity"].get("physical_unique_id")
        _require(_identifier(identity) and token(old[slot].get("physical_unique_id")) == token(identity)
                 and type(member.get("logical_bytes")) is int and member["logical_bytes"] > 0,
                 "Recorded staging member identity or size changed.")
        expected[slot] = token(identity)
    _require(len(set(expected.values())) == 4, "Recorded staging member identities are duplicate.")
    for slot, current in proof.items():
        _require(isinstance(current, dict)
                 and token(current.get("physical_unique_id")) == expected[slot]
                 and _identifier(current.get("physical_object_id"))
                 and _identifier(current.get("physical_device_id")),
                 "A fresh attached-member identity or address is unproven.")
    for field in ("physical_object_id", "physical_device_id"):
        _require(len({token(p[field]) for p in proof.values()}) == len(proof),
                 "Fresh attached-member addresses are duplicate.")

    rows = observation.get("members")
    if not proof:
        _require(allow_empty_recovery is True and isinstance(rows, list) and len(rows) == 4,
                 "Empty recovery proof requires exactly four original missing-provider records.")
    _require(isinstance(rows, list) and len(proof) <= len(rows) <= 4,
             "Staging pool member count is unproven.")
    seen_slots, seen_ids, seen_objects, seen_devices = set(), set(), set(), set()
    for row in rows:
        _require(isinstance(row, dict) and _identifier(row.get("id"))
                 and _identifier(row.get("object_id")), "A staging member identity is empty or untrusted.")
        row_id, object_id = token(row["id"]), row["object_id"]
        _require(row_id not in seen_ids and token(object_id) not in seen_objects,
                 "Staging pool member identities or ObjectIds are duplicate.")
        seen_ids.add(row_id)
        seen_objects.add(token(object_id))
        live = [slot for slot in proof if row_id == expected[slot]]
        missing = [slot for slot in _SLOTS - set(proof)
                   if object_id == old[slot].get("physical_object_id")
                   and _PD_ID.fullmatch(row["id"])
                   and row_id == _missing_alias(old[slot].get("physical_object_id"))]
        _require(len(live) + len(missing) == 1,
                 "Staging pool contains a foreign, changed or unowned member row.")
        slot = (live or missing)[0]
        _require(slot not in seen_slots, "More than one staging row maps to a recorded slot.")
        seen_slots.add(slot)
        _require(isinstance(row.get("bus"), str)
                 and row["bus"].replace(" ", "") == "FileBackedVirtual"
                 and type(row.get("size")) is int and row["size"] == members[slot]["logical_bytes"],
                 "Staging member type or logical size changed.")
        if live:
            current = proof[slot]
            device_id = row.get("device_id")
            _require(object_id == current["physical_object_id"]
                     and device_id == current["physical_device_id"]
                     and row.get("health") == "Healthy" and row.get("operational") == ["OK"]
                     and token(device_id) not in seen_devices,
                     "A live staging row does not match fresh native attachment proof.")
            seen_devices.add(token(device_id))
        else:
            _require(row.get("device_id") == "" and row.get("health") == "Warning"
                     and row.get("operational") == ["Lost Communication"],
                     "A missing-member row is not the exact recorded provider tombstone.")
    _require(set(proof) <= seen_slots, "A freshly attached member is absent from its staging pool.")
