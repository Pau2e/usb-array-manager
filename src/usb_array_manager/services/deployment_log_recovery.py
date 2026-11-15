"""Separate human authorization for Windows log replay on proven original files."""
import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from usb_array_manager.services.application_logging import operation_metadata, safety_event
from usb_array_manager.services.host_preparation import now
from usb_array_manager.services.mutation_receipts import MutationJournal, mutation_step, mutation_result
from usb_array_manager.services.production_vhdx import ProductionError, digest, token
from usb_array_manager.services.state_file import StateFile, StateError
from usb_array_manager.services.vhdx_write_target import VHDX_IMAGE_ID_KIND

OPERATION = "StorageDeploymentService.recover_logs"
KIND = "REPLAY_ORIGINAL_VHDX_LOGS"
SLOTS = {"1", "2", "3", "4"}


class LogRecoveryStore:
    """An independent write-once marker prevents erased receipts being forgotten."""
    def __init__(self, directory):
        self.path = Path(directory) / "vhdx_log_recovery.json"

    def load(self):
        data = StateFile(self.path).read(dict(schema_version=1, marker=None))
        marker = data.get("marker")
        if type(data.get("schema_version")) is not int or data["schema_version"] != 1 or "marker" not in data or (marker is not None and (
            not isinstance(marker, dict) or marker.get("kind") != KIND
            or not {"operation_id", "source", "plan_digest", "boot_time", "created_at"} <= marker.keys()
        )):
            raise StateError("Untrusted VHDX log recovery marker.")
        return data

    def begin(self, plan):
        data = self.load()
        if data["marker"] is not None:
            raise ProductionError("A source log recovery intent already exists; inspect its evidence before any retry.")
        data["marker"] = dict(kind=KIND, operation_id=operation_metadata()["operation_id"],
                              source=plan["source"], plan_digest=digest(plan), boot_time=plan["boot_time"], created_at=now())
        StateFile(self.path).commit(data)
        return self.load()["marker"]


@dataclass(frozen=True)
class LogRecoveryReview:
    payload_json: str

    @property
    def payload(self):
        return json.loads(self.payload_json)

    @property
    def phrase(self):
        return "REPLAY VHDX LOGS " + self.payload["backend_plan"]["deployment_id"][:8].upper()

    def describe(self):
        p = self.payload
        lines = ["Authorize Windows log replay on these FOUR ORIGINAL VHDX files only.",
                 "Windows may write their internal metadata while opening them. This operation does not attach them.",
                 "No pool/mirror creation, partitioning, formatting, deletion or automatic restoration is authorized.",
                 "Source identity is proven through pinned original file keys, exact byte hashes and native verification of disposable copies.",
                 "All four byte-exact backups and disposable-copy recovery tests passed. Full integrity is not proven.",
                 "Keep other storage tools closed. Partial results are retained and require human review; no automatic retry."]
        for slot, m in sorted(p["backend_plan"]["members"].items()):
            proof = p["proofs"][slot]
            lines += [f"Slot {slot}: host serial {m['host_key']['serial']}",
                      f"Host Volume GUID: {m['host_volume']}", f"Original: {m['path']}",
                      f"Original file key: {proof['source_file_key']}",
                      f"Original SHA-256: {proof['source_sha256']}",
                      f"Verified backup: {proof['backup_path']}",
                      f"Verified copy VHDX ID: {proof['trial_native_info']['image_id']}"]
        lines.append("After log recovery, review reattaching the four original members separately; the 48 GiB mirror plan needs its own later confirmation.")
        return "\n".join(lines)


@dataclass(frozen=True)
class LogRecoveryConfirmation:
    review: LogRecoveryReview
    phrase: str

    def check(self):
        if self.phrase != self.review.phrase:
            raise ProductionError("Exact log-recovery-only typed confirmation is required.")


