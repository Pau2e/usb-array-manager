"""Fresh human review of one fully verified prefix from a stopped attachment."""
import json
from dataclasses import dataclass

from usb_array_manager.services.application_logging import operation_metadata
from usb_array_manager.services.deployment_attachments import (
    AttachmentRecovery, OPERATION, KIND, validate_attached_subset, validate_attachment_proof,
)
from usb_array_manager.services.host_preparation import now
from usb_array_manager.services.mutation_receipts import MutationJournal
from usb_array_manager.services.production_vhdx import ProductionError, digest

RESUME_OPERATION = "StorageDeploymentService.resume_attachments"
RESUME_KIND = "RESUME_ORIGINAL_DEPLOYMENT_ATTACHMENTS"
STOP_REASON = "Unexpected pool presence, membership or virtual disk during reattachment."


@dataclass(frozen=True)
class AttachmentResumeReview:
    payload_json: str

    @property
    def payload(self):
        return json.loads(self.payload_json)

    @property
    def phrase(self):
        return "CONTINUE OWNED ATTACHMENTS " + self.payload["backend_plan"]["deployment_id"][:8].upper()

    def describe(self):
        p = self.payload
        prefix = p["source"]["attachment_prefix"]
        lines = ["Continue ONLY the remaining original VHDX attachments.",
                 "Preserve already verified attached slots: " + ", ".join(sorted(prefix["member_proof"])),
                 "Original stopped operation: " + prefix["operation_id"],
                 "Existing pool ID: " + p["source"]["pool_id"],
                 "No detach, delete, pool/mirror creation, partitioning or formatting is authorized.",
                 "Missing-provider rows are staging observations, never live member identities.",
                 "Final success still requires the exact four real members and healthy writable pool.",
                 "Further partial failure requires human evidence review; no automatic retry."]
        for slot, member in sorted(p["backend_plan"]["members"].items()):
            action = "PRESERVE verified attachment" if slot in prefix["member_proof"] else "ATTACH after final revalidation"
            lines += [f"Slot {slot}: {action}; host serial {member['host_key']['serial']}",
                      f"Host Volume GUID: {member['host_volume']}", f"Original VHDX: {member['path']}",
                      f"VHDX ID: {member['expected_image_id']}",
                      f"Storage UniqueId: {member['virtual_identity']['physical_unique_id']}"]
        lines.append("Review the revised 48 GiB mirror plan separately after all four attachments are verified.")
        return "\n".join(lines)


@dataclass(frozen=True)
class AttachmentResumeConfirmation:
    review: AttachmentResumeReview
    phrase: str

    def check(self):
        if self.phrase != self.review.phrase:
            raise ProductionError("Exact partial-attachment continuation confirmation is required.")


def _backend(d, fingerprints, reviewed_at):
    backend = dict(d["authorized"])
    backend.pop("continuation")
    return dict(backend, fingerprints=fingerprints, reviewed_at=reviewed_at)


def partial_attachment_source(d, operations, source):
    """Accept one specific stopped operation with no ambiguous native intent."""
    records = [r for r in operations.values() if r["operation_type"] == OPERATION and r["steps"]]
    try:
        record, = records
        plan = json.loads(record["authorized_identity_snapshot"]["review"]["payload_json"])
        backend = plan["backend_plan"]
        steps = record["steps"]
        valid = (record["status"] == "NEEDS_REVIEW" and record.get("ended_at") and record["postcondition"] is None
                 and record["exception"] == STOP_REASON and plan["kind"] == KIND
                 and plan["source"] == source
                 and backend == _backend(d, backend["fingerprints"], backend["reviewed_at"])
                 and plan["environment"] == dict(subsystem_id=backend["subsystem_id"], pools=backend["other_pools"])
                 and plan["boot_time"] == d["authorized"]["continuation"]["boot_time"]
                 and record["authorized_identity_snapshot"]["phrase"] ==
                 "REATTACH OWNED MEMBERS " + backend["deployment_id"][:8].upper()
                 and 1 <= len(steps) <= 3
                 and [s["command"] for s in steps] == [f"REATTACH_SLOT_{i}" for i in range(1, len(steps) + 1)])
        prefix = {}
        for i, step in enumerate(steps, 1):
            valid = valid and (
                step["final_identity_proof"] == dict(authorized=plan, slot=str(i), prior_attached=prefix)
                and step["result"]["status"] == "VERIFIED"
                and step["result"]["command_result"] == dict(slot=str(i), attached=True))
            prefix[str(i)] = step["result"]["postcondition"]
            validate_attached_subset(d, prefix)
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError("Partial continuation requires the exact stopped attachment receipt with a fully verified prefix and no later intent.")
    return dict(operation_id=record["operation_id"], receipt_digest=digest(record),
                member_proof=prefix, boot_time=plan["boot_time"])


