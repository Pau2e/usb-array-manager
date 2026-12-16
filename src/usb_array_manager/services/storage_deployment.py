"""Human-authorized first deployment, with durable intent before every write."""

from dataclasses import asdict, dataclass
from datetime import datetime
import json
import re
import traceback
import uuid

from usb_array_manager.services.application_logging import (
    logged_operation, logged_callback, operation_metadata, safety_event,
)
from usb_array_manager.services.host_preparation import now
from usb_array_manager.services.mutation_receipts import (
    MutationJournal, controlled_mutation, mutation_step, mutation_result,
)
from usb_array_manager.services.production_planning import ALIGNMENT, GIB, VOLUME_GUID, gib
from usb_array_manager.services.production_vhdx import (
    ProductionError, digest, token, verify_collection,
)
from usb_array_manager.services.state_file import StateError, StateFile
from usb_array_manager.services.raid10_plan_store import Raid10PlanStore
from usb_array_manager.services.vhdx_write_target import VHDX_IMAGE_ID_KIND
from usb_array_manager.services.storage_layout import MIRROR, layout_for_mode, layout_for_plan

STAGES = (
    "PRECHECK", "ATTACHED", "POOL_CREATED", "MIRROR_CREATED", "DISK_INITIALIZED",
    "PARTITION_CREATED", "FORMAT_COMPLETED", "IO_VERIFIED", "FINAL_VERIFIED",
)


class DeploymentError(ProductionError):
    pass


def _layout(plan):
    try:
        return layout_for_plan(plan)
    except ValueError as error:
        raise DeploymentError('Authorized deployment geometry is untrusted: ' + str(error)) from error


@dataclass(frozen=True)
class DeploymentReview:
    payload_json: str

    @property
    def payload(self):
        return json.loads(self.payload_json)

    @property
    def phrase(self):
        layout = _layout(self.payload)
        if self.payload.get("finalization"):
            if layout != MIRROR:
                raise DeploymentError('Legacy mirror finalization cannot authorize a different layout.')
            return "FINISH STORAGE MIRROR " + self.payload["deployment_id"][:8].upper()
        if self.payload.get("revision"):
            if layout != MIRROR:
                raise DeploymentError('Legacy mirror revision cannot authorize a different layout.')
            return "REVISE STORAGE MIRROR " + self.payload["deployment_id"][:8].upper() + " TO 48 GIB"
        action = "CONTINUE" if self.payload.get("continuation") else "DEPLOY"
        name = 'MIRROR' if layout == MIRROR else 'STRIPE'
        return action + " STORAGE " + name + " " + self.payload["deployment_id"][:8].upper()

    def describe(self):
        p = self.payload
        layout = _layout(p)
        noun = 'mirror' if layout == MIRROR else 'striped virtual disk'
        finalization = p.get("finalization")
        continuation = finalization or p.get("continuation") or p.get("revision")
        lines = [
            ("Finish the verified existing mirror " + finalization["mirror_id"]
             if finalization else "Continue from the verified existing pool " + continuation["pool_id"]
             if continuation else "Create a NEW Storage Spaces " + ('two-way mirror' if layout == MIRROR else 'RAID0 / Simple stripe') + " and format its new volume NTFS."),
            f"Requested geometry: {layout.resiliency}, {layout.copies} data copies, {layout.columns} columns, Fixed provisioning.",
            ("RAID10-like layout. Windows controls allocation across the four members." if layout == MIRROR else
             "RAID0: NO REDUNDANCY. Losing one member can make the entire array unavailable."),
            f"Planned {noun} size: {gib(p['size'])}. NTFS usable space will be smaller.",
            "All four production images will remain attached after application exit.",
            "Reboot/reconnect recovery requires later human review.",
            "A new disposable 64 KiB file will verify NTFS read/write and be deleted on close.",
            "Partial results and persistent attachments are retained for recovery review.",
        ]
        if p.get("revision"):
            lines.insert(1, "REVISED SIZE: " + gib(p["revision"]["previous_size"]) + " → " + gib(p["size"]))
        for slot, m in sorted(p["members"].items()):
            lines += [
                f"Slot {slot}: host serial {m['host_key']['serial']}",
                f"Host identity: {m['host_key']['physical']}",
                f"Host Volume GUID: {m['host_volume']}",
                f"VHDX: {m['path']}",
                f"Image ID: {m['expected_image_id']}",
                f"Storage UniqueId: {m['virtual_identity']['physical_unique_id']}",
                ("Current membership in the exact owned pool is revalidated."
                 if continuation else "CanPool: last production verification True; checked live again before pool creation."),
            ]
        lines += [
            ("Existing verified pool: " if continuation else "New pool: ") + p["pool_name"],
            ("Existing verified mirror: " if finalization else "New " + noun + ": ") + p["mirror_name"],
        ]
        if continuation:
            lines += [
                ("Remaining stages: GPT initialization, new partition, NTFS format and read/write verification."
                 if finalization else "Remaining stages: " + noun + ", GPT initialization, new partition, NTFS format and read/write verification."),
                "Historical operation: " + continuation["operation_id"],
            ]
        if p.get("revision"):
            lines += ["The previous mirror command failed. This review proves no mirror and no active storage jobs; history is retained.",
                      "This is a new authorization; prior confirmation does not authorize the revised size."]
        if finalization:
            lines += ["The exact 48 GiB Mirror / 2 copies / 2 columns / Fixed geometry and empty RAW disk are verified again before writing.",
                      "This authorization finishes only this existing mirror; pool and mirror creation are excluded."]
        return "\n".join(lines)


@dataclass(frozen=True)
class DeploymentConfirmation:
    review: DeploymentReview
    phrase: str

    def check(self):
        if self.phrase != self.review.phrase:
            raise DeploymentError("Exact deployment-plan typed confirmation is required.")


