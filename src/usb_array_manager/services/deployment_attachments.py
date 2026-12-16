"""Explicit same-boot reattachment of an already recorded, empty deployment pool."""
import json
import time
from dataclasses import dataclass

from usb_array_manager.services.application_logging import operation_metadata
from usb_array_manager.services.host_preparation import now
from usb_array_manager.services.mutation_receipts import MutationJournal, mutation_step, mutation_result
from usb_array_manager.services.production_vhdx import ProductionError, digest, token

OPERATION = "StorageDeploymentService.reattach_members"
KIND = "REATTACH_ORIGINAL_DEPLOYMENT_MEMBERS"
TRANSIENT_PROOF_FIELDS = {"physical_object_id", "physical_device_id", "disk_number", "device_path", "can_pool"}


@dataclass(frozen=True)
class AttachmentReview:
    payload_json: str

    @property
    def payload(self):
        return json.loads(self.payload_json)

    @property
    def phrase(self):
        return "REATTACH OWNED MEMBERS " + self.payload["backend_plan"]["deployment_id"][:8].upper()

    def describe(self):
        p = self.payload
        lines = ["Reattach ONLY the four original owned production VHDXs.",
                 "Expected existing pool ID: " + p["source"]["pool_id"],
                 "This does not authorize pool/mirror creation, partitioning, formatting or deletion.",
                 "Persistent attachments are retained after application exit. Partial results require human review.",
                 "All four files are currently proven detached. No startup attachment or automatic healing is enabled."]
        for slot, m in sorted(p["backend_plan"]["members"].items()):
            lines += [f"Slot {slot}: host serial {m['host_key']['serial']}",
                      f"Host Volume GUID: {m['host_volume']}", f"VHDX: {m['path']}",
                      f"VHDX ID: {m['expected_image_id']}",
                      f"Storage UniqueId: {m['virtual_identity']['physical_unique_id']}"]
        lines.append("After all four attachments, the same pool and exact membership must be verified. Review the 48 GiB plan separately afterward.")
        return "\n".join(lines)


@dataclass(frozen=True)
class AttachmentConfirmation:
    review: AttachmentReview
    phrase: str

    def check(self):
        if self.phrase != self.review.phrase:
            raise ProductionError("Exact reattachment confirmation is required.")


def validate_attachment_proof(d, proof):
    if set(proof) != {"1", "2", "3", "4"}:
        raise ProductionError("Four unique reattached members are required.")
    validate_attached_subset(d, proof)


def validate_attached_subset(d, proof):
    if not proof or not set(proof) <= {"1", "2", "3", "4"}:
        raise ProductionError("An exact nonempty attached-member subset is required.")
    for slot, current in proof.items():
        old = d["member_proof"][slot]
        if ({k: v for k, v in current.items() if k not in TRANSIENT_PROOF_FIELDS}
                != {k: v for k, v in old.items() if k not in TRANSIENT_PROOF_FIELDS}):
            raise ProductionError("Persistent member identity changed during attachment recovery.")
    for field in ("physical_unique_id", "physical_object_id", "physical_device_id", "device_path"):
        if len({token(p.get(field)) for p in proof.values()}) != len(proof) or not all(p.get(field) for p in proof.values()):
            raise ProductionError("Attachment addresses or identities are duplicate or unproven.")