def validate_resume_receipt(d, operations, source, record):
    from usb_array_manager.services.storage_deployment import verify_observation
    try:
        prefix = partial_attachment_source(d, operations, source)
        expected_source = dict(source, attachment_prefix=prefix)
        result = record["postcondition"]
        plan = result["authorized"]
        proof = dict(prefix["member_proof"])
        valid = (record["status"] == "SUCCEEDED" and record["operation_type"] == RESUME_OPERATION
                 and result["kind"] == plan["kind"] == RESUME_KIND
                 and result["status"] == "ATTACHMENTS VERIFIED" and result["operation_id"] == record["operation_id"]
                 and result["source"] == plan["source"] == expected_source
                 and plan["backend_plan"] == _backend(d, plan["backend_plan"]["fingerprints"], plan["backend_plan"]["reviewed_at"])
                 and plan["environment"] == dict(subsystem_id=plan["backend_plan"]["subsystem_id"], pools=plan["backend_plan"]["other_pools"])
                 and result["boot_time"] == plan["boot_time"] == prefix["boot_time"]
                 and json.loads(record["authorized_identity_snapshot"]["review"]["payload_json"]) == plan
                 and record["authorized_identity_snapshot"]["phrase"] == AttachmentResumeReview(json.dumps(plan)).phrase
                 and [s["command"] for s in record["steps"]] == [f"REATTACH_SLOT_{i}" for i in range(len(proof) + 1, 5)])
        for i, step in enumerate(record["steps"], len(proof) + 1):
            valid = valid and (
                step["final_identity_proof"] == dict(authorized=plan, slot=str(i), prior_attached=proof)
                and step["result"]["status"] == "VERIFIED"
                and step["result"]["command_result"] == dict(slot=str(i), attached=True))
            proof[str(i)] = step["result"]["postcondition"]
        valid = valid and proof == result["member_proof"]
        validate_attachment_proof(d, proof)
        verify_observation(plan["backend_plan"], dict(d, member_proof=proof), result["observed"], "POOL_CREATED")
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError("Partial-attachment continuation receipt or original prefix is missing/untrusted.")
    return dict(operation_id=record["operation_id"], receipt_digest=digest(record),
                member_proof=proof, boot_time=result["boot_time"], prefix=prefix)


class AttachmentResume(AttachmentRecovery):
    def _source(self, data):
        s = self.service
        operations = MutationJournal(s.preparation.store.path.parent / "mutation_operations.json").load()["operations"]
        current = operation_metadata()["operation_id"]
        if any(r["operation_type"] == RESUME_OPERATION and r["steps"] and r["operation_id"] != current for r in operations.values()):
            raise ProductionError("A partial continuation command already exists; inspect its outcome before any further attachment.")
        source = s._revision_source(data)
        if source.get("attachment"):
            raise ProductionError("Attachments already have a successful terminal receipt; no replay is permitted.")
        prefix = partial_attachment_source(data["deployment"], operations, source)
        return dict(source, attachment_prefix=prefix)

    def review(self, log):
        s = self.service
        with s.preparation.store.exclusive():
            data = s.store.load()
            source = self._source(data)
            runner = s.runner_factory()
            try:
                backend = _backend(data["deployment"], s._fingerprints(), now())
                plan = dict(kind=RESUME_KIND, source=source, backend_plan=backend,
                            environment=dict(subsystem_id=backend["subsystem_id"], pools=backend["other_pools"]),
                            state_revision=data["_state_revision"], boot_time=s._continuation_boot(runner, data["deployment"]))
                self._check(plan, runner, source["attachment_prefix"]["member_proof"])
                plan["staging_digest"] = digest(self.staging_observation)
                log("Verified existing attachment prefix and remaining detached files. Continuing requires fresh typed confirmation.")
                return AttachmentResumeReview(json.dumps(plan, sort_keys=True))
            finally:
                runner.close()

    def execute(self, confirmation, log):
        if not isinstance(confirmation, AttachmentResumeConfirmation):
            raise ProductionError("A separate partial-attachment confirmation is required.")
        confirmation.check()
        plan = confirmation.review.payload
        if plan.get("kind") != RESUME_KIND:
            raise ProductionError("Unknown partial-attachment continuation plan.")
        s = self.service
        with s.preparation.store.exclusive():
            runner = s.runner_factory()
            proof = dict(plan["source"]["attachment_prefix"]["member_proof"])
            try:
                d = self._check(plan, runner, proof)
                if (plan["backend_plan"] != _backend(d, s._fingerprints(), plan["backend_plan"]["reviewed_at"])
                    or plan["environment"] != dict(subsystem_id=plan["backend_plan"]["subsystem_id"], pools=plan["backend_plan"]["other_pools"])
                    or digest(self.staging_observation) != plan["staging_digest"]):
                    raise ProductionError("Partial-attachment targets or observed pool changed after confirmation.")
                observed = self._attach_remaining(plan, runner, d, proof, log)
                return dict(operation_metadata(), kind=RESUME_KIND, status="ATTACHMENTS VERIFIED",
                            source=plan["source"], authorized=plan, boot_time=plan["boot_time"], member_proof=proof, observed=observed)
            finally:
                runner.close()