class DeploymentStore:
    def __init__(self, path):
        self.path = path

    def load(self):
        data = StateFile(self.path).read({"schema_version": 1, "deployment": None})
        if (type(data.get("schema_version")) is not int or data["schema_version"] != 1
                or "deployment" not in data):
            raise StateError("Untrusted deployment schema.")
        d = data.get("deployment")
        if d is not None:
            if (
                not isinstance(d, dict)
                or not {
                    "operation_id", "session_id", "app_version", "git_revision",
                    "authorized", "stage", "status", "pending_stage", "events",
                    "identities", "observed", "started_at", "updated_at",
                } <= d.keys()
                or d["status"] not in {"DEPLOYMENT INCOMPLETE", "RECOVERY REQUIRED", "COMPLETE"}
                or d["stage"] not in STAGES
                or not isinstance(d["authorized"], dict)
                or not isinstance(d["events"], list)
                or not isinstance(d["identities"], dict)
                or (
                    d["status"] == "COMPLETE"
                    and (d["stage"] != "FINAL_VERIFIED" or d["pending_stage"]
                         or d.get("io_verified") is not True)
                )
            ):
                raise StateError("Untrusted deployment state.")
        return data

    def save(self, data):
        StateFile(self.path).commit(data)


def _identifier(value):
    return isinstance(value, str) and bool(value.strip()) and token(value) not in {
        "NONE", "UNKNOWN", "NULL", "00000000-0000-0000-0000-000000000000",
    }


def verify_observation(plan, state, observed, stage, *, require_drive_letter=True):
    """Check live associations and actual geometry at every stage boundary."""
    layout = _layout(plan)
    ids = state["identities"]
    expected = {token(m["virtual_identity"]["physical_unique_id"]) for m in plan["members"].values()}
    pool = observed.get("pool")
    if not pool or (
        not _identifier(ids.get("pool_id"))
        or token(pool.get("id")) != token(ids["pool_id"])
        or pool.get("health") != "Healthy"
        or pool.get("operational") != ["OK"]
        or pool.get("read_only") is not False
        or pool.get("primordial") is not False
        or token(pool.get("subsystem_id")) != token(plan["subsystem_id"])
        or len(pool.get("member_ids", [])) != 4
        or set(map(token, pool["member_ids"])) != expected
    ):
        raise DeploymentError("Exact new pool identity/membership/health is unproven.")
    others = observed.get("other_pools")
    if others != plan["other_pools"]:
        raise DeploymentError("Existing pool topology changed; review required.")
    index = STAGES.index(stage)
    if index < STAGES.index("MIRROR_CREATED"):
        if pool.get("virtual_ids") != []:
            raise DeploymentError("Unexpected virtual disk in the new pool.")
        return
    mirror = observed.get("mirror") or {}
    disk = observed.get("disk") or {}
    if (
        not _identifier(ids.get("mirror_id"))
        or token(mirror.get("id")) != token(ids["mirror_id"])
        or list(map(token, pool.get("virtual_ids", []))) != [token(ids["mirror_id"])]
        or mirror.get("resiliency") != layout.resiliency
        or type(mirror.get("copies")) is not int or mirror["copies"] != layout.copies
        or type(mirror.get("columns")) is not int or mirror["columns"] != layout.columns
        or mirror.get("provisioning") != layout.geometry['provisioning']
        or mirror.get("size") != plan["size"]
        or not isinstance(mirror.get("footprint"), int)
        or not layout.copies * plan["size"] <= mirror["footprint"] <= sum(m["logical_bytes"] for m in plan["members"].values())
        or mirror.get("health") != "Healthy"
        or mirror.get("operational") != ["OK"]
        or len(mirror.get("member_ids", [])) != 4
        or set(map(token, mirror["member_ids"])) != expected
        or not _identifier(disk.get("id"))
        or (ids.get("disk_id") and token(disk["id"]) != token(ids["disk_id"]))
        or disk.get("size") != plan["size"]
        or disk.get("bus") != "Spaces"
        or disk.get("system") is not False or disk.get("boot") is not False
        or disk.get("offline") is not False or disk.get("read_only") is not False
        or disk.get("health") != "Healthy"
    ):
        raise DeploymentError("Actual mirror geometry or virtual-disk association is unproven. Formatting forbidden.")
    if index < STAGES.index("DISK_INITIALIZED"):
        if disk.get("style") != "RAW" or observed.get("partitions") != []:
            raise DeploymentError("New mirror disk is not empty RAW storage.")
        return
    if disk.get("style") != "GPT":
        raise DeploymentError("New mirror GPT initialization is unproven.")
    partitions = observed.get("partitions")
    if index < STAGES.index("PARTITION_CREATED"):
        if partitions != []:
            raise DeploymentError("Unexpected data partition before partition creation.")
        return
    if not isinstance(partitions, list) or len(partitions) != 1:
        raise DeploymentError("Exactly one new data partition is required.")
    part = partitions[0]
    if (
        not _identifier(ids.get("partition_id"))
        or token(part.get("id")) != token(ids["partition_id"])
        or part.get("type") != "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
        or part.get("system") is not False or part.get("boot") is not False
        or not isinstance(part.get("size"), int)
        or not plan["size"] - ALIGNMENT <= part["size"] < plan["size"]
    ):
        raise DeploymentError("Exact new partition identity/association is unproven.")
    volume = observed.get("volume") or {}
    if (
        not VOLUME_GUID.fullmatch(volume.get("id", ""))
        or token(volume.get("id")) != token(ids.get("volume_id"))
        or token(volume.get("partition_id")) != token(part["id"])
    ):
        raise DeploymentError("Partition-to-Volume GUID relationship is unproven.")
    if index >= STAGES.index("FORMAT_COMPLETED") and (
        volume.get("filesystem") != "NTFS" or volume.get("health") != "Healthy"
        or volume.get("operational") != ["OK"]
        or volume.get("label") != plan["label"]
        or not isinstance(volume.get("size"), int)
        or not part["size"] - ALIGNMENT <= volume["size"] <= part["size"]
        or not isinstance(volume.get("free"), int) or not 0 <= volume["free"] <= volume["size"]
        or not isinstance(volume.get("letter"), str)
        or (re.fullmatch("[A-Za-z]", volume["letter"]) is None
            and (require_drive_letter or volume["letter"] != ""))
    ):
        raise DeploymentError("The final healthy mounted NTFS volume is unproven.")