def _sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def validate_native(member, info):
    if (token(info["image_id"]) != token(member["expected_image_id"])
        or token(info["image_id"]) != token(member["ownership"]["image_id"])
        or info["image_id_kind"] != VHDX_IMAGE_ID_KIND
        or info["logical_bytes"] != member["logical_bytes"]
        or info["dynamic"] is not True or info["vhdx"] is not True or info["attached"] is not False):
        raise ProductionError("Recovered VHDX native identity/type/size/detached proof does not match the original member.")


def validate_copy_proof(member, proof):
    if (str(proof["slot"]) != str(member["slot"]) or proof["source_path"] != member["path"]
        or proof["source_file_key"] != member["ownership"]["file_key"]
        or not _sha(proof["source_sha256"]) or proof["backup_sha256"] != proof["source_sha256"]
        or proof["trial_sha256_before"] != proof["source_sha256"]
        or proof["source_headers_before"]["status"] != "NONZERO_LOG_GUID"
        or proof["source_headers_after"] != proof["source_headers_before"]
        or proof["trial_headers_after"]["status"] != "NO_LOG_INDICATOR"
        or not _sha(proof["trial_sha256_after"])
        or Path(proof["backup_path"]).parent != Path(proof["backup_dir"])
        or Path(proof["trial_path"]).parent != Path(proof["backup_dir"])
        or not proof["backup_path"] or proof["backup_path"] == proof["trial_path"]
        or proof["backup_path"] == member["path"] or proof["trial_path"] == member["path"]):
        raise ProductionError("Source/backup/disposable-copy proof is incomplete or changed.")
    keys = [proof[name] for name in ("source_file_key", "backup_file_key", "trial_file_key")]
    if any(not isinstance(key, dict) or not key for key in keys) or len({digest(key) for key in keys}) != 3:
        raise ProductionError("Reference, disposable copy and source must have distinct proven file keys.")
    validate_native(member, proof["trial_native_info"])


def validate_replayed(member, proof, result):
    if (result["recovered"] is not True or str(result["slot"]) != str(member["slot"])
        or result["source_path"] != member["path"] or result["source_file_key"] != proof["source_file_key"]
        or result["source_sha256_before"] != proof["source_sha256"]
        or not _sha(result["source_sha256_after"])
        or result["backup_path"] != proof["backup_path"] or result["backup_sha256"] != proof["source_sha256"]
        or result["backup_dir"] != proof["backup_dir"] or result["backup_file_key"] != proof["backup_file_key"]
        or result["source_headers_before"] != proof["source_headers_before"]
        or result["source_headers_after"]["status"] != "NO_LOG_INDICATOR"):
        raise ProductionError("Source log replay postconditions are unproven.")
    validate_native(member, result["native_info"])


def validate_log_recovery_receipt(d, operations, source, marker):
    candidates = [r for r in operations.values() if r["operation_type"] == OPERATION and r["steps"]]
    if marker is None and not candidates:
        return None
    try:
        if marker is None or len(candidates) != 1:
            raise ProductionError("A unique source log recovery marker/receipt is required.")
        record, = candidates
        result = record["postcondition"]
        plan = result["authorized"]
        members = plan["backend_plan"]["members"]
        valid = (record["status"] == "SUCCEEDED" and result["status"] == "LOGS RECOVERED"
                 and result["kind"] == KIND and plan["kind"] == KIND
                 and marker["operation_id"] == record["operation_id"] == result["operation_id"]
                 and marker["source"] == result["source"] == plan["source"] == source
                 and result["marker"] == marker and marker["plan_digest"] == digest(plan)
                 and marker["boot_time"] == plan["boot_time"] == result["boot_time"]
                 and digest(result["previous_deployment"]) == digest(d)
                 and members == d["authorized"]["members"] and set(plan["proofs"]) == set(result["members"]) == SLOTS
                 and json.loads(record["authorized_identity_snapshot"]["review"]["payload_json"]) == plan
                 and record["authorized_identity_snapshot"]["phrase"] == LogRecoveryReview(json.dumps(plan)).phrase
                 and [s["command"] for s in record["steps"]] == [f"REPLAY_LOG_SLOT_{i}" for i in range(1, 5)]
                 and all(s["final_identity_proof"]["authorized"] == plan
                         and s["result"]["status"] == "VERIFIED"
                         and s["result"]["postcondition"] == result["members"][str(i)]
                         for i, s in enumerate(record["steps"], 1)))
        for slot, member in members.items():
            validate_copy_proof(member, plan["proofs"][slot])
            validate_replayed(member, plan["proofs"][slot], result["members"][slot])
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError("VHDX log recovery evidence is incomplete or untrusted; preserve files and review the original receipt.")
    return dict(operation_id=record["operation_id"], receipt_digest=digest(record), marker_digest=digest(marker),
                boot_time=result["boot_time"], members=result["members"])


