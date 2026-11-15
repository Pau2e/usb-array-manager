import copy
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_production_vhdx as production
from usb_array_manager.services.application_logging import start_logging
from usb_array_manager.services.mutation_receipts import MutationJournal
from usb_array_manager.services.state_file import StateError, StateFile
from usb_array_manager.services.raid10_plan_store import Raid10PlanStore
from usb_array_manager.services.storage_deployment import (
    DeploymentConfirmation, DeploymentError, StorageDeploymentService, STAGES,
)


class FakeDeploymentRunner:
    def __init__(self, native):
        self.native = native
        self.pools = []
        self.mutations = []
        self.stage = "ATTACHED"
        self.fault = None
        self.interrupt = None
        self.change = lambda observation: observation

    def __getattr__(self, name):
        return getattr(self.native, name)

    def environment(self):
        return dict(subsystem_id="windows-local-subsystem", pools=copy.deepcopy(self.pools))

    def boot_time(self):
        return "2000-01-01T00:00:00+00:00"

    def attach(self, member, *, permanent=False):
        if permanent is not True:
            raise AssertionError("Deployment attachments must have permanent lifetime")
        self.mutations.append("ATTACH_SLOT_" + str(member["slot"]))
        self.native.attach(member)
        if self.fault == self.mutations[-1]:
            raise RuntimeError("Injected attach uncertainty")

    def prove_images(self, members, previous):
        for m in members.values():
            self.native.assert_owned(m)
            if m["path"] not in self.native.attached:
                raise DeploymentError("Member attachment disappeared")

    def mutate(self, stage, plan, state):
        self.mutations.append(stage)
        self.stage = stage  # The object may already exist when the caller loses its result.
        if self.fault == stage:
            raise RuntimeError("Injected failure after " + stage)
        if self.interrupt == stage:
            raise KeyboardInterrupt("Injected interruption after " + stage)
        return {
            "POOL_CREATED": dict(pool_id="owned-pool"),
            "MIRROR_CREATED": dict(mirror_id="owned-mirror"),
            "DISK_INITIALIZED": dict(disk_id="spaces-disk"),
            "PARTITION_CREATED": dict(
                partition_id="new-partition",
                volume_id=r"\\?\Volume{12345678-1234-1234-1234-123456789012}" + "\\",
            ),
            "FORMAT_COMPLETED": {},
            "IO_VERIFIED": dict(io_verified=True, io_sha256="test-checksum"),
        }[stage]

    def snapshot(self, plan, state):
        members = [m["virtual_identity"]["physical_unique_id"] for m in plan["members"].values()]
        pool = dict(
            id="owned-pool", subsystem_id="windows-local-subsystem",
            health="Healthy", operational=["OK"], primordial=False, read_only=False,
            member_ids=members, virtual_ids=[],
        )
        r = dict(pool=pool, other_pools=copy.deepcopy(self.pools), mirror=None, disk=None, partitions=[], volume=None)
        index = STAGES.index(self.stage)
        if index >= STAGES.index("MIRROR_CREATED"):
            pool["virtual_ids"] = ["owned-mirror"]
            r["mirror"] = dict(
                id="owned-mirror", resiliency="Mirror", copies=2, columns=2,
                provisioning="Fixed", size=plan["size"], footprint=2 * plan["size"],
                interleave=262144, health="Healthy", operational=["OK"], member_ids=members,
            )
            r["disk"] = dict(
                id="spaces-disk", size=plan["size"], bus="Spaces", health="Healthy",
                style="RAW" if index < STAGES.index("DISK_INITIALIZED") else "GPT",
                system=False, boot=False, offline=False, read_only=False,
            )
        if index >= STAGES.index("PARTITION_CREATED"):
            r["partitions"] = [dict(
                id="new-partition", type="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7",
                size=plan["size"] - 32 * 1024**2, system=False, boot=False,
            )]
            r["volume"] = dict(
                id=state["identities"]["volume_id"], partition_id="new-partition",
                filesystem="RAW" if index < STAGES.index("FORMAT_COMPLETED") else "NTFS",
                label=plan["label"], size=plan["size"] - 64 * 1024**2,
                free=plan["size"] - 128 * 1024**2, letter="Z",
                health="Healthy", operational=["OK"],
            )
        return self.change(r)

    def recovery_snapshot(self, plan, state):
        return dict(
            ownership="UNPROVEN_OBSERVATIONS_ONLY", observed_stage=self.stage,
            automatic_replay_allowed=False,
        )


class StorageDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.domain = production.ProductionVhdxTests()
        self.domain.setUp()
        self.addCleanup(self.domain.doCleanups)
        self.domain.create()
        Raid10PlanStore(self.domain.root / "raid10_plan.json").save(
            self.domain.plan.pairs, saved_at=self.domain.plan.saved_at,
        )
        self.runner = FakeDeploymentRunner(self.domain.runner)
        self.service = StorageDeploymentService(
            self.domain.service, runner_factory=lambda: self.runner,
        )
        self.journal = MutationJournal(self.domain.root / "mutation_operations.json")

    def confirmation(self):
        review = self.service.review()
        return DeploymentConfirmation(review, review.phrase)

    def test_exact_four_member_deployment_receipt_and_readonly_diagnostics(self):
        session = start_logging(self.domain.root / "logs", install_hooks=False)
        self.addCleanup(session.close)
        confirmation = self.confirmation()
        self.assertIn("RAID10-like", confirmation.review.describe())
        result = self.service.deploy(confirmation)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["stage"], "FINAL_VERIFIED")
        self.assertEqual(len(result["attached_slots"]), 4)
        self.assertEqual(self.runner.mutations, [
            "ATTACH_SLOT_1", "ATTACH_SLOT_2", "ATTACH_SLOT_3", "ATTACH_SLOT_4",
            *STAGES[2:-1],
        ])
        receipt = self.journal.load()["operations"][result["operation_id"]]
        self.assertEqual(receipt["status"], "SUCCEEDED")
        self.assertEqual(receipt["postcondition"], result)
        self.assertEqual(len(receipt["steps"]), 10)
        self.assertTrue(all(step["result"]["status"] == "VERIFIED" for step in receipt["steps"]))
        self.assertEqual(receipt["steps"][-1]["result"]["postcondition"]["volume"]["filesystem"], "NTFS")
        self.assertEqual(receipt["session_id"], session.session_id)
        self.assertEqual(receipt["authorized_identity_snapshot"]["review"]["payload_json"],
                         confirmation.review.payload_json)
        before = self.service.store.path.read_bytes()
        calls = list(self.runner.mutations)
        status = self.service.inspect()
        self.assertEqual(status["status"], "COMPLETE")
        self.assertEqual(status["live"]["mirror"]["columns"], 2)
        self.assertEqual(status["live"]["volume"]["filesystem"], "NTFS")
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), before)
        events = [json.loads(s) for s in session.events_path.read_text().splitlines()]
        matched = [e for e in events if e["operation_id"] == result["operation_id"]]
        self.assertTrue(any(e["event_type"] == "storage_deployment" for e in matched))
        self.assertTrue(any(e["event_type"] == "mutation_receipt" and e["result"] == "SUCCEEDED" for e in matched))
        self.assertEqual(len(self.domain.runner.attached), 4)

    def test_wrong_confirmation_never_attaches(self):
        c = self.confirmation()
        with self.assertRaises(DeploymentError):
            self.service.deploy(replace(c, phrase="CREATE PRODUCTION VHDXS"))
        self.assertEqual(self.runner.mutations, [])

    def test_state_changed_after_confirmation_aborts_before_mutation(self):
        c = self.confirmation()
        state = self.domain.preparation.store.load()
        state["generation"] += 1
        self.domain.preparation.store.save(state)
        with self.assertRaisesRegex(DeploymentError, "state changed"):
            self.service.deploy(c)
        self.assertEqual(self.runner.mutations, [])
        self.assertFalse(self.service.store.path.exists())

    def test_missing_or_replaced_member_blocks_before_attachment(self):
        c = self.confirmation()
        for devices in (
            self.domain.devices[:3],
            [replace(self.domain.devices[0], serial_number="REPLACED"), *self.domain.devices[1:]],
        ):
            with self.subTest(devices=len(devices)), patch.object(self.domain.service, "detector", return_value=devices):
                with self.assertRaises(Exception):
                    self.service.deploy(c)
                self.assertEqual(self.runner.mutations, [])

    def test_changed_file_ownership_blocks_before_attachment(self):
        c = self.confirmation()
        m = c.review.payload["members"]["1"]
        self.domain.runner.files[m["path"]] = {"changed": True}
        with self.assertRaises(Exception):
            self.service.deploy(c)
        self.assertEqual(self.runner.mutations, [])

    def test_cleanup_blocks_review_and_dispatch(self):
        c = self.confirmation()
        with patch(
            "usb_array_manager.services.probe_cleanup.ProbeCleanupGate.require_clear",
            side_effect=DeploymentError("cleanup unresolved"),
        ):
            with self.assertRaisesRegex(DeploymentError, "cleanup"):
                self.service.review()
            with self.assertRaisesRegex(DeploymentError, "cleanup"):
                self.service.deploy(c)
        self.assertEqual(self.runner.mutations, [])

    def test_unrelated_existing_pool_is_preserved_and_never_selected(self):
        self.runner.pools = [dict(id="foreign-pool", name="UserData", member_ids=["foreign-member"], virtual_ids=["foreign-vd"])]
        c = self.confirmation()
        result = self.service.deploy(c)
        self.assertEqual(result["observed"]["other_pools"], self.runner.pools)
        self.assertEqual(result["identities"]["pool_id"], "owned-pool")

    def test_existing_selected_member_pool_blocks_review(self):
        m = self.domain.service.manifest.load()["members"]["1"]
        self.runner.pools = [dict(id="foreign", member_ids=[m["virtual_identity"]["physical_unique_id"]], virtual_ids=[])]
        with self.assertRaisesRegex(DeploymentError, "already belongs"):
            self.service.review()
        self.assertEqual(self.runner.mutations, [])

    def test_canpool_false_blocks_pool_creation(self):
        c = self.confirmation()
        self.domain.runner.mutate_rows = lambda rows: [dict(r, can_pool=False) for r in rows]
        with self.assertRaises(Exception):
            self.service.deploy(c)
        self.assertNotIn("POOL_CREATED", self.runner.mutations)
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_wrong_pool_membership_never_creates_mirror(self):
        c = self.confirmation()
        def wrong(r):
            r["pool"]["member_ids"][0] = "foreign-member"
            return r
        self.runner.change = wrong
        with self.assertRaises(DeploymentError):
            self.service.deploy(c)
        self.assertNotIn("MIRROR_CREATED", self.runner.mutations)

    def test_wrong_geometry_never_initializes_or_formats(self):
        for field, value in (("columns", 1), ("copies", 1), ("resiliency", "Simple"), ("provisioning", "Thin")):
            domain = StorageDeploymentTests()
            domain.setUp()
            try:
                c = domain.confirmation()
                def wrong(r):
                    if r["mirror"]:
                        r["mirror"][field] = value
                    return r
                domain.runner.change = wrong
                with self.subTest(field=field), self.assertRaises(DeploymentError):
                    domain.service.deploy(c)
                self.assertNotIn("DISK_INITIALIZED", domain.runner.mutations)
                self.assertNotIn("FORMAT_COMPLETED", domain.runner.mutations)
            finally:
                domain.doCleanups()

    def test_failure_after_every_mutation_preserves_evidence_and_blocks_restart(self):
        for stage in ["ATTACH_SLOT_1", *STAGES[2:-1]]:
            domain = StorageDeploymentTests()
            domain.setUp()
            try:
                c = domain.confirmation()
                domain.runner.fault = stage
                with self.subTest(stage=stage), self.assertRaises(RuntimeError):
                    domain.service.deploy(c)
                d = domain.service.store.load()["deployment"]
                self.assertEqual(d["status"], "RECOVERY REQUIRED")
                self.assertEqual(d["pending_stage"], stage)
                self.assertIsNotNone(d["traceback"])
                restarted = StorageDeploymentService(domain.domain.service, runner_factory=lambda: domain.runner)
                self.assertEqual(restarted.inspect()["status"], "RECOVERY REQUIRED")
                self.assertFalse(restarted.inspect()["live"]["automatic_replay_allowed"])
                calls = list(domain.runner.mutations)
                with self.assertRaises(Exception):
                    restarted.review()
                with self.assertRaises(Exception):
                    restarted.deploy(c)
                self.assertEqual(domain.runner.mutations, calls)
                receipt = domain.journal.load()["operations"][d["operation_id"]]
                self.assertEqual(receipt["status"], "NEEDS_REVIEW")
            finally:
                domain.doCleanups()

    def test_interrupt_after_mirror_is_not_complete(self):
        c = self.confirmation()
        self.runner.interrupt = "MIRROR_CREATED"
        with self.assertRaises(KeyboardInterrupt):
            self.service.deploy(c)
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")
        self.assertNotIn("FORMAT_COMPLETED", self.runner.mutations)

    def test_complete_state_without_success_receipt_requires_recovery(self):
        self.service.deploy(self.confirmation())
        data = self.journal.load()
        receipt = next(r for r in data["operations"].values() if r["operation_type"] == "StorageDeploymentService.deploy")
        receipt["status"] = "MUTATING"
        receipt["postcondition"] = None
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_existing_deployment_blocks_legacy_production_and_host_mutations(self):
        self.service.deploy(self.confirmation())
        with self.assertRaisesRegex(StateError, "deployment evidence"):
            self.domain.service.verify_existing("VERIFY PRODUCTION VHDXS", "any")
        self.assertEqual(len(self.domain.runner.attached), 4)

    def test_diagnostic_command_calls_same_service_without_dispatch(self):
        from usb_array_manager.services.runtime_diagnostics import RuntimeDiagnostics
        app = RuntimeDiagnostics(self.domain.root)
        with patch.object(app.deployment, "inspect", wraps=app.deployment.inspect) as inspect:
            self.assertEqual(app.run("deployment")["status"], "NOT DEPLOYED")
        inspect.assert_called_once()
        self.assertEqual(self.runner.mutations, [])

    def test_persistence_change_during_intent_commit_blocks_the_next_command(self):
        c = self.confirmation()
        original = self.service.store.save
        changed = False
        def save(data):
            nonlocal changed
            original(data)
            if not changed and data["deployment"]["pending_stage"] == "POOL_CREATED":
                changed = True
                state = self.domain.slots._load_assignments()
                state[1]["changed_after_authorization"] = True
                self.domain.slots._save_assignments(state)
        with patch.object(self.service.store, "save", side_effect=save):
            with self.assertRaisesRegex(DeploymentError, "state changed"):
                self.service.deploy(c)
        self.assertNotIn("POOL_CREATED", self.runner.mutations)
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_final_verification_failure_cannot_publish_complete(self):
        c = self.confirmation()
        count = 0
        def change(r):
            nonlocal count
            if self.runner.stage == "IO_VERIFIED":
                count += 1
                if count == 2:
                    r["volume"]["size"] = 1
            return r
        self.runner.change = change
        with self.assertRaises(DeploymentError):
            self.service.deploy(c)
        record = self.service.store.load()["deployment"]
        self.assertEqual(record["stage"], "IO_VERIFIED")
        self.assertEqual(record["status"], "RECOVERY REQUIRED")

    def test_deployed_member_disappearing_invalidates_live_diagnostic(self):
        self.service.deploy(self.confirmation())
        self.domain.runner.attached.clear()
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_untrusted_deployment_state_is_not_overwritten(self):
        self.service.store.path.write_text('{"schema_version":1,"deployment":{"status":"COMPLETE"}}')
        before = self.service.store.path.read_bytes()
        with self.assertRaises(StateError):
            self.service.review()
        self.assertEqual(self.service.store.path.read_bytes(), before)
        self.assertEqual(self.runner.mutations, [])

    def test_persisted_plan_change_cannot_hide_behind_cached_gui_plan(self):
        c = self.confirmation()
        self.service.plan_store.save(((1, 3), (2, 4)))
        with self.assertRaises(DeploymentError):
            self.service.deploy(c)
        self.assertEqual(self.runner.mutations, [])

    def test_provider_capacity_blocks_mirror_before_durable_mutation_intent(self):
        c = self.confirmation()
        self.runner.change = lambda observed: dict(observed, mirror_capacity={
            "supported": False, "requested": c.review.payload["size"],
            "maximum": 48 * 1024**3, "divisor": 2 * 1024**3,
        })
        with self.assertRaisesRegex(DeploymentError, "supported size bounds"):
            self.service.deploy(c)
        record = self.service.store.load()["deployment"]
        self.assertEqual(record["stage"], "POOL_CREATED")
        self.assertIsNone(record["pending_stage"])
        self.assertNotIn("MIRROR_CREATED", self.runner.mutations)
        self.assertEqual(record["authorized"]["size"], c.review.payload["size"])

    def test_recovery_inspection_reports_capacity_without_replaying_or_clearing_intent(self):
        self.runner.fault = "MIRROR_CREATED"
        with self.assertRaises(RuntimeError):
            self.service.deploy(self.confirmation())
        d = self.service.store.load()["deployment"]
        state = self.service.store.path.read_bytes()
        calls = list(self.runner.mutations)
        self.runner.recovery_snapshot = lambda plan, data: dict(pool_candidates=[dict(
            id=d["identities"]["pool_id"], mirror_capacity=dict(
                supported=False, maximum=48 * 1024**3, divisor=2 * 1024**3,
            ),
        )], automatic_replay_allowed=False)
        result = self.service.inspect()
        self.assertTrue(any("48.00 GiB" in reason for reason in result["blockers"]))
        self.assertEqual(result["recorded"]["pending_stage"], "MIRROR_CREATED")
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(self.runner.mutations, calls)

    def test_missing_pool_inspection_explains_attachment_block_without_replay(self):
        self.runner.fault = "MIRROR_CREATED"
        with self.assertRaises(RuntimeError):
            self.service.deploy(self.confirmation())
        calls = list(self.runner.mutations)
        self.runner.recovery_snapshot = lambda plan, data: dict(pool_candidates=[], automatic_replay_allowed=False)
        result = self.service.inspect()
        self.assertTrue(any("not currently discovered" in reason for reason in result["blockers"]))
        self.assertEqual(self.runner.mutations, calls)