def validate_attachment_receipt(d, operations, source):
    """Return a binding only for a fully verified, unchanged recovery receipt."""
    from usb_array_manager.services.storage_deployment import verify_observation
    from usb_array_manager.services.deployment_attachment_resume import RESUME_OPERATION, validate_resume_receipt
    candidates = [r for r in operations.values() if r["operation_type"] in {OPERATION, RESUME_OPERATION} and r["status"] == "SUCCEEDED"]
    if not candidates:
        return None
    if len(candidates) != 1:
        raise ProductionError("Ambiguous attachment recovery history.")
    record = candidates[0]
    if record["operation_type"] == RESUME_OPERATION:
        return validate_resume_receipt(d, operations, source, record)
    try:
        result = record["postcondition"]
        plan = result["authorized"]
        proof = result["member_proof"]
        valid = (
            result["kind"] == KIND and result["operation_id"] == record["operation_id"]
            and result["source"] == source and plan["source"] == source
            and plan["kind"] == KIND and result["boot_time"] == plan["boot_time"]
            and json.loads(record["authorized_identity_snapshot"]["review"]["payload_json"]) == plan
            and record["authorized_identity_snapshot"]["phrase"] == AttachmentReview(json.dumps(plan)).phrase
            and plan["backend_plan"]["members"] == d["authorized"]["members"]
            and set(proof) == {"1", "2", "3", "4"}
            and [s["command"] for s in record["steps"]] == [f"REATTACH_SLOT_{i}" for i in range(1, 5)]
            and all(s["final_identity_proof"]["authorized"] == plan
                    and s["result"]["status"] == "VERIFIED"
                    and s["result"]["postcondition"] == proof[str(i)]
                    for i, s in enumerate(record["steps"], 1))
        )
        validate_attachment_proof(d, proof)
        verify_observation(plan["backend_plan"], dict(d, member_proof=proof), result["observed"], "POOL_CREATED")
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError("Attachment recovery receipt is missing or untrusted; history requires review.")
    return dict(operation_id=record["operation_id"], receipt_digest=digest(record),
                member_proof=proof, boot_time=result["boot_time"])