class LogRecovery:
    def __init__(self, service):
        self.service = service
        self.marker_store = LogRecoveryStore(service.preparation.store.path.parent)

    def _runner(self):
        from usb_array_manager.services.vhdx_log_recovery_windows import WindowsLogRecoveryRunner
        return getattr(self.service, "log_recovery_runner_factory", WindowsLogRecoveryRunner)()

    def _source(self, data):
        s = self.service
        operations = MutationJournal(s.preparation.store.path.parent / "mutation_operations.json").load()["operations"]
        current = operation_metadata()["operation_id"]
        if any((r["operation_type"] in {OPERATION, "StorageDeploymentService.reattach_members", "StorageDeploymentService.revise_deployment"})
               and r["steps"] and r["operation_id"] != current for r in operations.values()):
            raise ProductionError("A recovery/attachment/revised mutation already exists; inspect its evidence before another recovery.")
        return s.revision_source(data["deployment"], operations)

    def _check(self, plan, runner, recovered, marker=None):
        s = self.service
        data = s.store.load()
        if self._source(data) != plan["source"] or data["_state_revision"] != plan["state_revision"]:
            raise ProductionError("Historical deployment evidence changed after log recovery review.")
        actual_marker = self.marker_store.load()["marker"]
        if actual_marker != marker:
            raise ProductionError("Source recovery intent changed; no automatic retry or adoption.")
        if s._continuation_boot(runner, data["deployment"]) != plan["boot_time"]:
            raise ProductionError("Windows boot changed after recovery review.")
        s._revalidate_context(plan["backend_plan"], runner, allowed=plan["source"])
        if runner.no_storage_jobs() is not True or runner.environment() != plan["environment"]:
            raise ProductionError("Storage topology/jobs changed; source log recovery is blocked.")
        for slot, member in plan["backend_plan"]["members"].items():
            if runner.is_detached_recovery(member) is not True:
                raise ProductionError("Log recovery requires no currently attached virtual images; no automatic detach.")
            if slot in recovered:
                runner.verify_recovered(member, recovered[slot])
            elif slot in plan["proofs"]:
                validate_copy_proof(member, plan["proofs"][slot])
                runner.verify_recovery_source(member, plan["proofs"][slot])
        return data["deployment"]

    def review(self, log):
        s = self.service
        with s.preparation.store.exclusive():
            if self.marker_store.load()["marker"] is not None:
                raise ProductionError("Source log recovery already has durable intent; inspect the recorded outcome before continuing.")
            data = s.store.load()
            source = self._source(data)
            runner = self._runner()
            try:
                backend = dict(data["deployment"]["authorized"])
                backend.pop("continuation")
                backend.update(fingerprints=s._fingerprints(), reviewed_at=now())
                environment = runner.environment()
                if environment != dict(subsystem_id=backend["subsystem_id"], pools=backend["other_pools"]):
                    raise ProductionError("Recovery requires the recorded pool absent and unrelated topology unchanged.")
                plan = dict(kind=KIND, source=source, backend_plan=backend, environment=environment, proofs={},
                            state_revision=data["_state_revision"], boot_time=s._continuation_boot(runner, data["deployment"]))
                self._check(plan, runner, {})
                directory = s.preparation.store.path.parent / "backups" / ("log-recovery-" + uuid.uuid4().hex)
                directory.mkdir(parents=True, exist_ok=False)
                plan["backup_directory"] = str(directory)
                for slot, member in sorted(backend["members"].items()):
                    log(f"Slot {slot}/4: preserving original bytes and testing Windows log replay on a disposable copy only…")
                    self._check(plan, runner, {})
                    proof = runner.prepare_copy_proof(member, directory)
                    validate_copy_proof(member, proof)
                    plan["proofs"][slot] = proof
                    safety_event("vhdx_log_recovery_copy_verified", slot=int(slot), result="DISPOSABLE_COPY_ONLY",
                                 precondition="byte_exact_source_backup_and_native_copy_identity", details=proof)
                self._check(plan, runner, {})
                log("All four backups and disposable-copy native identity tests passed. Original writes require separate typed confirmation.")
                return LogRecoveryReview(json.dumps(plan, sort_keys=True))
            finally:
                runner.close()

    def execute(self, confirmation, log):
        if not isinstance(confirmation, LogRecoveryConfirmation):
            raise ProductionError("A typed source-log-recovery confirmation is required.")
        confirmation.check()
        plan = confirmation.review.payload
        if plan.get("kind") != KIND or set(plan.get("proofs", {})) != SLOTS:
            raise ProductionError("Four complete disposable-copy proofs are required before source log recovery.")
        s = self.service
        directory = Path(plan["backup_directory"])
        if (directory.parent != s.preparation.store.path.parent / "backups"
            or re.fullmatch("log-recovery-[0-9a-f]{32}", directory.name) is None
            or any(p["backup_dir"] != str(directory) for p in plan["proofs"].values())):
            raise ProductionError("Copy evidence must remain in the reviewed application recovery directory.")
        with s.preparation.store.exclusive():
            runner = self._runner()
            recovered = {}
            try:
                d = self._check(plan, runner, recovered)
                expected = dict(d["authorized"])
                expected.pop("continuation")
                expected.update(fingerprints=s._fingerprints(), reviewed_at=plan["backend_plan"]["reviewed_at"])
                if plan["backend_plan"] != expected or plan["environment"] != dict(subsystem_id=expected["subsystem_id"], pools=expected["other_pools"]):
                    raise ProductionError("Recovery targets/configuration changed after confirmation.")
                runner.pin_recovery_set(plan["backend_plan"]["members"], plan["proofs"])
                self._check(plan, runner, recovered)
                marker = self.marker_store.begin(plan)
                for slot, member in sorted(plan["backend_plan"]["members"].items()):
                    log(f"Slot {slot}/4: checking approved original bytes, backup, host and history before source log replay…")
                    self._check(plan, runner, recovered, marker)
                    mutation_step("REPLAY_LOG_SLOT_" + slot, dict(authorized=plan, marker=marker, slot=slot, recovered=recovered))
                    self._check(plan, runner, recovered, marker)
                    result = runner.replay_log(member, plan["proofs"][slot])
                    validate_replayed(member, plan["proofs"][slot], result)
                    recovered[slot] = result
                    mutation_result(dict(slot=slot, action="Windows information-only open with writable backing store"), result)
                    log(f"Slot {slot}/4: native original identity/readability and cleared log indicator verified; no attachment.")
                self._check(plan, runner, recovered, marker)
                return dict(operation_metadata(), status="LOGS RECOVERED", kind=KIND, source=plan["source"],
                            authorized=plan, marker=marker, boot_time=plan["boot_time"], members=recovered,
                            previous_deployment=d)
            finally:
                runner.close()
