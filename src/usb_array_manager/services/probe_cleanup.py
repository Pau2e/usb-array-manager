"""Durable authorization latch for temporary probes, using PreparationStore."""

import json
import uuid
from dataclasses import asdict
from datetime import UTC, datetime

from usb_array_manager.services.application_logging import logged_operation, safety_event

from usb_array_manager.services.probe_cleanup_windows import ArtifactAbsenceReader
from usb_array_manager.services.probe_recovery import ABSENT_LEGACY, validate_resolution
from usb_array_manager.services.production_vhdx import token as virtual_disk_token
from usb_array_manager.services.vhdx_probe import DiskPartVhdxRunner, ELIGIBILITY_PROBE_BYTES
from usb_array_manager.services.vhdx_write_target import IDENTITY_FIELDS


class ProbeCleanupBlocked(ValueError):
    def __init__(self, message, *, details=""):
        self.summary = message
        self.details = details
        super().__init__(message + ("\n\n" + details if details else ""))


def _key(value):
    return str(value or "").strip().strip("{}").casefold()


def _virtual_id(value):
    """Use the existing native proof's UUID spelling for virtual identities only."""
    if not isinstance(value, str) or _key(value) in {"", "unknown", "none", "null"}:
        return ""
    # Preserve the prior case/outer-brace handling for opaque Storage IDs too.
    normalized = virtual_disk_token(_key(value))
    if normalized in {"", "UNKNOWN", "NONE", "NULL", str(uuid.UUID(int=0))}:
        return ""
    return normalized


