"""Separately confirmed completion of one proven, still-empty 48 GiB mirror."""
import hashlib
import json
from pathlib import Path
import traceback

from usb_array_manager.services.application_logging import operation_metadata
from usb_array_manager.services.host_preparation import now
from usb_array_manager.services.mutation_receipts import MutationJournal
from usb_array_manager.services.production_vhdx import digest
from usb_array_manager.services.storage_layout import MIRROR, layout_for_plan

OPERATION = "StorageDeploymentService.finalize_deployment"
STOP_REASON = "Active or unknown storage jobs block revised deployment."
REMAINING = ("DISK_INITIALIZED", "PARTITION_CREATED", "FORMAT_COMPLETED", "IO_VERIFIED")
REVIEW_KEYS = {"boot_time", "state_revision", "observed_digest", "code_hashes"}


def finalization_code_hashes():
    root = Path(__file__).parent
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in (
        "deployment_finalization.py", "storage_deployment.py", "storage_deployment_windows.py",
        "mutation_receipts.py", "production_windows.py", "vhdx_write_target.py", "storage_layout.py",
    )}


def _base_plan(d, fingerprints, reviewed_at):
    plan = dict(d["authorized"])
    plan.pop("revision")
    return dict(plan, fingerprints=fingerprints, reviewed_at=reviewed_at)


def mirror_finalization_source(d, operations, log_marker=None):
    """Validate immutable history without loading/recursing into journal.summary."""
    from usb_array_manager.services.storage_deployment import (
        StorageDeploymentService as Service, DeploymentError, DeploymentReview, verify_observation,
    )
    try:
        previous = d["previous_deployment"]
        source = Service.revision_with_attachments(previous, operations, log_marker=log_marker)
        auth = d["authorized"]
        if layout_for_plan(auth) != MIRROR:
            raise DeploymentError('Legacy finalization is limited to the original Mirror profile.')
        binding = auth["revision"]
        record = operations[d["operation_id"]]
        step, = record["steps"]
        expected = dict(previous["authorized"])
        expected.pop("continuation")
        expected.update(size=48 * 1024**3, fingerprints=auth["fingerprints"], reviewed_at=auth["reviewed_at"])
        reviewed = dict(auth)
        reviewed.pop("revision")
        valid = (
            d["status"] == "RECOVERY REQUIRED" and d["stage"] == "MIRROR_CREATED"
            and d["pending_stage"] is None and not d.get("finalized_from")
            and d.get("io_verified") is False
            and set(d["identities"]) == {"pool_id", "mirror_id", "disk_id"}
            and d["identities"]["pool_id"] == previous["identities"]["pool_id"]
            and reviewed == expected
            and set(binding) == set(source) | {"boot_time", "state_revision", "observed_digest"}
            and all(binding[k] == v for k, v in source.items())
            and d["revised_from"] == {k: source[k] for k in (
                "operation_id", "receipt_digest", "deployment_digest", "ancestors")}
            and d["member_proof"] == Service._current_proof(previous, source)
            and record["operation_type"] == "StorageDeploymentService.revise_deployment"
            and record["status"] == "NEEDS_REVIEW" and record.get("ended_at")
            and record["session_id"] == d["session_id"]
            and record["postcondition"] is None
            and record["exception"] == d["exception"] == STOP_REASON
            and json.loads(record["authorized_identity_snapshot"]["review"]["payload_json"]) == auth
            and record["authorized_identity_snapshot"]["phrase"] == DeploymentReview(json.dumps(auth)).phrase
            and step["command"] == "MIRROR_CREATED"
            and step["final_identity_proof"] == dict(
                authorized=auth, identities=previous["identities"], member_proof=d["member_proof"])
            and step["result"]["status"] == "VERIFIED"
            and step["result"]["command_result"] == dict(mirror_id=d["identities"]["mirror_id"])
            and step["result"]["postcondition"] == d["observed"]
            and digest(record["recovery_evidence"]["deployment"]) == digest(d)
        )
        verify_observation(auth, d, d["observed"], "MIRROR_CREATED")
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise DeploymentError("Finishing requires the exact verified 48 GiB mirror receipt, empty RAW disk and unchanged recovery history.")
    ancestors = [{k: source[k] for k in ("operation_id", "receipt_digest", "deployment_digest")}, *source["ancestors"]]
    result = dict(operation_id=d["operation_id"], receipt_digest=digest(record), deployment_digest=digest(d),
                  pool_id=d["identities"]["pool_id"], mirror_id=d["identities"]["mirror_id"],
                  disk_id=d["identities"]["disk_id"], ancestors=ancestors)
    for key in ("attachment", "log_recovery"):
        if key in source:
            result[key] = source[key]
    return result