def verify_mirror_capacity(plan, observed):
    _layout(plan)
    capacity = observed.get("mirror_capacity")
    if capacity is not None and (
        not isinstance(capacity, dict) or capacity.get("supported") is not True
        or capacity.get("requested") != plan["size"]
    ):
        raise DeploymentError("Requested mirror size is outside the provider's supported size bounds. A revised size requires a new human-authorized plan.")


class StorageDeploymentService:
    def __init__(self, production, store=None, *, runner_factory=None, plan_store=None):
        from usb_array_manager.services.storage_deployment_windows import WindowsDeploymentRunner

        self.production = production
        self.preparation = production.preparation
        self.store = store or DeploymentStore(self.preparation.store.path.parent / "storage_deployment.json")
        self.manifest = self.store  # Existing receipt infrastructure captures deployment recovery evidence.
        self.plan_store = plan_store or Raid10PlanStore(self.preparation.store.path.parent / "raid10_plan.json")
        self.runner_factory = runner_factory or WindowsDeploymentRunner

    def _pending(self, allowed=None):
        journal = MutationJournal(self.preparation.store.path.parent / "mutation_operations.json").summary()
        pending = journal["pending"]
        current = operation_metadata()["operation_id"]
        sources = ([allowed] + allowed.get("ancestors", [])) if allowed else []
        if allowed and allowed.get("attachment"):
            sources = sources + [allowed["attachment"]]
            if allowed["attachment"].get("prefix"):
                sources = sources + [allowed["attachment"]["prefix"]]
        if allowed and allowed.get("attachment_prefix"):
            sources = sources + [allowed["attachment_prefix"]]
        if allowed and allowed.get("log_recovery"):
            sources = sources + [allowed["log_recovery"]]
            from usb_array_manager.services.deployment_log_recovery import LogRecoveryStore
            marker = LogRecoveryStore(self.preparation.store.path.parent).load()["marker"]
            if digest(marker) != allowed["log_recovery"]["marker_digest"]:
                raise DeploymentError("Authorized source log recovery marker changed after review.")
        if any(not journal["operations"].get(source["operation_id"])
               or digest(journal["operations"][source["operation_id"]]) != source["receipt_digest"] for source in sources):
            raise DeploymentError("Authorized operation history changed after review.")
        if any(
            p["operation_id"] != current and not (
                any(p["operation_id"] == source["operation_id"] and digest(p) == source["receipt_digest"] for source in sources)
            )
            for p in pending
        ):
            raise DeploymentError("An incomplete mutation receipt requires review before deployment.")

    def _fingerprints(self):
        persisted = self.plan_store.load()
        if persisted is None or persisted != self.production.plan_provider():
            raise DeploymentError("Persisted RAID plan is missing or differs from the GUI plan.")
        result = {
            name: digest(json.loads(path.read_bytes()))
            for name, path in (
                ("slots", self.preparation.slots.path),
                ("hosts", self.preparation.store.path),
                ("production", self.production.manifest.path),
                ("persisted_plan", self.plan_store.path),
            )
        }
        result["plan"] = digest(asdict(self.production.plan_provider()))
        return result

    def _hosts(self, runner, *, creating):
        if self.preparation.elevated() is not True:
            raise DeploymentError("Administrator rights are required.")
        review, hosts = self.production.prerequisites(
            self.production.detector(), require_temporary=False,
            require_creation_space=creating,
        )
        runner.validate_hosts(hosts, self.preparation.protected)
        if any(h.host_volumes[0].free_bytes < review.reserve_bytes for h in hosts):
            raise DeploymentError("Current host free-space reserve is insufficient.")
        return review

    @logged_operation
    def review(self, log=lambda _: None, *, mode='Mirror'):
        log = logged_callback("Storage deployment review", log)
        try:
            layout = layout_for_mode(mode)
        except ValueError as error:
            raise DeploymentError(str(error)) from error
        with self.preparation.store.exclusive():
            if self.store.load()["deployment"] is not None:
                raise DeploymentError("Deployment evidence already exists. Read-only reconciliation and human review required.")
            self._pending()
            runner = self.runner_factory()
            try:
                review = self._hosts(runner, creating=True)
                data = self.production.manifest.load()
                if not data or data["state"] != "READY" or not (
                    self.production.verified_generation
                    and data.get("verification_generation") == self.production.verified_generation
                    and data.get("session") == self.production.session_generation
                ):
                    raise DeploymentError("Verify all four production VHDXs in this GUI session before deployment review.")
                self.production._validate_members(data, review)
                existing, missing = self.production._require_owned_set(data, review, runner)
                if len(existing) != 4 or missing:
                    raise DeploymentError("Four owned detached production members are required.")
                previous = {s: m.get("virtual_identity") for s, m in data["members"].items()}
                verify_collection(list(previous.values()), data["members"])
                environment = runner.environment()
                self._check_environment(environment, data["members"])
                identifier = uuid.uuid4().hex
                size = layout.conservative_size(data['members'])
                if size < GIB:
                    raise DeploymentError("Insufficient conservative mirror capacity.")
                payload = dict(
                    deployment_id=identifier, pool_name="USBArray-" + identifier,
                    image_identity_kind=VHDX_IMAGE_ID_KIND,
                    mirror_name=layout.name_prefix + identifier, label="USBArray",
                    size=size, geometry=layout.geometry,
                    manifest_digest=digest(data), fingerprints=self._fingerprints(),
                    members=data["members"], subsystem_id=environment["subsystem_id"],
                    other_pools=environment["pools"], reviewed_at=now(),
                )
                log("Four detached owned members reviewed; live CanPool will be revalidated after confirmed attachment.")
                return DeploymentReview(json.dumps(payload, sort_keys=True))
            finally:
                runner.close()

    @staticmethod
    def _check_environment(environment, members):
        if not _identifier(environment.get("subsystem_id")):
            raise DeploymentError("A unique healthy local Windows Storage subsystem is required.")
        expected = {token(m["virtual_identity"]["physical_unique_id"]) for m in members.values()}
        if any(expected & set(map(token, p["member_ids"])) for p in environment["pools"]):
            raise DeploymentError("A selected member already belongs to a pool.")

    @staticmethod
    def _validate_plan(plan, *, allow_legacy_size=False):
        layout = _layout(plan)
        sizes = {layout.conservative_size(plan['members'])}
        if allow_legacy_size and layout == MIRROR:
            # Only receipt-backed historical paths accept the old estimate.
            sizes.add(((min(m['logical_bytes'] for m in plan['members'].values()) - GIB) * 2) // ALIGNMENT * ALIGNMENT)
        identifier = plan["deployment_id"]
        if (
            uuid.UUID(identifier).hex != identifier
            or plan["pool_name"] != "USBArray-" + identifier
            or plan["mirror_name"] != layout.name_prefix + identifier
            or plan["label"] != "USBArray"
            or set(plan["members"]) != {"1", "2", "3", "4"}
            or type(plan["size"]) is not int
            or plan["size"] not in sizes
        ):
            raise DeploymentError("Deployment plan configuration is untrusted.")

    def _continuation_source(self, data):
        d = data["deployment"]
        journal = MutationJournal(self.preparation.store.path.parent / "mutation_operations.json").load()
        return self._pool_source(d, journal["operations"])

    @staticmethod
    def _pool_source(d, operations, *, failed_continuation=None):
        if not d or (
            d["status"] != "RECOVERY REQUIRED" or d["stage"] != "POOL_CREATED"
            or d["pending_stage"] is not None
            or set(d["identities"]) != {"pool_id"}
        ):
            raise DeploymentError("Continuation requires a verified pool with no later pending command.")
        StorageDeploymentService._validate_plan(d["authorized"], allow_legacy_size=True)
        if any(
            r.get("operation_type") == "StorageDeploymentService.continue_deployment" and r["steps"]
            and r["operation_id"] != failed_continuation for r in operations.values()
        ):
            raise DeploymentError("A continuation command already exists. Review the latest deployment evidence.")
        receipt = operations.get(d["operation_id"])
        try:
            expected = ["ATTACH_SLOT_1", "ATTACH_SLOT_2", "ATTACH_SLOT_3", "ATTACH_SLOT_4", "POOL_CREATED"]
            valid = (
                receipt["operation_type"] == "StorageDeploymentService.deploy"
                and receipt["status"] == "NEEDS_REVIEW"
                and receipt["session_id"] == d["session_id"]
                and json.loads(receipt["authorized_identity_snapshot"]["review"]["payload_json"]) == d["authorized"]
                and [s["command"] for s in receipt["steps"]] == expected
                and all(s["result"]["status"] == "VERIFIED" for s in receipt["steps"])
                and all(s["final_identity_proof"]["authorized"] == d["authorized"] for s in receipt["steps"])
                and receipt["steps"][-1]["final_identity_proof"]["member_proof"] == d["member_proof"]
                and receipt["steps"][-1]["result"]["postcondition"] == d["observed"]
                and receipt["steps"][-1]["result"]["command_result"]["pool_id"] == d["identities"]["pool_id"]
                and digest(receipt["recovery_evidence"]["deployment"]) == digest(d)
            )
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise DeploymentError("Original verified pool receipt and deployment evidence do not agree.")
        verify_collection(list(d["member_proof"].values()), d["authorized"]["members"])
        return dict(operation_id=d["operation_id"], receipt_digest=digest(receipt),
                    deployment_digest=digest(d), pool_id=d["identities"]["pool_id"])

    @staticmethod
    def revision_source(d, operations):
        """Prove the exact failed synchronous mirror request and its pool ancestry."""
        try:
            receipt = operations[d["operation_id"]]
            previous = d["previous_deployment"]
            root = StorageDeploymentService._pool_source(previous, operations, failed_continuation=d["operation_id"])
            auth = d["authorized"]
            if _layout(auth) != MIRROR or _layout(previous['authorized']) != MIRROR:
                raise DeploymentError('The historical 48 GiB revision is limited to Mirror deployments.')
            binding = auth["continuation"]
            base = dict(auth)
            base.pop("continuation")
            expected = dict(previous["authorized"], fingerprints=auth["fingerprints"],
                            reviewed_at=auth["reviewed_at"], image_identity_kind=VHDX_IMAGE_ID_KIND)
            valid = (
                d["status"] == "RECOVERY REQUIRED" and d["stage"] == "POOL_CREATED"
                and d["pending_stage"] == "MIRROR_CREATED" and not d.get("revised_from")
                and d["identities"] == previous["identities"]
                and d["member_proof"] == previous["member_proof"] and base == expected
                and set(binding) == set(root) | {"boot_time", "state_revision", "observed_digest"}
                and receipt["status"] == "NEEDS_REVIEW"
                and receipt["operation_type"] == "StorageDeploymentService.continue_deployment"
                and receipt["session_id"] == d["session_id"] and receipt.get("ended_at")
                and receipt["exception"] == d["exception"]
                and d["exception"].startswith("Windows storage mutation failed: New-VirtualDisk : Not Supported")
                and json.loads(receipt["authorized_identity_snapshot"]["review"]["payload_json"]) == auth
                and receipt["authorized_identity_snapshot"]["phrase"] == DeploymentReview(json.dumps(auth)).phrase
                and [s["command"] for s in receipt["steps"]] == ["MIRROR_CREATED"]
                and receipt["steps"][0]["result"] is None
                and receipt["steps"][0]["final_identity_proof"] == dict(
                    authorized=auth, identities=d["identities"], member_proof=d["member_proof"])
                and digest(receipt["recovery_evidence"]["deployment"]) == digest(d)
                and all(binding[k] == v and d["continued_from"].get(k) == v for k, v in root.items()
                        if k in {"operation_id", "receipt_digest", "deployment_digest"})
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            valid = False
        if not valid:
            raise DeploymentError("Revised-size review requires the exact recorded failed mirror command and unchanged pool history.")
        return dict(operation_id=d["operation_id"], receipt_digest=digest(receipt), deployment_digest=digest(d),
                    pool_id=d["identities"]["pool_id"], ancestors=[root], previous_size=auth["size"])

    def _revision_source(self, data):
        operations = MutationJournal(self.preparation.store.path.parent / "mutation_operations.json").load()["operations"]
        if any(r["operation_type"] == "StorageDeploymentService.revise_deployment" and r["steps"] for r in operations.values()):
            raise DeploymentError("A revised deployment command already exists; reconcile its latest evidence first.")
        from usb_array_manager.services.deployment_log_recovery import LogRecoveryStore
        marker = LogRecoveryStore(self.preparation.store.path.parent).load()["marker"]
        return self.revision_with_attachments(data["deployment"], operations, log_marker=marker)

    @staticmethod
    def revision_with_attachments(d, operations, *, log_marker=None):
        from usb_array_manager.services.deployment_attachments import validate_attachment_receipt
        from usb_array_manager.services.deployment_log_recovery import validate_log_recovery_receipt
        source = StorageDeploymentService.revision_source(d, operations)
        recovery = validate_log_recovery_receipt(d, operations, source, log_marker)
        if recovery is not None:
            source["log_recovery"] = recovery
        attachment = validate_attachment_receipt(d, operations, source)
        if attachment is not None:
            source["attachment"] = attachment
        return source

    @logged_operation
    def review_log_recovery(self, log=lambda _: None):
        from usb_array_manager.services.deployment_log_recovery import LogRecovery
        return LogRecovery(self).review(logged_callback("VHDX log recovery review", log))

    @logged_operation
    @controlled_mutation
    def recover_logs(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.deployment_log_recovery import LogRecovery
        return LogRecovery(self).execute(confirmation, logged_callback("VHDX source log recovery", log))

    @logged_operation
    def review_reattachment(self, log=lambda _: None):
        from usb_array_manager.services.deployment_attachments import AttachmentRecovery
        return AttachmentRecovery(self).review(logged_callback("Deployment attachment review", log))

    @logged_operation
    @controlled_mutation
    def reattach_members(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.deployment_attachments import AttachmentRecovery
        return AttachmentRecovery(self).execute(confirmation, logged_callback("Deployment attachment recovery", log))

    @logged_operation
    def review_attachment_resume(self, log=lambda _: None):
        from usb_array_manager.services.deployment_attachment_resume import AttachmentResume
        return AttachmentResume(self).review(logged_callback("Partial attachment review", log))

    @logged_operation
    @controlled_mutation
    def resume_attachments(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.deployment_attachment_resume import AttachmentResume
        return AttachmentResume(self).execute(confirmation, logged_callback("Partial attachment continuation", log))

    def _finalization_source(self, data):
        from usb_array_manager.services.deployment_finalization import MirrorFinalization
        return MirrorFinalization(self).source(data)

    @logged_operation
    def review_finalization(self, log=lambda _: None):
        from usb_array_manager.services.deployment_finalization import MirrorFinalization
        return MirrorFinalization(self).review(logged_callback("Existing mirror finishing review", log))

    @logged_operation
    @controlled_mutation
    def finalize_deployment(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.deployment_finalization import MirrorFinalization
        return MirrorFinalization(self).execute(confirmation, logged_callback("Existing mirror finishing", log))

    @staticmethod
    def _current_proof(d, source):
        return (source.get("attachment") or {}).get("member_proof") or d["member_proof"]

    @logged_operation
    def inspect_headers(self):
        """Bounded byte observations only; never a replacement for native proof."""
        from usb_array_manager.services.production_windows import image_path
        from usb_array_manager.services.vhdx_header_diagnostics import inspect_vhdx_headers

        d = self.store.load()["deployment"]
        result = dict(status="OBSERVATIONS_ONLY", risk="READ_ONLY", ownership_proven=False,
                      full_integrity_proven=False, storage_mutation_authorized=False, members={})
        if d is None:
            return result
        members = d["authorized"]["members"]
        if set(members) != {"1", "2", "3", "4"}:
            raise DeploymentError("Four recorded deployment paths are required for header observations.")
        for slot, member in sorted(members.items()):
            if str(member["slot"]) != slot:
                raise DeploymentError("Recorded member slot is inconsistent.")
            path = image_path(member["path"])
            result["members"][slot] = dict(path=str(path), headers=inspect_vhdx_headers(path))
        return result

    @logged_operation
    def review_revision(self, log=lambda _: None):
        log = logged_callback("Revised mirror review", log)
        with self.preparation.store.exclusive():
            data = self.store.load()
            source = self._revision_source(data)
            d = data["deployment"]
            plan = dict(d["authorized"])
            plan.pop("continuation")
            plan.update(size=48 * GIB, fingerprints=self._fingerprints(), reviewed_at=now())
            if plan["size"] >= source["previous_size"]:
                raise DeploymentError("Revision must reduce the previously authorized size.")
            runner = self.runner_factory()
            try:
                self._revalidate(plan, runner, allowed=source)
                proof = self._current_proof(d, source)
                runner.prove_images(plan["members"], proof)
                if runner.no_storage_jobs() is not True:
                    raise DeploymentError("Active or unknown storage jobs block revised deployment.")
                observed = runner.snapshot(plan, dict(d, member_proof=proof))
                verify_observation(plan, d, observed, "POOL_CREATED")
                if observed.get("mirror_capacity") is None:
                    raise DeploymentError("Current provider capacity evidence is required for the revised size.")
                verify_mirror_capacity(plan, observed)
                source.update(boot_time=self._continuation_boot(runner, d), state_revision=data["_state_revision"],
                              observed_digest=self._pool_observation_digest(observed))
                plan["revision"] = source
                log("48 GiB plan reviewed against the exact existing pool, four owned members and no storage jobs. New typed confirmation required.")
                return DeploymentReview(json.dumps(plan, sort_keys=True))
            finally:
                runner.close()

    def _validate_revision(self, plan, data, runner):
        source = self._revision_source(data)
        binding = plan.get("revision")
        if (not isinstance(binding, dict)
            or set(binding) != set(source) | {"boot_time", "state_revision", "observed_digest"}
            or any(binding.get(k) != v for k, v in source.items())):
            raise DeploymentError("Revised source evidence changed after review.")
        if binding.get("state_revision") != data["_state_revision"] or plan["size"] != 48 * GIB:
            raise DeploymentError("Revised size or persistent revision changed after review.")
        expected = dict(data["deployment"]["authorized"])
        expected.pop("continuation")
        expected.update(size=48 * GIB, fingerprints=self._fingerprints(), reviewed_at=plan["reviewed_at"])
        reviewed = dict(plan)
        reviewed.pop("revision")
        if reviewed != expected or self._continuation_boot(runner, data["deployment"]) != binding.get("boot_time"):
            raise DeploymentError("Revised plan or Windows boot changed after review.")
        self._revalidate(plan, runner, allowed=binding)
        proof = self._current_proof(data["deployment"], source)
        runner.prove_images(plan["members"], proof)
        observed = runner.snapshot(plan, dict(data["deployment"], member_proof=proof))
        verify_observation(plan, data["deployment"], observed, "POOL_CREATED")
        verify_mirror_capacity(plan, observed)
        if self._pool_observation_digest(observed) != binding.get("observed_digest"):
            raise DeploymentError("Revised live pool/capacity evidence changed after confirmation.")

    @staticmethod
    def _pool_observation_digest(observed):
        value = json.loads(json.dumps(observed))
        for key in ("member_ids", "virtual_ids"):
            value["pool"][key] = sorted(map(token, value["pool"][key]))
        if value.get("mirror"):
            value["mirror"]["member_ids"] = sorted(map(token, value["mirror"]["member_ids"]))
        return digest(value)

    @staticmethod
    def _continuation_boot(runner, source):
        boot = runner.boot_time()
        start = datetime.fromisoformat(source["started_at"])
        boot_at = datetime.fromisoformat(boot)
        current = datetime.fromisoformat(now())
        if start.tzinfo is None or boot_at.tzinfo is None or not boot_at <= start <= current:
            raise DeploymentError("Continuation is limited to the original Windows boot.")
        return boot

    @logged_operation
    def review_continuation(self, log=lambda _: None):
        log = logged_callback("Deployment continuation review", log)
        with self.preparation.store.exclusive():
            data = self.store.load()
            source = self._continuation_source(data)
            d = data["deployment"]
            runner = self.runner_factory()
            try:
                plan = json.loads(json.dumps(d["authorized"]))
                plan.update(fingerprints=self._fingerprints(),
                            image_identity_kind=VHDX_IMAGE_ID_KIND, reviewed_at=now())
                self._revalidate(plan, runner, allowed=source)
                runner.prove_images(plan["members"], d["member_proof"])
                observed = runner.snapshot(plan, d)
                verify_observation(plan, d, observed, "POOL_CREATED")
                verify_mirror_capacity(plan, observed)
                source.update(
                    boot_time=self._continuation_boot(runner, d),
                    state_revision=data["_state_revision"],
                    observed_digest=self._pool_observation_digest(observed),
                )
                plan["continuation"] = source
                log("Exact existing pool and four owned attached members verified. Remaining stages require fresh human confirmation.")
                return DeploymentReview(json.dumps(plan, sort_keys=True))
            finally:
                runner.close()

    def _validate_continuation(self, plan, data, runner):
        source = self._continuation_source(data)
        binding = plan.get("continuation")
        if (not isinstance(binding, dict)
            or set(binding) != set(source) | {"boot_time", "state_revision", "observed_digest"}
            or any(binding.get(k) != v for k, v in source.items())):
            raise DeploymentError("Continuation source changed after confirmation.")
        if binding.get("state_revision") != data["_state_revision"]:
            raise DeploymentError("Deployment revision changed after confirmation.")
        expected = json.loads(json.dumps(data["deployment"]["authorized"]))
        expected.update(fingerprints=self._fingerprints(),
                        image_identity_kind=VHDX_IMAGE_ID_KIND, reviewed_at=plan["reviewed_at"])
        reviewed = dict(plan)
        reviewed.pop("continuation")
        if reviewed != expected:
            raise DeploymentError("Continuation plan changed after review.")
        if self._continuation_boot(runner, data["deployment"]) != binding.get("boot_time"):
            raise DeploymentError("Windows boot changed after review.")
        self._revalidate(plan, runner, allowed=binding)
        runner.prove_images(plan["members"], data["deployment"]["member_proof"])
        observed = runner.snapshot(plan, data["deployment"])
        verify_observation(plan, data["deployment"], observed, "POOL_CREATED")
        verify_mirror_capacity(plan, observed)
        if self._pool_observation_digest(observed) != binding.get("observed_digest"):
            raise DeploymentError("Live pool evidence changed after confirmation.")

    @logged_operation
    @controlled_mutation
    def continue_deployment(self, confirmation, log=lambda _: None):
        return self._continue_existing(confirmation, log)

    @logged_operation
    @controlled_mutation
    def revise_deployment(self, confirmation, log=lambda _: None):
        return self._continue_existing(confirmation, log, revised=True)

    def _continue_existing(self, confirmation, log, *, revised=False):
        log = logged_callback("Revised 48 GiB deployment" if revised else "Storage deployment continuation", log)
        key = "revision" if revised else "continuation"
        if not isinstance(confirmation, DeploymentConfirmation) or not confirmation.review.payload.get(key):
            raise DeploymentError("A fresh typed continuation confirmation is required.")
        confirmation.check()
        plan = confirmation.review.payload
        with self.preparation.store.exclusive():
            data = self.store.load()
            runner = self.runner_factory()
            started = False
            try:
                (self._validate_revision if revised else self._validate_continuation)(plan, data, runner)
                previous = json.loads(json.dumps(data["deployment"]))
                source = plan[key]
                d = json.loads(json.dumps(previous))
                d.update(operation_metadata(), authorized=plan, previous_deployment=previous,
                         started_at=now(), status="DEPLOYMENT INCOMPLETE",
                         pending_stage=None, exception=None, traceback=None)
                d["revised_from" if revised else "continued_from"] = {
                    k: source[k] for k in ("operation_id", "receipt_digest", "deployment_digest")
                }
                if revised:
                    d["revised_from"]["ancestors"] = source["ancestors"]
                    d["member_proof"] = self._current_proof(previous, source)
                data["deployment"] = d
                self._save(data, "Typed 48 GiB revision accepted; historical failed operations retained."
                           if revised else "Typed continuation accepted for the proven existing pool.", log)
                started = True
                return self._run_remaining(data, runner, plan, log, allowed=source)
            except BaseException as error:
                if started:
                    d = data["deployment"]
                    d.update(status="RECOVERY REQUIRED", exception=str(error),
                             traceback="".join(traceback.format_exception(error)))
                    try:
                        self._save(data, "Continuation interrupted; human review required.", log)
                    except OSError:
                        pass
                raise
            finally:
                runner.close()

    def _revalidate_context(self, plan, runner, *, creating=False, allowed=None):
        self._pending(allowed)
        from usb_array_manager.services.storage_mode_change import revalidate_mode_change_context
        revalidate_mode_change_context(self, runner)
        binding = plan.get("finalization") or plan.get("revision") or plan.get("continuation")
        if binding and runner.boot_time() != binding["boot_time"]:
            raise DeploymentError("Windows boot changed after continuation review.")
        if (plan.get("revision") or plan.get("finalization")) and runner.no_storage_jobs() is not True:
            raise DeploymentError("Active or unknown storage jobs block revised deployment.")
        if plan.get("finalization"):
            from usb_array_manager.services.deployment_finalization import finalization_code_hashes
            if plan["finalization"]["code_hashes"] != finalization_code_hashes():
                raise DeploymentError("Mirror finishing code changed after confirmation.")
        if self._fingerprints() != plan["fingerprints"]:
            raise DeploymentError("Authorized persistent state changed after confirmation.")
        review = self._hosts(runner, creating=creating)
        data = self.production.manifest.load()
        if digest(data) != plan["manifest_digest"]:
            raise DeploymentError("Production manifest changed after confirmation.")
        self.production._validate_members(data, review)

    def _revalidate(self, plan, runner, *, creating=False, allowed=None):
        self._revalidate_context(plan, runner, creating=creating, allowed=allowed)
        for member in plan["members"].values():
            runner.assert_owned(member)

    def _save(self, data, message, log):
        d = data["deployment"]
        d["updated_at"] = now()
        d["events"].append(dict(at=d["updated_at"], stage=d["stage"], pending=d["pending_stage"], message=message))
        self.store.save(data)
        if 'mode_change_authorization' in d:
            self._mode_change_state_revision = data._revision
        safety_event("storage_deployment", result=d["status"], details=d)
        log(message)

    def _intent(self, data, stage, proof, log):
        d = data["deployment"]
        d["pending_stage"] = stage
        self._save(data, "Intent saved for " + stage, log)
        mutation_step(stage, proof)

    def _run_remaining(self, data, runner, plan, log, *, allowed=None):
        d = data["deployment"]
        shared = d["member_proof"]
        for stage in STAGES[STAGES.index(d["stage"]) + 1:-1]:
            self._revalidate(plan, runner, allowed=allowed)
            runner.prove_images(plan["members"], shared)
            if d["stage"] == "ATTACHED":
                verify_collection(runner.inspect_together(plan["members"]), plan["members"], previous=shared)
                environment = runner.environment()
                self._check_environment(environment, plan["members"])
                if environment != dict(subsystem_id=plan["subsystem_id"], pools=plan["other_pools"]):
                    raise DeploymentError("Pool topology changed before pool creation.")
            else:
                observed = runner.snapshot(plan, d)
                verify_observation(plan, d, observed, d["stage"])
                if stage == "MIRROR_CREATED":
                    verify_mirror_capacity(plan, observed)
            self._intent(data, stage, dict(authorized=plan, identities=d["identities"], member_proof=shared), log)
            self._revalidate(plan, runner, allowed=allowed)
            runner.prove_images(plan["members"], shared)
            result = runner.mutate(stage, plan, d)
            if not isinstance(result, dict):
                raise DeploymentError("Storage command result is untrusted.")
            d["identities"].update(result)
            self._save(data, "Command returned for " + stage + "; verifying live postconditions.", log)
            observed = runner.snapshot(plan, d)
            verify_observation(plan, d, observed, stage)
            if stage == "MIRROR_CREATED":
                d["identities"]["disk_id"] = observed["disk"]["id"]
            if stage == "IO_VERIFIED":
                if result.get("io_verified") is not True:
                    raise DeploymentError("Final NTFS read/write roundtrip is unproven.")
                d["io_verified"] = True
            d.update(stage=stage, pending_stage=None, observed=observed)
            self._save(data, stage + " verified from live Windows state.", log)
            mutation_result(result, observed)
        self._revalidate(plan, runner, allowed=allowed)
        runner.prove_images(plan["members"], shared)
        final = runner.snapshot(plan, d)
        verify_observation(plan, d, final, "FINAL_VERIFIED")
        if not d["io_verified"]:
            raise DeploymentError("Final read/write verification is absent.")
        d.update(stage="FINAL_VERIFIED", status="COMPLETE", observed=final, pending_stage=None)
        layout = _layout(plan)
        self._save(data, f"COMPLETE: exact pool, actual {layout.copies}-copy/{layout.columns}-column fixed {layout.resiliency} and usable NTFS verified.", log)
        return json.loads(json.dumps(d))

    @logged_operation
    @controlled_mutation
    def deploy(self, confirmation, log=lambda _: None):
        log = logged_callback("Storage deployment", log)
        if not isinstance(confirmation, DeploymentConfirmation):
            raise DeploymentError("Typed deployment confirmation is required.")
        if any(key in confirmation.review.payload for key in ('continuation', 'revision', 'finalization')):
            raise DeploymentError('Use the separate confirmation flow for an existing deployment.')
        confirmation.check()
        plan = confirmation.review.payload
        self._validate_plan(plan)
        with self.preparation.store.exclusive():
            data = self.store.load()
            if data["deployment"] is not None:
                raise DeploymentError("Deployment already recorded; duplicate dispatch forbidden.")
            runner = self.runner_factory()
            started = False
            try:
                self._revalidate(plan, runner, creating=True)
                if runner.environment() != dict(subsystem_id=plan["subsystem_id"], pools=plan["other_pools"]):
                    raise DeploymentError("Windows storage topology changed after confirmation.")
                for m in plan["members"].values():
                    if runner.is_attached(m["path"]):
                        raise DeploymentError("Unexpected pre-existing attachment.")
                data["deployment"] = dict(
                    operation_metadata(), authorized=plan, status="DEPLOYMENT INCOMPLETE",
                    stage="PRECHECK", pending_stage=None, identities={}, observed=None,
                    started_at=now(), updated_at=now(), events=[], attached_slots=[],
                    io_verified=False, exception=None, traceback=None,
                )
                self._save(data, "Exact typed deployment plan accepted.", log)
                started = True
                d = data["deployment"]
                for slot, member in sorted(plan["members"].items()):
                    self._revalidate(plan, runner)
                    if runner.is_attached(member["path"]):
                        raise DeploymentError("Member attachment changed before dispatch.")
                    self._intent(data, "ATTACH_SLOT_" + slot, dict(member=member, authorized=plan), log)
                    self._revalidate(plan, runner)
                    runner.attach(member, permanent=True)
                    runner.assert_owned(member)
                    if not runner.is_attached(member["path"]):
                        raise DeploymentError("Persistent deployment attachment not proven.")
                    d["attached_slots"].append(slot)
                    self._save(data, "Persistent attachment verified for slot " + slot, log)
                    mutation_result(
                        dict(permanent=True, attached=True),
                        dict(slot=slot, path=member["path"], ownership=member["ownership"]),
                    )
                previous = {s: m["virtual_identity"] for s, m in plan["members"].items()}
                shared = verify_collection(runner.inspect_together(plan["members"]), plan["members"], previous=previous)
                shared = verify_collection(runner.inspect_together(plan["members"]), plan["members"], previous=shared)
                d.update(stage="ATTACHED", pending_stage=None, member_proof=shared)
                self._save(data, "Four live File Backed Virtual members and CanPool=True proven.", log)
                return self._run_remaining(data, runner, plan, log)
            except BaseException as error:
                if started:
                    d = data["deployment"]
                    d.update(status="RECOVERY REQUIRED", exception=str(error),
                             traceback="".join(traceback.format_exception(error)))
                    try:
                        self._save(data, "Deployment interrupted. Preserve all objects and attachments for human review.", log)
                    except OSError:
                        pass  # Last durable intent still forbids automatic replay.
                raise
            finally:
                runner.close()  # Permanent attachments remain; never detach pooled storage.

    @logged_operation
    def inspect(self, log=lambda _: None):
        data = self.store.load()
        d = data["deployment"]
        if d is None:
            return dict(status="NOT DEPLOYED", recorded=None, live=None,
                        blockers=["A fresh GUI review and typed confirmation are required."])
        if d["status"] != "COMPLETE":
            runner = self.runner_factory()
            try:
                live = runner.recovery_snapshot(d["authorized"], d)
            except Exception as error:
                live = dict(observation_error=str(error))
            finally:
                runner.close()
            blockers = ["Deployment has no proven successful terminal state. Candidate observations require human ownership review."]
            found = False
            for candidate in live.get("pool_candidates", []):
                if token(candidate.get("id")) == token(d["identities"].get("pool_id")):
                    found = True
                capacity = candidate.get("mirror_capacity") or {}
                if token(candidate.get("id")) == token(d["identities"].get("pool_id")) and capacity.get("supported") is False:
                    blockers.append(
                        "Mirror capacity precheck: requested " + gib(d["authorized"]["size"])
                        + "; provider maximum " + gib(capacity.get("maximum"))
                        + "; increment " + gib(capacity.get("divisor"))
                        + ". Revised size needs a new human-authorized plan. " + str(capacity.get("query_error", ""))
                    )
            if "pool_candidates" in live and not found:
                blockers.append("The recorded pool is not currently discovered. Restore and revalidate the original VHDX attachments before any revised mirror plan; do not recreate the pool.")
            return dict(status="RECOVERY REQUIRED", recorded=d, live=live, blockers=blockers)
        journal = MutationJournal(self.preparation.store.path.parent / "mutation_operations.json").summary()
        receipt = journal["operations"].get(d["operation_id"])
        if (journal["pending"] or not receipt or receipt["status"] != "SUCCEEDED"
                or digest(receipt["postcondition"]) != digest(d)):
            return dict(status="RECOVERY REQUIRED", recorded=d, live=None,
                        blockers=["Final operation receipt is incomplete; recorded COMPLETE is insufficient."])
        runner = self.runner_factory()
        try:
            if digest(self.production.manifest.load()) != d["authorized"]["manifest_digest"]:
                raise DeploymentError("Production manifest changed after deployment.")
            review, hosts = self.production.prerequisites(
                self.production.detector(), require_temporary=False, require_creation_space=False,
            )
            self.production._validate_members(self.production.manifest.load(), review)
            runner.validate_hosts(hosts, self.preparation.protected)
            runner.prove_images(d["authorized"]["members"], d["member_proof"])
            live = runner.snapshot(d["authorized"], d)
            verify_observation(d["authorized"], d, live, "FINAL_VERIFIED")
            return dict(status="COMPLETE", recorded=d, live=live, blockers=[])
        except Exception as error:
            return dict(status="RECOVERY REQUIRED", recorded=d, live=None, blockers=[str(error)])
        finally:
            runner.close()