class ProbeCleanupGate:
    def __init__(self, store):
        self.store = store
        self._fault = ""
        self._seen_pending = set()

    def _journal(self, data):
        journal = data.get("probe_cleanup", {"version": 1, "records": []})
        if (
            not isinstance(journal, dict)
            or journal.get("version") != 1
            or not isinstance(journal.get("records"), list)
        ):
            raise ProbeCleanupBlocked("Probe cleanup records cannot be trusted")
        seen = set()
        for record in journal["records"]:
            if (
                not isinstance(record, dict)
                or not record.get("id")
                or record["id"] in seen
                or record.get("state") not in {"RUNNING", "UNRESOLVED", "RESOLVED"}
                or not isinstance(record.get("source"), dict)
            ):
                raise ProbeCleanupBlocked(
                    "Invalid probe cleanup record; review required"
                )
            seen.add(record["id"])
            if record["state"] == "RESOLVED" and record.get("resolution") not in {
                "Same-operation proven cleanup",
                "No artifact created",
                "Read-only file-ID absence on proven volume; virtual-disk UniqueId absent",
                ABSENT_LEGACY,
            }:
                raise ProbeCleanupBlocked("Cleanup resolution evidence is missing")
            if record["state"] == "RESOLVED" and not isinstance(
                record.get("result"), dict
            ):
                raise ProbeCleanupBlocked("Resolved cleanup has no operation receipt")
            if "recovery" in record or record.get("resolution") == ABSENT_LEGACY:
                if record["state"] != "RESOLVED" or record.get("resolution") != ABSENT_LEGACY:
                    raise ProbeCleanupBlocked("Legacy recovery status conflicts with its evidence")
                validate_resolution(record)
        return journal

    def block_reason(self):
        if self._fault:
            return self._fault
        try:
            records = self._journal(self.store.load())["records"]
            if self._seen_pending - {r["id"] for r in records}:
                raise ProbeCleanupBlocked(
                    "Previously observed cleanup records disappeared; resolution is unproven"
                )
            pending = [r for r in records if r["state"] != "RESOLVED"]
            for record in pending:
                if record["id"] not in self._seen_pending:
                    safety_event("cleanup_unresolved", slot=record["source"].get("slot"),
                                 precondition="inspect_cleanup_journal", result="blocked",
                                 cleanup=record["state"], details={"receipt_id": record["id"]})
            self._seen_pending.update(r["id"] for r in pending)
            if not pending:
                return ""
            details = []
            for record in pending:
                result = record.get("result") or {}
                details.append(
                    f"Slot {record['source'].get('slot')}: {result.get('cleanup_status', record['state'])}; artifact: {result.get('leftover_path') or result.get('vhdx_path') or 'identity receipt unavailable'}; record {record['id']}"
                )
            return (
                "Unresolved temporary VHDX cleanup blocks further probes. Use read-only Recheck cleanup after safe recovery. Restart or pathname disappearance does not clear this block.\n"
                + "\n".join(details)
            )
        except Exception as error:  # noqa: BLE001 - unreadable authorization state must fail closed.
            safety_event("cleanup_unresolved", precondition="trusted_cleanup_journal", result="blocked",
                         cleanup="unproven", details={"exception": type(error).__name__})
            return f"Probe cleanup state unavailable; probes blocked: {error}"

    def require_clear(self):
        reason = self.block_reason()
        if reason:
            safety_event("cleanup_unresolved", precondition="clear_cleanup_journal", result="blocked",
                         cleanup="unproven", details={"reason": reason})
            raise ProbeCleanupBlocked(reason)

    @logged_operation
    def begin(self, device, performance=False):
        self.require_clear()
        with self.store.exclusive():
            self.require_clear()
            data = self.store.load()
            journal = self._journal(data)
            token = uuid.uuid4().hex
            journal["records"].append(
                {
                    "id": token,
                    "state": "RUNNING",
                    "source": asdict(device),
                    "performance": performance,
                    "started": datetime.now(UTC).isoformat(),
                }
            )
            data["probe_cleanup"] = journal
            self.store.save(data)  # Write-ahead: no worker starts without this.
            self._seen_pending.add(token)
            return token

    @logged_operation
    def begin_together(self, devices):
        """Commit all four write-ahead receipts before any shared worker starts."""
        devices = tuple(devices)
        if (
            len(devices) != 4
            or any(type(device.slot) is not int for device in devices)
            or {device.slot for device in devices} != {1, 2, 3, 4}
        ):
            raise ProbeCleanupBlocked("Exactly one cleanup receipt per slot 1–4 is required")
        self.require_clear()
        with self.store.exclusive():
            self.require_clear()
            data = self.store.load()
            journal = self._journal(data)
            group = uuid.uuid4().hex
            started = datetime.now(UTC).isoformat()
            tokens = {}
            for device in sorted(devices, key=lambda item: item.slot):
                token = uuid.uuid4().hex
                tokens[device.slot] = token
                journal["records"].append({
                    "id": token, "state": "RUNNING", "source": asdict(device),
                    "kind": "together", "group": group, "performance": False,
                    "started": started,
                })
            data["probe_cleanup"] = journal
            self.store.save(data)
            self._seen_pending.update(tokens.values())
            return tokens

    def _together_records(self, journal, tokens):
        if (
            not isinstance(tokens, dict)
            or any(type(slot) is not int for slot in tokens)
            or set(tokens) != {1, 2, 3, 4}
            or any(not isinstance(token, str) or not token for token in tokens.values())
            or len(set(tokens.values())) != 4
        ):
            raise ProbeCleanupBlocked("The four-member operation receipt is missing or ambiguous")
        records = {}
        for slot, token in tokens.items():
            matches = [r for r in journal["records"] if r["id"] == token]
            if (
                len(matches) != 1
                or matches[0]["state"] != "RUNNING"
                or matches[0].get("kind") != "together"
                or matches[0]["source"].get("slot") != slot
                or not isinstance(matches[0].get("group"), str)
                or not matches[0]["group"]
            ):
                raise ProbeCleanupBlocked("Four-member result conflicts with its durable operation receipt")
            records[slot] = matches[0]
        if len({record["group"] for record in records.values()}) != 1:
            raise ProbeCleanupBlocked("Four-member receipts belong to different operations")
        return records

    @staticmethod
    def _together_result(member, record):
        """Use the existing reconciliation receipt shape without adopting a path."""
        source = record["source"]
        expected = (
            source.get("storage_unique_id") or source.get("container_id")
            or source.get("pnp_device_id") or source.get("device_path")
        )
        if not _key(expected) or _key(member.source_identity) != _key(expected):
            raise ProbeCleanupBlocked("Four-member result physical identity conflicts with its operation receipt")
        return {
            "slot": member.slot,
            "status": member.status,
            "vhdx_path": member.vhdx_path,
            "virtual_disk": asdict(member.disk) if member.disk is not None else None,
            "cleanup_status": member.cleanup_status,
            "leftover_path": member.leftover_path,
            "may_remain_attached": member.may_remain_attached,
            "cleanup_identity": member.cleanup_identity,
            "cleanup_attachment_identity": member.cleanup_attachment_identity,
            "source_identity": member.source_identity,
            "explanation": member.reason,
        }

    @staticmethod
    def _check_together_evidence(record, receipt):
        previous = record.get("result") or {}
        if previous.get("vhdx_path") and previous["vhdx_path"] != receipt["vhdx_path"]:
            raise ProbeCleanupBlocked("Original temporary file path receipt changed")
        if previous.get("cleanup_identity") and previous["cleanup_identity"] != receipt["cleanup_identity"]:
            raise ProbeCleanupBlocked("Original temporary file identity receipt changed")
        before = previous.get("cleanup_attachment_identity") or {}
        after = receipt.get("cleanup_attachment_identity") or {}
        for field in ("path", "file_volume", "file_index", "image_id", "logical_bytes", "disk_unique_id"):
            if before.get(field) is not None:
                old, new = before[field], after.get(field)
                if field in {"image_id", "disk_unique_id"}:
                    old, new = _virtual_id(old), _virtual_id(new)
                    if not old or not new:
                        raise ProbeCleanupBlocked("Original attachment identity receipt unavailable: " + field)
                if old != new:
                    raise ProbeCleanupBlocked("Original attachment identity receipt changed: " + field)
        old_disk = previous.get("virtual_disk") or {}
        new_disk = receipt.get("virtual_disk") or {}
        for field in ("identity", "storage_unique_id"):
            if old_disk.get(field) and (
                not _virtual_id(old_disk[field])
                or _virtual_id(old_disk[field]) != _virtual_id(new_disk.get(field))
            ):
                raise ProbeCleanupBlocked("Original virtual-disk identity receipt changed: " + field)

    @staticmethod
    def _together_deletion_proven(member):
        identity = member.cleanup_identity
        if (
            not isinstance(identity, dict)
            or any(identity.get(field) is None for field in (
                "canonical_path", "volume", "file_id", "legacy_volume", "legacy_index", "created"
            ))
            or not identity.get("canonical_path") or not identity.get("file_id")
            or not identity.get("legacy_index")
        ):
            return False
        if member.cleanup_status == "Temporary file deleted; never attached":
            return member.disk is None and member.cleanup_attachment_identity is None
        if member.cleanup_status != "Detached and temporary file deleted":
            return False
        attachment = member.cleanup_attachment_identity
        disk = member.disk
        unique = _virtual_id(disk.storage_unique_id) if disk is not None else ""
        if (
            not isinstance(attachment, dict) or attachment.get("attachment_verified") is not True
            or any(attachment.get(field) in (None, "", "Unknown") for field in IDENTITY_FIELDS)
            or not _virtual_id(attachment["image_id"])
            or not unique
            or _virtual_id(disk.identity) != unique
            or _virtual_id(attachment["disk_unique_id"]) != unique
            or _key(attachment["path"]) != _key(identity["canonical_path"])
            or attachment["file_volume"] != identity["legacy_volume"]
            or attachment["file_index"] != identity["legacy_index"]
            or attachment["logical_bytes"] != ELIGIBILITY_PROBE_BYTES
        ):
            return False
        return True

    @logged_operation
    def update_together(self, tokens, member):
        """Checkpoint original evidence; a checkpoint never resolves RUNNING."""
        try:
            with self.store.exclusive():
                data = self.store.load()
                journal = self._journal(data)
                records = self._together_records(journal, tokens)
                if type(member.slot) is not int or member.slot not in records:
                    raise ProbeCleanupBlocked("Checkpoint belongs to an unexpected slot")
                record = records[member.slot]
                receipt = self._together_result(member, record)
                self._check_together_evidence(record, receipt)
                record["result"] = receipt
                record["updated_at"] = datetime.now(UTC).isoformat()
                data["probe_cleanup"] = journal
                self.store.save(data)
        except Exception as error:
            self._fault = f"Four-member cleanup evidence could not be persisted; probes blocked: {error}"
            raise ProbeCleanupBlocked(self._fault) from error

    @logged_operation
    def complete_together(self, tokens, result):
        """Save every member outcome atomically; incomplete cleanup stays blocked."""
        try:
            with self.store.exclusive():
                data = self.store.load()
                journal = self._journal(data)
                records = self._together_records(journal, tokens)
                if (
                    len(result.members) != 4
                    or any(type(member.slot) is not int for member in result.members)
                    or {member.slot for member in result.members} != set(records)
                ):
                    raise ProbeCleanupBlocked("Four-member result has missing or duplicated slot receipts")
                resolved = []
                for member in result.members:
                    record = records[member.slot]
                    receipt = self._together_result(member, record)
                    self._check_together_evidence(record, receipt)
                    no_residual = not member.leftover_path and not member.may_remain_attached
                    successful = (
                        no_residual and member.status != "CLEANUP FAILED"
                        and self._together_deletion_proven(member)
                    )
                    not_started = (
                        no_residual and member.status != "CLEANUP FAILED" and member.disk is None
                        and member.cleanup_identity is None
                        and member.cleanup_attachment_identity is None
                        and member.cleanup_status in {"No owned temporary file", "No temporary file created", "Not needed"}
                    )
                    record["result"] = receipt
                    record["state"] = "RESOLVED" if successful or not_started else "UNRESOLVED"
                    record["resolution"] = (
                        "Same-operation proven cleanup" if successful else
                        "No artifact created" if not_started else ""
                    )
                    if record["state"] == "RESOLVED":
                        resolved.append(record["id"])
                if result.status == "READY" and (
                    len(resolved) != 4 or any(member.status != "READY" for member in result.members)
                ):
                    raise ProbeCleanupBlocked("READY conflicts with incomplete member cleanup")
                data["probe_cleanup"] = journal
                self.store.save(data)
                self._seen_pending.difference_update(resolved)
                for record in records.values():
                    if record["state"] == "UNRESOLVED":
                        safety_event("cleanup_unresolved", slot=record["source"]["slot"],
                                     precondition="complete_together", result="blocked",
                                     cleanup=record["result"]["cleanup_status"],
                                     details={"receipt_id": record["id"]})
        except Exception as error:
            self._fault = f"Four-member cleanup outcome could not be persisted; probes blocked: {error}"
            raise ProbeCleanupBlocked(self._fault) from error

    @logged_operation
    def complete(self, token, result):
        try:
            with self.store.exclusive():
                data = self.store.load()
                journal = self._journal(data)
                matches = [
                    r
                    for r in journal["records"]
                    if r["id"] == token and r["state"] == "RUNNING"
                ]
                if len(matches) != 1 or result.slot != matches[0]["source"].get("slot"):
                    raise ProbeCleanupBlocked(
                        "Probe result does not match its durable operation receipt"
                    )
                record = matches[0]
                source = record["source"]
                expected = (
                    source.get("storage_unique_id")
                    or source.get("container_id")
                    or source.get("pnp_device_id")
                    or source.get("device_path")
                )
                if _key(result.source_identity) != _key(expected):
                    raise ProbeCleanupBlocked(
                        "Probe result physical identity conflicts with its operation receipt"
                    )
                record["result"] = asdict(result)
                successful = (
                    result.cleanup_status == "Detached and temporary file deleted"
                    and not result.leftover_path
                )
                not_started = (
                    not result.vhdx_path
                    and result.virtual_disk is None
                    and not result.leftover_path
                    and result.attach_status in {"Not started", "Not attached"}
                    and result.cleanup_status
                    in {"Not needed", "No temporary file created"}
                )
                record["state"] = (
                    "RESOLVED" if successful or not_started else "UNRESOLVED"
                )
                record["resolution"] = (
                    "Same-operation proven cleanup"
                    if successful
                    else "No artifact created"
                    if not_started
                    else ""
                )
                data["probe_cleanup"] = journal
                self.store.save(data)
                if record["state"] == "RESOLVED":
                    self._seen_pending.discard(token)
                else:
                    safety_event("cleanup_unresolved", slot=result.slot, precondition="complete_probe",
                                 result="blocked", cleanup=result.cleanup_status,
                                 details={"receipt_id": token})
        except Exception as error:
            # The durable RUNNING marker remains after failed completion writes.
            self._fault = (
                f"Probe cleanup outcome could not be persisted; probes blocked: {error}"
            )
            raise ProbeCleanupBlocked(self._fault) from error

    def reconciled(self, result):
        try:
            return any(
                r["state"] == "RESOLVED"
                and r.get("result") == json.loads(json.dumps(asdict(result)))
                and (r.get("resolution", "").startswith("Read-only file-ID absence")
                     or r.get("resolution") == ABSENT_LEGACY)
                for r in self._journal(self.store.load())["records"]
            )
        except Exception:  # noqa: BLE001 - unknown reconciliation evidence cannot authorize a probe.
            return False

    @staticmethod
    def _recheck_details(record, result, *, incomplete=False):
        """Explain a failed check without treating diagnostic text as proof."""
        result = result if isinstance(result, dict) else {}
        identity = result.get("cleanup_identity")
        disk = result.get("virtual_disk")
        disk = disk if isinstance(disk, dict) else {}
        attachment = result.get("cleanup_attachment_identity")
        attachment = attachment if isinstance(attachment, dict) else {}
        unique = disk.get("storage_unique_id")
        lines = [f"Slot: {record['source'].get('slot', 'unknown')}"]
        if incomplete:
            missing = []
            if not isinstance(identity, dict) or not identity:
                missing.append("original file identity")
            if not _virtual_id(unique):
                missing.append("original virtual-disk Storage UniqueId")
            lines.append("Missing evidence: " + ", ".join(missing) + ".")
            lines.append("Recheck cannot reconstruct this receipt; the original artifact needs recovery review.")
        failure = result.get("diagnostic_details")
        if isinstance(failure, str) and failure.strip():
            lines.append("Original operation diagnostic: " + failure.splitlines()[0][:1000])
        lines.extend([
            f"Cleanup record: {record['id']}",
            f"Operation started: {record.get('started', 'unknown')}",
            "Original artifact: " + str(result.get("leftover_path") or result.get("vhdx_path") or "not recorded"),
            "Saved file identity: " + ("available" if isinstance(identity, dict) and identity else "missing or invalid"),
            "Saved virtual-disk Storage UniqueId: " + (str(unique) if _virtual_id(unique) else "missing or invalid"),
            "Saved native VHDX image ID: " + str(attachment.get("image_id") or "not recorded"),
            "Saved attachment confirmation: " + ("confirmed" if attachment.get("attachment_verified") is True else "not confirmed"),
        ])
        if incomplete:
            lines.extend([
                "Live file/disk absence was not checked: the original receipt is incomplete.",
                "Next step: recover and verify the original artifact using its retained file/native image identity. "
                "A native image ID, a log message, or a missing pathname cannot replace the missing Storage UniqueId receipt.",
                "Repeating Recheck cannot reconstruct that missing receipt. Keep the record and original artifact for recovery review.",
            ])
        else:
            lines.append(
                "Next step: resolve the specific evidence failure above, then run Recheck again. "
                "The original file-ID and virtual-disk absence must both be proven before the block can clear."
            )
        lines.append("Recheck does not detach or delete files. The cleanup block remains in place.")
        return "\n".join(lines)

    def _reconcile_record(self, record, reader, runner, progress):
        result = record.get("result") or {}
        if not isinstance(result, dict):
            raise ProbeCleanupBlocked("Original operation receipt is invalid")
        identity = result.get("cleanup_identity")
        disk = result.get("virtual_disk") or {}
        if not isinstance(disk, dict):
            raise ProbeCleanupBlocked("Original virtual-disk identity receipt is invalid")
        unique = _virtual_id(disk.get("storage_unique_id"))
        if not isinstance(identity, dict) or not identity or not unique:
            raise ProbeCleanupBlocked(
                "Original file/disk identity receipt is incomplete; cleanup remains unresolved",
                details=self._recheck_details(record, result, incomplete=True),
            )
        # Legacy records may lack these additional receipts, but any evidence
        # that is present must agree before absence can count. Never recover
        # authorization from free-text diagnostics or a different ID namespace.
        attachment = result.get("cleanup_attachment_identity")
        if attachment is not None and not isinstance(attachment, dict):
            raise ProbeCleanupBlocked("Original attachment identity receipt is invalid")
        for available, field in ((disk, "identity"), (attachment or {}, "disk_unique_id")):
            if field in available and _virtual_id(available[field]) != unique:
                raise ProbeCleanupBlocked("Original virtual-disk identity receipts conflict")
        progress("Checking the original artifact by file ID (read-only).")
        if reader.absent(identity) is not True:
            raise ProbeCleanupBlocked(
                "Original artifact still exists by file ID, possibly under another name, or its absence is unproven"
            )
        progress("Checking the original virtual-disk identity in Windows (read-only).")
        observed = json.loads(runner._run_powershell("""
$disks=@(Get-Disk -ErrorAction Stop | ForEach-Object { [string]$_.UniqueId })
$physical=@(Get-PhysicalDisk -ErrorAction Stop | ForEach-Object { [string]$_.UniqueId })
[pscustomobject]@{disks=$disks; physical=$physical}|ConvertTo-Json -Compress
"""))
        if not isinstance(observed, dict):
            raise ProbeCleanupBlocked("Complete virtual-disk absence inventory is unproven")
        for field in ("disks", "physical"):
            values = observed.get(field)
            if (not isinstance(values, list) or not values
                    or any(not _virtual_id(v) for v in values)):
                raise ProbeCleanupBlocked("Complete virtual-disk absence inventory is unproven")
            if unique in {_virtual_id(v) for v in values}:
                raise ProbeCleanupBlocked("Original virtual-disk identity is still present")
        progress("Rechecking file-ID absence after Windows inventory (read-only).")
        if reader.absent(identity) is not True:
            raise ProbeCleanupBlocked("Artifact absence changed during reconciliation")
        record["state"] = "RESOLVED"
        record["resolution"] = "Read-only file-ID absence on proven volume; virtual-disk UniqueId absent"
        record["resolved_at"] = datetime.now(UTC).isoformat()

    @logged_operation
    def reconcile(self, reader=None, runner=None, *, progress=None):
        reader = reader or ArtifactAbsenceReader()
        runner = runner or DiskPartVhdxRunner()
        progress = progress or (lambda _message: None)
        with self.store.exclusive():
            data = self.store.load()
            journal = self._journal(data)
            if self._seen_pending - {r["id"] for r in journal["records"]}:
                raise ProbeCleanupBlocked(
                    "Missing cleanup records cannot be reconciled"
                )
            pending = [record for record in journal["records"] if record["state"] != "RESOLVED"]
            for index, record in enumerate(pending, 1):
                progress(f"Checking saved cleanup receipt {index}/{len(pending)} (Slot {record['source'].get('slot', 'unknown')}).")
                try:
                    self._reconcile_record(record, reader, runner, progress)
                except Exception as error:
                    safety_event("cleanup_unresolved", slot=record["source"].get("slot"),
                                 precondition="prove_cleanup_absence", result="blocked",
                                 cleanup=record["state"], details={"receipt_id": record["id"]})
                    if isinstance(error, ProbeCleanupBlocked) and error.details:
                        raise
                    raise ProbeCleanupBlocked(
                        str(error), details=self._recheck_details(record, record.get("result")),
                    ) from error
            if pending:
                progress("All absence checks passed. Saving verified cleanup results on this PC.")
                data["probe_cleanup"] = journal
                self.store.save(data)
            self._seen_pending.clear()
        self._fault = ""
        return (
            "Cleanup strongly reconciled. Temporary probes are allowed again."
            if pending else "No unresolved cleanup records. No live absence check was needed."
        )