def resolved_finalizations(operations, log_marker=None):
    from usb_array_manager.services.storage_deployment import DeploymentReview, verify_observation
    resolved = {}
    for identifier, record in operations.items():
        if record["operation_type"] != OPERATION or record["status"] != "SUCCEEDED":
            continue
        try:
            result = record["postcondition"]
            previous = result["previous_deployment"]
            source = mirror_finalization_source(previous, operations, log_marker)
            auth = json.loads(record["authorized_identity_snapshot"]["review"]["payload_json"])
            binding = auth["finalization"]
            base = dict(auth)
            base.pop("finalization")
            valid = (
                result["operation_id"] == identifier and result["status"] == "COMPLETE"
                and result["stage"] == "FINAL_VERIFIED" and result["pending_stage"] is None
                and result["io_verified"] is True and record.get("ended_at")
                and auth == result["authorized"]
                and base == _base_plan(previous, auth["fingerprints"], auth["reviewed_at"])
                and set(binding) == set(source) | REVIEW_KEYS
                and all(binding[k] == v for k, v in source.items())
                and binding["boot_time"] == previous["authorized"]["revision"]["boot_time"]
                and result["finalized_from"] == source
                and result["member_proof"] == previous["member_proof"]
                and record["authorized_identity_snapshot"]["phrase"] == DeploymentReview(json.dumps(auth)).phrase
                and [s["command"] for s in record["steps"]] == list(REMAINING)
            )
            ids = dict(previous["identities"])
            for stage, step in zip(REMAINING, record["steps"]):
                valid = valid and step["final_identity_proof"] == dict(
                    authorized=auth, identities=ids, member_proof=result["member_proof"])
                outcome = step["result"]
                valid = valid and outcome["status"] == "VERIFIED"
                command = outcome["command_result"]
                expected_keys = {"DISK_INITIALIZED": {"disk_id"},
                                 "PARTITION_CREATED": {"partition_id", "volume_id"},
                                 "FORMAT_COMPLETED": set(), "IO_VERIFIED": {"io_verified", "io_sha256"}}[stage]
                valid = valid and set(command) == expected_keys
                if stage == "DISK_INITIALIZED":
                    valid = valid and command["disk_id"] == ids["disk_id"]
                if stage == "IO_VERIFIED":
                    valid = valid and command["io_verified"] is True and bool(command["io_sha256"])
                ids.update(command)
                verify_observation(auth, dict(identities=ids), outcome["postcondition"], stage)
            valid = valid and ids == result["identities"]
            verify_observation(auth, result, result["observed"], "FINAL_VERIFIED")
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
            valid = False
        if valid:
            entries = [source, *source["ancestors"]]
            prefix = (source.get("attachment") or {}).get("prefix")
            if prefix:
                entries.append(prefix)
            for entry in entries:
                resolved[entry["operation_id"]] = identifier
    return resolved


