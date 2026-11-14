"""Persistent production files only. No pool, partition, format or deletion API."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from usb_array_manager import __version__

from usb_array_manager.services.application_logging import logged_operation, logged_callback, safety_event, safety_failure

from usb_array_manager.services.host_preparation import host_key, now
from usb_array_manager.services.production_planning import ALIGNMENT, gib
from usb_array_manager.services.state_file import StateFile, open_state_observation

from usb_array_manager.services.mutation_receipts import controlled_mutation, mutation_step

PHRASE = "CREATE PRODUCTION VHDXS"
VERIFY_PHRASE = "VERIFY PRODUCTION VHDXS"
RESUME_PHRASE = "RESUME PRODUCTION VHDXS"
NEW_SET_PHRASE = "START NEW PRODUCTION SET"
ROLE = "production-storage-spaces-candidate"
SLOTS = {1, 2, 3, 4}
_MANIFEST_LOCKS = {}


class ProductionError(RuntimeError):
    pass


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def token(value) -> str:
    text = "" if value is None else str(value).strip()
    try:
        return str(uuid.UUID(text.strip("{}"))).upper()
    except ValueError:
        return text.upper()


@dataclass(frozen=True)
class ProductionReview:
    hosts_json: str
    paths: tuple[str, ...]
    logical_bytes: int
    reserve_bytes: int
    required_free_bytes: int
    preparation_generation: int
    temporary_proof: str
    saved_plan: str

    @property
    def hosts(self):
        return json.loads(self.hosts_json)

    def describe(self):
        lines = [
            "VHDX FILE CREATION ONLY — this does not authorize Storage Spaces.",
            "Confirmation authorizes creation of these four files, temporary attachment for identity/CanPool verification, and detach of the session-owned attachments. Persistent files are retained.",
            f"4 × {gib(self.logical_bytes)} dynamically expanding; raw/uninitialized.",
            f"Retained host reserve: {gib(self.reserve_bytes)} per host.",
        ]
        for host, path in zip(self.hosts, self.paths):
            lines += [
                f"Slot {host['slot']}: {host['model']} / serial {host['serial']}",
                f"Physical proof: {host['key']['physical']}",
                f"Authoritative host: {host['volume']}",
                f"Persistent file: {path}",
                f"Free now: {gib(host['free'])}; required: {gib(self.required_free_bytes)}",
            ]
        return "\n".join(lines)


@dataclass(frozen=True)
class ProductionConfirmation:
    review: ProductionReview
    phrase: str

    @safety_failure("production_authorization_blocked", precondition="typed_create_confirmation")
    def check(self):
        if self.phrase != PHRASE:
            raise ProductionError(
                f"Type exactly {PHRASE}; this authorizes file creation only."
            )


@dataclass(frozen=True)
class ProductionResumeReview:
    production: ProductionReview
    generation: str
    manifest_digest: str
    existing: tuple[str, ...]
    missing: tuple[str, ...]

    def describe(self):
        return (
            "RESUME FILE CREATION ONLY — no Storage Spaces authorization.\n"
            + "Preserve proven owned slots: "
            + ", ".join(self.existing)
            + "\nCreate ONLY absent slots: "
            + ", ".join(self.missing)
            + "\nAny changed file, manifest, host or size blocks execution.\n\n"
            + self.production.describe()
        )


@dataclass(frozen=True)
class ProductionResumeConfirmation:
    review: ProductionResumeReview
    phrase: str

    @safety_failure("production_authorization_blocked", precondition="typed_resume_confirmation")
    def check(self):
        if self.phrase != RESUME_PHRASE:
            raise ProductionError(
                f"Type exactly {RESUME_PHRASE}; existing files must be preserved."
            )


def member_path(volume, slot, generation=None):
    if generation is not None:
        if not isinstance(generation, str) or uuid.UUID(generation).hex != generation:
            raise ProductionError("Invalid production path generation")
    suffix = "-" + generation if generation else ""
    return volume + f"USBArrayManager\\slot{slot}{suffix}.vhdx"


def historical_host_key(value):
    """Normalize legacy serialization while retaining every strong identifier."""
    from usb_array_manager.services.physical_identity import STRONG_FIELDS, normalize_field

    result = json.loads(json.dumps(value))
    physical = result["physical"]
    serial = normalize_field("serial_number", result["serial"])
    if not serial or (physical.get("serial_number") is not None and
                      normalize_field("serial_number", physical["serial_number"]) != serial):
        raise ProductionError("Historical serial evidence is missing or conflicting.")
    result["serial"] = serial
    physical.pop("serial_number", None)  # The same serial is mandatory at the host-key root.
    physical.pop("location_paths", None)  # Port location is non-authoritative.
    for field in STRONG_FIELDS:
        physical[field] = normalize_field(field, physical.get(field))
    return result


@dataclass(frozen=True)
class ProductionNewSetReview:
    production: ProductionReview
    path_generation: str
    prior_generation: str
    prior_digest: str

    def describe(self):
        return (
            f"Start a new production generation {self.path_generation}.\n"
            f"Keep the complete previous manifest {self.prior_generation} in history.\n"
            "All four previously recorded files must still be absent.\n"
            "Create the four new paths below after fresh host, cleanup and capacity checks.\n\n"
            + self.production.describe()
        )


@dataclass(frozen=True)
class ProductionNewSetConfirmation:
    review: ProductionNewSetReview
    phrase: str

    @safety_failure("production_authorization_blocked", precondition="typed_new_set_confirmation")
    def check(self):
        if self.phrase != NEW_SET_PHRASE:
            raise ProductionError(f"Type exactly {NEW_SET_PHRASE} to authorize a new set.")


class ProductionManifest:
    def __init__(self, path: Path):
        self.path = path
        key = os.path.normcase(os.path.abspath(path))
        self._lock = _MANIFEST_LOCKS.setdefault(key, threading.RLock())

    def _read_text(self):
        with open_state_observation(self.path) as stream:
            return stream.read().decode("utf-8")

    def load(self):
        with self._lock:
            return self._load_unlocked()

    def _load_unlocked(self):
        try:
            data = StateFile(self.path).read({})
            if data._revision is None:
                return None
            if (
                not isinstance(data, dict)
                or type(data.get("schema_version")) is not int
                or data.get("schema_version") != 1
                or type(data.get("verification_version")) is not int
                or data.get("verification_version") != 1
                or data.get("role") != ROLE
                or data.get("state")
                not in {
                    "CREATING",
                    "CREATED",
                    "ATTACHING",
                    "VERIFYING",
                    "INCOMPLETE",
                    "NEEDS REVIEW",
                    "READY",
                    "STALE",
                    "FAILED",
                }
                or not isinstance(data.get("members"), dict)
                or set(data["members"]) != {str(s) for s in SLOTS}
                or not isinstance(data.get("generation"), str)
                or not data["generation"]
                or not isinstance(data.get("events"), list)
            ):
                raise ValueError("Unsupported or incomplete production manifest")
            for slot, member in data["members"].items():
                if (
                    not isinstance(member, dict)
                    or member.get("slot") != int(slot)
                    or member.get("role") != ROLE
                ):
                    raise ValueError("Manifest slot/role mismatch")
            if "previous_manifest" in data and (
                not isinstance(data["previous_manifest"], dict)
                or digest(data["previous_manifest"]) != data.get("previous_manifest_digest")
            ):
                raise ValueError("Previous manifest history digest mismatch")
            return data
        except (OSError, TypeError, ValueError) as error:
            raise ProductionError(
                f"Production manifest requires manual review: {error}"
            ) from error

    def save(self, data):
        with self._lock:
            return self._save_unlocked(data)

    def _save_unlocked(self, data):
        try:
            StateFile(self.path).commit(data)
        except OSError as error:
            raise ProductionError(f"Production state commit rejected: {error}") from error

    def draft(self, data):
        try:
            return StateFile(self.path).draft(data)
        except OSError as error:
            raise ProductionError(f"Production state creation rejected: {error}") from error


def verify_collection(rows, members, *, previous=None):
    """Resolve exactly the owned image set; numbers only corroborate image links."""
    if (
        not isinstance(rows, list)
        or len(rows) != 4
        or set(members) != {str(s) for s in SLOTS}
    ):
        raise ProductionError(
            "Exactly four expected production image mappings are required."
        )
    seen = {
        field: set()
        for field in (
            "image_id",
            "disk_unique_id",
            "physical_unique_id",
            "physical_object_id",
            "disk_number",
        )
    }
    result = {}
    for slot, member in members.items():
        matching = [
            row for row in rows if token(row.get("path")) == token(member["path"])
        ]
        if len(matching) != 1:
            raise ProductionError(f"Slot {slot}: image path missing or ambiguous.")
        row = matching[0]
        expected = member["ownership"]
        if (
            row.get("attached") is not True
            or row.get("image_type") != "VHDX"
            or token(row.get("image_id")) != token(expected["image_id"])
            or row.get("logical_bytes") != member["logical_bytes"]
            or row.get("disk_size") != member["logical_bytes"]
            or row.get("physical_size") != member["logical_bytes"]
            or token(row.get("bus_type")).replace(" ", "") != "FILEBACKEDVIRTUAL"
            or token(row.get("physical_bus_type")).replace(" ", "")
            != "FILEBACKEDVIRTUAL"
            or row.get("health") not in {"Healthy", "OK"}
            or row.get("physical_health") not in {"Healthy", "OK"}
            or row.get("partition_style") != "RAW"
            or row.get("partition_count") != 0
            or row.get("is_system") is not False
            or row.get("is_boot") is not False
            or row.get("can_pool") is not True
            or row.get("cannot_pool") != []
            or row.get("other_cannot_pool") not in (None, "")
            or token(row.get("disk_unique_id")) != token(row.get("physical_unique_id"))
            or type(row.get("disk_number")) is not int
            or row.get("disk_number") < 0
            or row.get("physical_device_id") != str(row.get("disk_number"))
            or token(row.get("device_path"))
            != token(r"\\.\PhysicalDrive" + str(row.get("disk_number")))
        ):
            safety_event("unexpected_device_state", slot=member.get("slot"),
                         precondition="production_virtual_disk_proof", result="blocked",
                         details={"attached": row.get("attached"), "bus_type": row.get("bus_type"),
                                  "health": row.get("health"), "can_pool": row.get("can_pool"),
                                  "partition_style": row.get("partition_style")})
            raise ProductionError(
                f"Slot {slot}: exact production image/raw disk/health/CanPool proof failed. "
                f"Observed size={row.get('disk_size')}/{row.get('physical_size')}; "
                f"bus={row.get('bus_type')}/{row.get('physical_bus_type')}; "
                f"health={row.get('health')}/{row.get('physical_health')}; "
                f"CanPool={row.get('can_pool')}; CannotPoolReason={row.get('cannot_pool')}; "
                f"partition={row.get('partition_style')}/{row.get('partition_count')}; attached={row.get('attached')}."
            )
        for field, values in seen.items():
            value = token(row.get(field))
            if (
                not value
                or value
                in {"UNKNOWN", "NONE", "NULL", "00000000-0000-0000-0000-000000000000"}
                or value in values
            ):
                raise ProductionError(
                    f"Slot {slot}: missing or duplicate production {field}."
                )
            values.add(value)
        if previous and previous.get(slot):
            for field in ("image_id", "disk_unique_id", "physical_unique_id"):
                if token(previous[slot].get(field)) != token(row.get(field)):
                    raise ProductionError(
                        f"Slot {slot}: production virtual identity changed; review required."
                    )
        result[slot] = dict(row)
    return result


class ProductionVhdxService:
    def __init__(
        self,
        preparation,
        backend,
        plan_provider,
        manifest,
        *,
        runner_factory=None,
        detector=None,
    ):
        from usb_array_manager.services.production_windows import (
            WindowsProductionRunner,
        )

        self.preparation, self.backend = preparation, backend
        self.plan_provider, self.manifest = plan_provider, manifest
        self.runner_factory = runner_factory or WindowsProductionRunner
        self.detector = detector or preparation.detector
        self.session_generation = uuid.uuid4().hex
        self.verified_generation = None
        self.invalidated_temporary_proof = None

    @safety_failure("production_authorization_blocked", precondition="production_prerequisites")
    def prerequisites(self, devices, *, require_temporary=True, path_generation=None,
                      require_creation_space=True):
        from usb_array_manager.services.probe_cleanup import ProbeCleanupGate

        ProbeCleanupGate(self.preparation.store).require_clear()
        if self.preparation.slots.reserved_slots() != SLOTS:
            raise ProductionError("Exactly four assigned logical slots are required.")
        hosts = [
            self.preparation.inspect(slot, devices, ntfs=True) for slot in sorted(SLOTS)
        ]
        statuses = {
            slot: self.preparation.status(slot, devices) for slot in sorted(SLOTS)
        }
        if any(status != "PREPARED" for status, _ in statuses.values()):
            raise ProductionError(
                "Production files require 4/4 current PREPARED hosts; use read-only Recheck."
            )
        plan = self.plan_provider()
        assessment = self.backend.production_plan(plan, hosts)
        required = {
            "Slot identity mapping",
            "Host filesystem",
            "Host capacity / free-space evidence",
            "Production VHDX sizing",
            "Free-space requirement",
            "Persistent volume identity",
        }
        if not require_creation_space:
            required.remove("Free-space requirement")
        if require_temporary:
            required |= {"Four-member VHDX validation", "Storage Spaces eligibility"}
        checks = {c.name: c for c in assessment.checks}
        failures = [
            name
            for name in required
            if name not in checks or checks[name].status != "READY"
        ]
        if failures:
            raise ProductionError(
                "Production prerequisites BLOCKED: " + "; ".join(failures)
            )
        state = self.preparation.store.load()
        receipt = state.get("validation")
        proof = digest(receipt) if receipt else ""
        if require_temporary and (
            not receipt
            or receipt.get("generation") != state["generation"]
            or receipt.get("hosts") != [host_key(h) for h in hosts]
            or proof == self.invalidated_temporary_proof
        ):
            raise ProductionError(
                "Fresh post-format current-session 4/4 temporary validation and clean cleanup are required."
            )
        if assessment.logical_bytes < 1024**3 or assessment.logical_bytes % ALIGNMENT:
            raise ProductionError("Recalculated common production size is invalid.")
        host_rows = [
            dict(
                slot=h.slot,
                model=h.model,
                serial=h.serial_number,
                key=host_key(h),
                volume=h.host_volumes[0].identity,
                free=h.host_volumes[0].free_bytes,
            )
            for h in hosts
        ]
        if path_generation is None:
            saved = self.manifest.load()
            path_generation = saved.get("path_generation") if saved else None
        paths = tuple(member_path(h.host_volumes[0].identity, h.slot, path_generation) for h in hosts)
        if len(set(map(token, paths))) != 4:
            raise ProductionError("Production paths are not unique.")
        return ProductionReview(
            json.dumps(host_rows, sort_keys=True),
            paths,
            assessment.logical_bytes,
            assessment.reserve_bytes,
            assessment.logical_bytes + assessment.reserve_bytes + 256 * 1024**2,
            state["generation"],
            proof,
            digest(asdict(plan)),
        ), hosts

    def gate(self, devices):
        try:
            if self.preparation.elevated() is not True:
                safety_event("production_authorization_blocked", precondition="administrator_token",
                             result="blocked")
                raise ProductionError(
                    "Run as administrator to create/verify production VHDX files."
                )
            review, _ = self.prerequisites(devices)
            return (
                True,
                f"Prerequisites READY — {gib(review.logical_bytes)} per member, recalculated at review/creation.",
            )
        except Exception as error:
            return False, str(error)

    def observe(self, devices):
        """Remember critical unsafe observations; a later recovery needs new probe proof."""
        try:
            review, _ = self.prerequisites(devices, require_temporary=False)
            data = self.manifest.load()
            if data and self.verified_generation:
                self._validate_members(data, review)
            return True
        except Exception:
            try:
                receipt = self.preparation.store.load().get("validation")
            except Exception:
                receipt = None
            if receipt:
                self.invalidated_temporary_proof = digest(receipt)
            self.verified_generation = None
            return False

    @logged_operation
    def review(self, log=lambda _: None):
        log = logged_callback('Production VHDX', log)
        with self.preparation.store.exclusive():
            if self.preparation.elevated() is not True:
                raise ProductionError(
                    "Administrator rights are required for production creation."
                )
            if self.manifest.load() is not None:
                raise ProductionError(
                    "Existing production manifest requires review; creation/resume/adoption is not automatic."
                )
            review, hosts = self.prerequisites(self.detector())
            runner = self.runner_factory()
            try:
                runner.validate_hosts(hosts, self.preparation.protected)
                for path in review.paths:
                    if runner.file_exists(path):
                        raise ProductionError(
                            "EXISTING PRODUCTION FILE REQUIRES REVIEW: " + path
                        )
                runner.check_paths(review.paths)
            finally:
                runner.close()
            log(
                "Production prerequisites/collisions: PROVEN; recalculated "
                + gib(review.logical_bytes)
            )
            for path in review.paths:
                log("Authoritative production path: " + path)
            return review

    def _require_new_set(self, previous, review, runner):
        from usb_array_manager.services.application_logging import operation_metadata
        from usb_array_manager.services.mutation_receipts import MutationJournal

        pending = MutationJournal(self.preparation.store.path.parent / "mutation_operations.json").summary()["pending"]
        current = operation_metadata()["operation_id"]
        if any(r["operation_id"] != current for r in pending):
            raise ProductionError("Unproven earlier mutations require review before a new set.")
        old_paths = []
        for host in review.hosts:
            old = previous["members"][str(host["slot"])]
            expected = member_path(host["volume"], host["slot"], previous.get("path_generation"))
            if historical_host_key(old["host_key"]) != historical_host_key(host["key"]) or old["host_volume"] != host["volume"] or old["path"] != expected:
                raise ProductionError("Previous host mapping is unproven; review the original set first.")
            old_paths.append(expected)
        runner.check_paths(tuple(old_paths))
        if any(runner.file_exists(path) for path in old_paths):
            raise ProductionError("A previous production file exists; use owned-file inspection or recovery.")
        if set(old_paths) & set(review.paths):
            raise ProductionError("A new set requires distinct generation paths.")

    @logged_operation
    def review_new_set(self, log=lambda _: None):
        with self.preparation.store.exclusive():
            if self.preparation.elevated() is not True:
                raise ProductionError("Administrator rights are required for a new production set.")
            previous = self.manifest.load()
            if not previous:
                raise ProductionError("Use normal creation when there is no previous manifest.")
            generation = uuid.uuid4().hex
            review, hosts = self.prerequisites(self.detector(), path_generation=generation)
            runner = self.runner_factory()
            try:
                runner.validate_hosts(hosts, self.preparation.protected)
                self._require_new_set(previous, review, runner)
                runner.check_paths(review.paths)
                if any(runner.file_exists(path) for path in review.paths):
                    raise ProductionError("A new generation target already exists; review again.")
            finally:
                runner.close()
            log("New production paths reviewed; old manifest retained pending typed confirmation.")
            return ProductionNewSetReview(review, generation, previous["generation"], digest(previous))

    def _save(self, data, message, log):
        data["updated_at"] = now()
        data["events"].append({"at": now(), "message": message})
        self.manifest.save(data)
        log(message)

    def _same_review(self, expected, current):
        if current.logical_bytes != expected.logical_bytes:
            raise ProductionError(
                f"Production size changed from {gib(expected.logical_bytes)} to {gib(current.logical_bytes)}. Review the new value before any further creation. Earlier successful files, if any, are retained."
            )
        expected_hosts = [(h["slot"], h["key"]) for h in expected.hosts]
        current_hosts = [(h["slot"], h["key"]) for h in current.hosts]
        if (
            expected_hosts != current_hosts
            or expected.paths != current.paths
            or expected.preparation_generation != current.preparation_generation
            or expected.temporary_proof != current.temporary_proof
            or expected.saved_plan != current.saved_plan
        ):
            raise ProductionError(
                "Host identity/layout/preparation/validation/plan changed; review and confirm again."
            )

    @logged_operation
    @controlled_mutation
    def create(self, confirmation, log=lambda _: None):
        log = logged_callback('Production VHDX', log)
        confirmation.check()
        with self.preparation.store.exclusive():
            if self.preparation.elevated() is not True:
                raise ProductionError(
                    "Administrator rights are required for production creation."
                )
            previous = self.manifest.load()
            new_set = isinstance(confirmation, ProductionNewSetConfirmation)
            if new_set and (not previous or previous["generation"] != confirmation.review.prior_generation
                            or digest(previous) != confirmation.review.prior_digest):
                raise ProductionError("Previous manifest changed; review and confirm the new set again.")
            if previous is not None and not new_set:
                raise ProductionError(
                    "Existing production manifest requires review; no automatic retry/recreation."
                )
            review, hosts = self.prerequisites(self.detector(), path_generation=confirmation.review.path_generation if new_set else None)
            self._same_review(confirmation.review.production if new_set else confirmation.review, review)
            runner = self.runner_factory()
            data = None
            try:
                runner.validate_hosts(hosts, self.preparation.protected)
                if new_set:
                    self._require_new_set(previous, review, runner)
                # All four collisions checked before any directory or image is created.
                for path in review.paths:
                    if runner.file_exists(path):
                        raise ProductionError(
                            "EXISTING PRODUCTION FILE REQUIRES REVIEW: " + path
                        )
                runner.check_paths(review.paths)
                payload = dict(
                    schema_version=1,
                    verification_version=1,
                    producer_version=__version__,
                    role=ROLE,
                    generation=confirmation.review.path_generation if new_set else uuid.uuid4().hex,
                    session=self.session_generation,
                    state="CREATING",
                    events=[],
                    reviewed_size=review.logical_bytes,
                    saved_plan=review.saved_plan,
                    preparation_generation=review.preparation_generation,
                    temporary_proof=review.temporary_proof,
                    members={
                        str(h["slot"]): dict(
                            slot=h["slot"],
                            role=ROLE,
                            host_key=h["key"],
                            host_volume=h["volume"],
                            path=path,
                            logical_bytes=review.logical_bytes,
                            state="NOT CREATED",
                            created_at=None,
                            ownership=None,
                            expected_image_id=str(uuid.uuid4()),
                            virtual_identity=None,
                            detach="NOT ATTACHED",
                        )
                        for h, path in zip(review.hosts, review.paths)
                    },
                )
                if new_set:
                    payload.update(path_generation=confirmation.review.path_generation,
                                   previous_manifest=dict(previous), previous_manifest_digest=digest(previous))
                    previous.clear()
                    previous.update(payload)
                    data = previous
                else:
                    data = self.manifest.draft(payload)
                self._save(
                    data,
                    "Typed file-creation confirmation accepted; no pool authorization. Creating persistent production files.",
                    log,
                )
                mutation_step("prepare production directories", asdict(review))
                runner.prepare_paths(review.paths)
                for slot in map(str, sorted(SLOTS)):
                    # Re-read all hosts/space and common sizing before every persistent file.
                    fresh, hosts = self.prerequisites(self.detector())
                    self._same_review(review, fresh)
                    runner.validate_hosts(hosts, self.preparation.protected)
                    if new_set:
                        self._require_new_set(data["previous_manifest"], fresh, runner)
                    member = data["members"][slot]
                    member["state"] = "CREATING"
                    self._save(
                        data,
                        f"Slot {slot}: CREATING {member['path']}; logical bytes={review.logical_bytes}; dynamic, raw.",
                        log,
                    )
                    mutation_step("create production VHDX", dict(member=member.copy(), review=asdict(fresh)))
                    ownership = runner.create(
                        member["path"],
                        review.logical_bytes,
                        member["expected_image_id"],
                    )
                    member.update(
                        ownership=ownership, state="CREATED", created_at=now()
                    )
                    runner.assert_owned(member)
                    self._save(
                        data,
                        f"Slot {slot}: CREATED; exact file/native VHDX identity verified.",
                        log,
                    )
                data["state"] = "CREATED"
                self._save(
                    data,
                    "4/4 production files CREATED; verification has not completed yet.",
                    log,
                )
                return self._verify(data, runner, log)
            except Exception as error:
                self.verified_generation = None
                if data is not None:
                    data.update(state="INCOMPLETE", error=str(error))
                    self._save(
                        data,
                        "INCOMPLETE / NEEDS REVIEW: "
                        + str(error)
                        + "; existing production files retained; no automatic retry/delete.",
                        log,
                    )
                raise
            finally:
                runner.close()

    def _validate_members(self, data, review, *, allow_missing=False):
        if data.get("saved_plan") != review.saved_plan:
            raise ProductionError(
                "Production manifest saved-plan identity changed; explicit review required."
            )
        if set(data["members"]) != {str(s) for s in SLOTS}:
            raise ProductionError(
                "Manifest must contain exactly four production members."
            )
        identifiers = [
            token(m.get("expected_image_id")) for m in data["members"].values()
        ]
        if not all(identifiers) or len(set(identifiers)) != 4:
            raise ProductionError(
                "Manifest production image identifiers are missing or duplicated."
            )
        for identifier in identifiers:
            try:
                if uuid.UUID(identifier).int == 0:
                    raise ValueError("Zero image UUID")
            except ValueError as error:
                raise ProductionError(
                    "Manifest production image UUID is invalid."
                ) from error
        if data.get("reviewed_size") != review.logical_bytes:
            raise ProductionError(
                "Recalculated common size differs from the owned manifest; existing files must not be resized/recreated."
            )
        for h, path in zip(review.hosts, review.paths):
            member = data["members"][str(h["slot"])]
            ownership = member.get("ownership")
            if (
                member["host_key"] != h["key"]
                or member["host_volume"] != h["volume"]
                or member["path"] != path
                or member["logical_bytes"] != review.logical_bytes
                or (not allow_missing and not ownership)
                or (
                    not ownership
                    and member.get("state") not in {"NOT CREATED", "CREATING"}
                )
                or bool(ownership) != bool(member.get("created_at"))
                or (
                    ownership
                    and (
                        ownership.get("image_id") != member.get("expected_image_id")
                        or ownership.get("logical_bytes") != review.logical_bytes
                        or ownership.get("dynamic") is not True
                    )
                )
            ):
                raise ProductionError(
                    f"Slot {h['slot']}: manifest/host/path/size/ownership mismatch; review required."
                )

    def _observe_files(self, data, review, runner):
        """Inspect every authoritative path, without adopting or changing any file."""
        self._validate_members(data, review, allow_missing=True)
        runner.check_paths(review.paths)
        observations = {}
        for slot, member in sorted(data["members"].items()):
            try:
                exists = runner.file_exists(member["path"])
                recorded = bool(member.get("ownership") and member.get("created_at"))
                if not exists:
                    if recorded or member.get("virtual_identity"):
                        raise ProductionError(
                            "Previously owned file is missing; never recreate it."
                        )
                    observations[slot] = dict(
                        status="NOT CREATED", exists=False, owned=False, detached=False
                    )
                    continue
                if not recorded:
                    raise ProductionError(
                        "Existing file has no complete manifest ownership; no adoption/overwrite."
                    )
                runner.assert_owned(member)
                if runner.is_attached(member["path"]):
                    raise ProductionError(
                        "Unexpected active attachment; no automatic adoption/detach."
                    )
                observations[slot] = dict(
                    status="CREATED — OWNERSHIP PROVEN",
                    exists=True,
                    owned=True,
                    detached=True,
                )
            except Exception as error:
                observations[slot] = dict(
                    status="NEEDS REVIEW",
                    owned=False,
                    detached=False,
                    reason=str(error),
                )
                safety_event("unexpected_device_state", slot=member.get("slot"),
                             precondition="production_file_observation", result="needs_review",
                             details={"reason": observations[slot]["reason"], "path": member.get("path")})
        return observations

    def _require_owned_set(self, data, review, runner):
        observations = self._observe_files(data, review, runner)
        errors = [
            f"Slot {s}: {v['reason']}"
            for s, v in observations.items()
            if v.get("reason")
        ]
        if errors:
            raise ProductionError("; ".join(errors))
        existing = tuple(s for s, v in observations.items() if v["owned"])
        missing = tuple(
            s for s, v in observations.items() if v["status"] == "NOT CREATED"
        )
        return existing, missing

    @logged_operation
    def review_resume(self, log=lambda _: None):
        log = logged_callback('Production VHDX', log)
        with self.preparation.store.exclusive():
            if self.preparation.elevated() is not True:
                raise ProductionError(
                    "Administrator rights are required for production resume."
                )
            data = self.manifest.load()
            if not data:
                raise ProductionError(
                    "Resume requires an existing owned production manifest."
                )
            review, hosts = self.prerequisites(self.detector())
            runner = self.runner_factory()
            try:
                runner.validate_hosts(hosts, self.preparation.protected)
                existing, missing = self._require_owned_set(data, review, runner)
                if not existing or not missing:
                    raise ProductionError(
                        "Resume requires both proven owned files and never-created absent targets; a complete set requires explicit verification only."
                    )
                log(
                    f"Resume review PROVEN: preserve slots {existing}; create only {missing}; common size={gib(review.logical_bytes)}."
                )
                return ProductionResumeReview(
                    review, data["generation"], digest(data), existing, missing
                )
            finally:
                runner.close()

    @logged_operation
    @controlled_mutation
    def resume(self, confirmation, log=lambda _: None):
        log = logged_callback('Production VHDX', log)
        if not isinstance(confirmation, ProductionResumeConfirmation):
            raise ProductionError("Explicit typed resume confirmation is required.")
        confirmation.check()
        with self.preparation.store.exclusive():
            if self.preparation.elevated() is not True:
                raise ProductionError(
                    "Administrator rights are required for production resume."
                )
            expected = confirmation.review
            data = self.manifest.load()
            if (
                not data
                or data["generation"] != expected.generation
                or digest(data) != expected.manifest_digest
            ):
                raise ProductionError(
                    "Manifest changed since resume review; review and confirm again."
                )
            review, hosts = self.prerequisites(self.detector())
            self._same_review(expected.production, review)
            runner = self.runner_factory()
            started = False
            try:
                runner.validate_hosts(hosts, self.preparation.protected)
                existing, missing = self._require_owned_set(data, review, runner)
                if (
                    (existing, missing) != (expected.existing, expected.missing)
                    or not existing
                    or not missing
                ):
                    raise ProductionError(
                        "Current owned/missing set differs from the resume confirmation."
                    )
                data.update(state="CREATING", session=self.session_generation)
                self.verified_generation = None
                started = True
                self._save(
                    data,
                    f"Typed RESUME confirmation accepted: preserve {existing}; create ONLY {missing}; no pool authorization.",
                    log,
                )
                # Paths were inspected above. This deliberately never calls prepare_paths,
                # whose new-set collision gate must continue rejecting existing files.
                for slot in missing:
                    fresh, hosts = self.prerequisites(self.detector())
                    self._same_review(review, fresh)
                    runner.validate_hosts(hosts, self.preparation.protected)
                    _, still_missing = self._require_owned_set(data, fresh, runner)
                    if slot not in still_missing:
                        raise ProductionError(
                            f"Slot {slot}: target is no longer absent; stop without overwriting."
                        )
                    member = data["members"][slot]
                    member["state"] = "CREATING"
                    self._save(
                        data,
                        f"Slot {slot}: RESUME CREATING only absent target {member['path']}; dynamic/raw; size={fresh.logical_bytes}.",
                        log,
                    )
                    mutation_step("resume production VHDX", dict(member=member.copy(), review=asdict(fresh)))
                    member.update(
                        ownership=runner.create(
                            member["path"],
                            fresh.logical_bytes,
                            member["expected_image_id"],
                        ),
                        created_at=now(),
                        state="CREATED",
                    )
                    runner.assert_owned(member)
                    self._save(
                        data,
                        f"Slot {slot}: CREATED by explicit resume; existing owned members preserved.",
                        log,
                    )
                data["state"] = "CREATED"
                self._save(
                    data,
                    "4/4 production files CREATED; resumed set requires shared verification and clean detach.",
                    log,
                )
                return self._verify(data, runner, log)
            except Exception as error:
                self.verified_generation = None
                if started:
                    data.update(state="INCOMPLETE", error=str(error))
                    self._save(
                        data,
                        f"Resume INCOMPLETE / NEEDS REVIEW: {error}; all files retained; no automatic retry.",
                        log,
                    )
                raise
            finally:
                runner.close()

    @logged_operation
    @controlled_mutation
    def verify_existing(self, phrase, expected_generation, log=lambda _: None, *, expected_manifest_digest=None):
        log = logged_callback('Production VHDX', log)
        if phrase != VERIFY_PHRASE:
            safety_event("production_authorization_blocked", precondition="typed_verification_confirmation",
                         result="blocked")
            raise ProductionError(
                "Explicit typed verification confirmation is required."
            )
        with self.preparation.store.exclusive():
            if self.preparation.elevated() is not True:
                raise ProductionError(
                    "Administrator rights are required for explicit production verification."
                )
            data = self.manifest.load()
            if (not data or data["generation"] != expected_generation
                    or not expected_manifest_digest or digest(data) != expected_manifest_digest):
                raise ProductionError(
                    "Current owned manifest generation is required for explicit verification."
                )
            review, hosts = self.prerequisites(self.detector(), require_temporary=False)
            self._validate_members(data, review)
            runner = self.runner_factory()
            try:
                runner.validate_hosts(hosts, self.preparation.protected)
                existing, missing = self._require_owned_set(data, review, runner)
                if len(existing) != 4 or missing:
                    raise ProductionError(
                        "Verification requires four currently proven owned files; no creation/adoption."
                    )
                return self._verify(data, runner, log)
            except Exception as error:
                self.verified_generation = None
                data.update(state="NEEDS REVIEW", error=str(error))
                self._save(data, "Production verification FAILED: " + str(error), log)
                raise
            finally:
                runner.close()

    def _verify(self, data, runner, log):
        self.verified_generation = None
        data["state"] = "ATTACHING"
        attempted = []
        shared = None
        failure = None
        detach_errors = []
        previous = {s: m.get("virtual_identity") for s, m in data["members"].items()}
        try:
            for slot in map(str, sorted(SLOTS)):
                member = data["members"][slot]
                # Fresh hosts/exclusions plus exact owned file before every attach.
                review, hosts = self.prerequisites(
                    self.detector(), require_temporary=False
                )
                self._validate_members(data, review)
                runner.validate_hosts(hosts, self.preparation.protected)
                runner.assert_owned(member)
                if runner.is_attached(member["path"]):
                    raise ProductionError(
                        "Unexpected existing attachment; ownership not assumed."
                    )
                member.update(state="ATTACHING", detach="ATTACHMENT ATTEMPTED")
                self._save(
                    data, f"Slot {slot}: ATTACHING exact owned production file.", log
                )
                attempted.append(member)
                mutation_step("attach owned production VHDX", dict(member=member.copy(), review=asdict(review)))
                runner.attach(member)
                member["state"] = "VERIFYING"
                self._save(
                    data,
                    f"Slot {slot}: attached; awaiting shared exact identity/CanPool snapshot.",
                    log,
                )
            data["state"] = "VERIFYING"
            self._save(
                data,
                "4/4 exact owned production images attached; VERIFYING simultaneous identity/CanPool.",
                log,
            )
            shared = verify_collection(
                runner.inspect_together(data["members"]),
                data["members"],
                previous=previous,
            )
            # Repeat the complete snapshot to cover changes across provider-query time.
            shared = verify_collection(
                runner.inspect_together(data["members"]),
                data["members"],
                previous=shared,
            )
            review, hosts = self.prerequisites(self.detector(), require_temporary=False)
            self._validate_members(data, review)
            runner.validate_hosts(hosts, self.preparation.protected)
            for slot, row in shared.items():
                data["members"][slot]["virtual_identity"] = row
                self._save(
                    data,
                    f"Slot {slot}: exact production identity PROVEN; CanPool=True; UniqueId={row['physical_unique_id']}; path={row['path']}.",
                    log,
                )
        except Exception as error:
            failure = error
        finally:
            for member in reversed(attempted):
                try:
                    runner.detach(member["path"])
                    if runner.is_attached(member["path"]):
                        raise ProductionError("Image remains attached")
                    member["detach"] = "DETACHED CLEANLY"
                    runner.assert_owned(member)
                    self._save(
                        data,
                        f"Slot {member['slot']}: DETACHED CLEANLY; persistent file retained.",
                        log,
                    )
                except Exception as error:
                    member["detach"] = "NEEDS REVIEW: " + str(error)
                    detach_errors.append(f"Slot {member['slot']}: {error}")
                    # Keep attempting every other owned detach even if metadata writing fails.
                    try:
                        self._save(data, member["detach"], log)
                    except Exception as save_error:
                        detach_errors.append("Manifest save failed: " + str(save_error))
        if not failure and not detach_errors:
            try:
                review, hosts = self.prerequisites(
                    self.detector(), require_temporary=False
                )
                self._validate_members(data, review)
                runner.validate_hosts(hosts, self.preparation.protected)
                for member in data["members"].values():
                    runner.assert_owned(member)
            except Exception as error:
                failure = error
        if failure or detach_errors:
            data.update(
                state="NEEDS REVIEW", error=str(failure or "; ".join(detach_errors))
            )
            self.verified_generation = None
            self._save(data, "Production set NEEDS REVIEW; " + data["error"], log)
            raise ProductionError(
                data["error"]
                + ("; " + "; ".join(detach_errors) if detach_errors else "")
            )
        for member in data["members"].values():
            member["state"] = "READY"
        data.update(
            state="READY",
            session=self.session_generation,
            verified_at=now(),
            verification_generation=uuid.uuid4().hex,
        )
        self._save(
            data,
            "4/4 production files CREATED, exact identities/CanPool VERIFIED simultaneously, DETACHED CLEANLY. Pool/final filesystem NOT CREATED.",
            log,
        )
        self.verified_generation = data["verification_generation"]
        return data

    def snapshot(self, data, *, observations=None, message=""):
        """One report model: recorded creation and current file proof are distinct."""
        recorded = sum(
            bool(m.get("created_at") and m.get("ownership"))
            for m in data["members"].values()
        )
        verified = bool(
            self.verified_generation
            and data.get("session") == self.session_generation
            and data.get("verification_generation") == self.verified_generation
            and data["state"] == "READY"
        )
        result = dict(
            state=data["state"],
            created=recorded,
            recorded_created=recorded,
            verified=4 if verified else 0,
            detached=sum(
                m.get("detach") == "DETACHED CLEANLY" for m in data["members"].values()
            ),
            generation=data["generation"],
            manifest_digest=digest(data),
            manifest=data,
            file_observations=observations,
            inspection_complete=observations is not None,
            resume_available=False,
            verification_available=False,
            message=message
            or "Manifest creation records; current file inspection pending. No automatic creation/attachment.",
        )
        if observations is not None:
            result.update(
                created=sum(v.get("owned", False) for v in observations.values()),
                detached=sum(v.get("detached", False) for v in observations.values()),
            )
            clean = len(observations) == 4 and not any(
                v.get("reason") for v in observations.values()
            )
            missing = sum(
                v.get("status") == "NOT CREATED" for v in observations.values()
            )
            complete = clean and result["created"] == 4
            result.update(
                resume_available=clean
                and 0 < result["created"] < 4
                and missing + result["created"] == 4,
                verification_available=complete,
                verified=4 if complete and verified else 0,
                state=("READY" if verified else "STALE")
                if complete
                else "NEEDS REVIEW",
            )
        return result

    @logged_operation
    def inspect(self, log=lambda _: None):
        """Serialized read-only reconciliation, including interrupted owned sets."""
        log = logged_callback('Production VHDX', log)
        with self.preparation.store.exclusive():
            return self._inspect(log)

    def _inspect(self, log):
        data = self.manifest.load()
        if not data:
            return dict(
                state="NOT CREATED",
                created=0,
                verified=0,
                detached=0,
                message="No production manifest. Creation requires explicit review and typed confirmation.",
            )
        runner = self.runner_factory()
        observations = None
        try:
            review, hosts = self.prerequisites(self.detector(), require_temporary=False)
            runner.validate_hosts(hosts, self.preparation.protected)
            observations = self._observe_files(data, review, runner)
            for slot, observation in observations.items():
                log(
                    f"Slot {slot}: current production file {observation['status']}; "
                    + observation.get(
                        "reason",
                        "exact path/manifest/native ownership checks completed.",
                    )
                )
            errors = [
                f"Slot {s}: {v['reason']}"
                for s, v in observations.items()
                if v.get("reason")
            ]
            if errors:
                self.verified_generation = None
            result = self.snapshot(data, observations=observations)
            found = result["created"]
            result["message"] = (
                f"{found}/4 currently owned files proven; {result['recorded_created']}/4 creation records. "
                + (
                    "; ".join(errors)
                    if errors
                    else "Production verification READY in this session."
                    if result["verified"]
                    else "Complete set: explicit verification required; no startup auto-attach."
                    if found == 4
                    else "Incomplete owned set: explicit resume review/typed confirmation required; existing files preserved."
                )
            )
            return result
        except Exception as error:
            self.verified_generation = None
            log("Production manifest/file observation NEEDS REVIEW: " + str(error))
            result = self.snapshot(data, observations=observations, message=str(error))
            result.update(
                state="NEEDS REVIEW",
                verified=0,
                resume_available=False,
                verification_available=False,
            )
            return result
        finally:
            runner.close()