class AttachmentRecovery:
    def __init__(self, deployment):
        self.service = deployment

    def _source(self, data):
        operations = MutationJournal(self.service.preparation.store.path.parent / "mutation_operations.json").load()["operations"]
        current = operation_metadata()["operation_id"]
        if any(r["operation_type"] == OPERATION and r["steps"] and r["operation_id"] != current for r in operations.values()):
            raise ProductionError("An attachment recovery command already exists; inspect its evidence before another attempt.")
        return self.service._revision_source(data)

    def _check(self, plan, runner, proof):
        s = self.service
        data = s.store.load()
        if self._source(data) != plan["source"] or data["_state_revision"] != plan["state_revision"]:
            raise ProductionError("Deployment evidence changed after attachment review.")
        if s._continuation_boot(runner, data["deployment"]) != plan["boot_time"]:
            raise ProductionError("Windows boot changed after attachment review.")
        s._revalidate(plan["backend_plan"], runner, allowed=plan["source"])
        if runner.no_storage_jobs() is not True:
            raise ProductionError("Active or unknown storage jobs block reattachment.")
        members = plan["backend_plan"]["members"]
        for slot, member in members.items():
            attached = runner.is_attached(member["path"])
            if attached is not (slot in proof):
                raise ProductionError(f"Slot {slot}: attachment state changed (attached={attached}); no adoption of an unowned attachment.")
            if slot not in proof and plan["source"].get("log_recovery"):
                runner.verify_recovered(member, plan["source"]["log_recovery"]["members"][slot])
        if proof:
            runner.prove_images({slot: members[slot] for slot in proof}, proof)
        environment = runner.environment()
        self.staging_observation = None
        others = []
        for pool in environment["pools"]:
            if token(pool["id"]) == token(plan["source"]["pool_id"]):
                if not proof or pool["virtual_ids"]:
                    raise ProductionError("Unexpected pool presence, membership or virtual disk during reattachment.")
                from usb_array_manager.services.deployment_attachment_staging import verify_staging_pool
                observed = runner.staging_pool(plan["source"]["pool_id"])
                verify_staging_pool(plan, data["deployment"], proof, observed)
                if sorted(map(token, pool["member_ids"])) != sorted(token(row["id"]) for row in observed["members"]):
                    raise ProductionError("Staging pool observations changed during read-only revalidation.")
                self.staging_observation = observed
                self._known_pool_seen = True
            else:
                others.append(pool)
        if self.staging_observation is None and getattr(self, "_known_pool_seen", False):
            raise ProductionError("The known pool disappeared during attachment; preserve the partial outcome for review.")
        if dict(subsystem_id=environment["subsystem_id"], pools=others) != plan["environment"]:
            raise ProductionError("Storage topology changed after attachment confirmation.")
        s._check_environment(dict(subsystem_id=environment["subsystem_id"], pools=others), members)
        return data["deployment"]

    def review(self, log):
        s = self.service
        with s.preparation.store.exclusive():
            data = s.store.load()
            source = self._source(data)
            runner = s.runner_factory()
            try:
                backend = dict(data["deployment"]["authorized"])
                backend.pop("continuation")
                backend.update(fingerprints=s._fingerprints(), reviewed_at=now())
                environment = runner.environment()
                if environment != dict(subsystem_id=backend["subsystem_id"], pools=backend["other_pools"]):
                    raise ProductionError("Reattachment requires the recorded pool to be absent and unrelated topology unchanged.")
                plan = dict(kind=KIND, source=source, backend_plan=backend, environment=environment,
                            state_revision=data["_state_revision"], boot_time=s._continuation_boot(runner, data["deployment"]))
                log("Reading current host, file ownership and detached-state proof for all four original members…")
                self._check(plan, runner, {})
                log("Four original files proven owned and detached. Reattachment only requires fresh typed confirmation.")
                return AttachmentReview(json.dumps(plan, sort_keys=True))
            finally:
                runner.close()

    def execute(self, confirmation, log):
        if not isinstance(confirmation, AttachmentConfirmation):
            raise ProductionError("A typed attachment-only confirmation is required.")
        confirmation.check()
        plan = confirmation.review.payload
        if plan.get("kind") != KIND:
            raise ProductionError("Unknown attachment plan.")
        s = self.service
        with s.preparation.store.exclusive():
            runner = s.runner_factory()
            proof = {}
            try:
                log("Revalidating the approved attachment-only plan before dispatch…")
                d = self._check(plan, runner, proof)
                expected = dict(d["authorized"])
                expected.pop("continuation")
                expected.update(fingerprints=s._fingerprints(), reviewed_at=plan["backend_plan"]["reviewed_at"])
                if plan["backend_plan"] != expected or plan["environment"] != dict(subsystem_id=expected["subsystem_id"], pools=expected["other_pools"]):
                    raise ProductionError("Attachment targets/configuration changed after review.")
                observed = self._attach_remaining(plan, runner, d, proof, log)
                return dict(operation_metadata(), kind=KIND, source=plan["source"], authorized=plan,
                            boot_time=plan["boot_time"], member_proof=proof, observed=observed,
                            status="ATTACHMENTS VERIFIED")
            finally:
                runner.close()

    def _attach_remaining(self, plan, runner, d, proof, log):
        for slot, member in sorted(plan["backend_plan"]["members"].items()):
            if slot in proof:
                continue
            log(f"Slot {slot}/4: revalidating identity, cleanup, state and attachment ownership…")
            self._check(plan, runner, proof)
            mutation_step("REATTACH_SLOT_" + slot, dict(authorized=plan, slot=slot, prior_attached=proof))
            self._check(plan, runner, proof)
            log(f"Slot {slot}/4: attaching the exact original VHDX; no format or pool creation.")
            runner.attach(member, permanent=True)
            proof[slot] = runner.capture_attachment(member, d["member_proof"][slot])
            mutation_result(dict(slot=slot, attached=True), proof[slot])
        d = self._check(plan, runner, proof)
        validate_attachment_proof(d, proof)
        from usb_array_manager.services.storage_deployment import verify_observation
        deadline = time.monotonic() + 10
        while True:
            try:
                observed = runner.snapshot(plan["backend_plan"], dict(d, member_proof=proof))
                verify_observation(plan["backend_plan"], d, observed, "POOL_CREATED")
                break
            except ProductionError:
                if time.monotonic() >= deadline:
                    raise
                log("Waiting for read-only rediscovery of the original pool…")
                time.sleep(0.5)
        self._check(plan, runner, proof)
        return observed