class MirrorFinalization:
    def __init__(self, service):
        self.service = service

    def source(self, data):
        from usb_array_manager.services.deployment_log_recovery import LogRecoveryStore
        from usb_array_manager.services.storage_deployment import DeploymentError
        s = self.service
        operations = MutationJournal(s.preparation.store.path.parent / "mutation_operations.json").load()["operations"]
        if any(r["operation_type"] == OPERATION and r["steps"] for r in operations.values()):
            raise DeploymentError("A mirror finishing command already exists; reconcile its outcome before any further writes.")
        marker = LogRecoveryStore(s.preparation.store.path.parent).load()["marker"]
        return mirror_finalization_source(data["deployment"], operations, marker)

    def _observe(self, plan, data, runner, source):
        from usb_array_manager.services.storage_deployment import DeploymentError, verify_observation
        s = self.service
        d = data["deployment"]
        boot = s._continuation_boot(runner, d)
        if boot != d["authorized"]["revision"]["boot_time"]:
            raise DeploymentError("Windows boot changed since the verified mirror command.")
        s._revalidate(plan, runner, allowed=source)
        runner.prove_images(plan["members"], d["member_proof"])
        if runner.no_storage_jobs() is not True:
            raise DeploymentError("Active or unknown storage jobs block mirror finalization.")
        observed = runner.snapshot(plan, d)
        verify_observation(plan, d, observed, "MIRROR_CREATED")
        return boot, s._pool_observation_digest(observed)

    def review(self, log):
        from usb_array_manager.services.storage_deployment import DeploymentReview
        s = self.service
        with s.preparation.store.exclusive():
            data = s.store.load()
            source = self.source(data)
            plan = _base_plan(data["deployment"], s._fingerprints(), now())
            runner = s.runner_factory()
            try:
                boot, observed = self._observe(plan, data, runner, source)
                plan["finalization"] = dict(source, boot_time=boot, observed_digest=observed,
                                            state_revision=data["_state_revision"], code_hashes=finalization_code_hashes())
                log("Exact existing 48 GiB mirror, four owned members and empty RAW disk verified. Finishing GPT/partition/NTFS requires new typed confirmation.")
                return DeploymentReview(json.dumps(plan, sort_keys=True))
            finally:
                runner.close()

    def execute(self, confirmation, log):
        from usb_array_manager.services.storage_deployment import DeploymentConfirmation, DeploymentError
        if not isinstance(confirmation, DeploymentConfirmation) or not confirmation.review.payload.get("finalization"):
            raise DeploymentError("A separate typed mirror finishing confirmation is required.")
        confirmation.check()
        plan = confirmation.review.payload
        binding = plan["finalization"]
        s = self.service
        with s.preparation.store.exclusive():
            data = s.store.load()
            source = self.source(data)
            runner = s.runner_factory()
            started = False
            try:
                reviewed = dict(plan)
                reviewed.pop("finalization")
                if (set(binding) != set(source) | REVIEW_KEYS
                        or any(binding.get(k) != v for k, v in source.items())
                        or binding["state_revision"] != data["_state_revision"]
                        or binding["code_hashes"] != finalization_code_hashes()
                        or reviewed != _base_plan(data["deployment"], s._fingerprints(), plan["reviewed_at"])):
                    raise DeploymentError("Mirror finishing source, code, plan or state revision changed after review.")
                boot, observed = self._observe(plan, data, runner, source)
                if boot != binding["boot_time"] or observed != binding["observed_digest"]:
                    raise DeploymentError("Live mirror evidence changed after confirmation.")
                previous = json.loads(json.dumps(data["deployment"]))
                d = json.loads(json.dumps(previous))
                d.update(operation_metadata(), authorized=plan, previous_deployment=previous, finalized_from=source,
                         started_at=now(), status="DEPLOYMENT INCOMPLETE", pending_stage=None,
                         exception=None, traceback=None)
                data["deployment"] = d
                s._save(data, "Typed finishing confirmation accepted for the exact existing mirror; no pool or mirror creation.", log)
                started = True
                return s._run_remaining(data, runner, plan, log, allowed=source)
            except BaseException as error:
                if started:
                    data["deployment"].update(status="RECOVERY REQUIRED", exception=str(error),
                                              traceback="".join(traceback.format_exception(error)))
                    try:
                        s._save(data, "Mirror finishing interrupted; preserve all storage for human review.", log)
                    except OSError:
                        pass
                raise
            finally:
                runner.close()
