"""Manual attachment-only recovery: fake storage, durable receipts and no formatting."""
import copy
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_deployment_revision as revision
from usb_array_manager.services.deployment_attachments import AttachmentConfirmation
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate, ProbeCleanupBlocked


class AttachmentRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = revision.RevisedMirrorTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service, self.runner, self.journal = self.fixture.service, self.fixture.runner, self.fixture.journal
        self.runner.native.attached.clear()
        self.source = self.service.store.load()["deployment"]
        self.members = self.source["authorized"]["members"]
        self.current = {}
        self.runner.environment = lambda: dict(subsystem_id=self.source["authorized"]["subsystem_id"], pools=(
            [dict(id=self.source["identities"]["pool_id"], name=self.source["authorized"]["pool_name"],
                  member_ids=[m["virtual_identity"]["physical_unique_id"] for m in self.members.values()], virtual_ids=[])]
            if len(self.runner.native.attached) == 4 else []))
        def capture(member, previous):
            self.current[str(member["slot"])] = dict(previous,
                physical_object_id="recovered-object-" + str(member["slot"]),
                physical_device_id=str(90 + member["slot"]), disk_number=90 + member["slot"],
                device_path=r"\\.\PhysicalDrive" + str(90 + member["slot"]), can_pool=False)
            return copy.deepcopy(self.current[str(member["slot"])])
        self.runner.capture_attachment = capture
        prove = self.runner.prove_images
        def prove_current(members, expected):
            prove(members, expected)
            for slot in members:
                if slot in self.current and expected[slot] != self.current[slot]:
                    raise ProductionError("Stale native attachment addresses")
        self.runner.prove_images = prove_current
        snapshot = self.runner.snapshot
        def snapshot_current(plan, data):
            if self.current and data["member_proof"] != self.current:
                raise ProductionError("Snapshot used stale attachment proof")
            return snapshot(plan, data)
        self.runner.snapshot = snapshot_current
        def staging_pool(pool_id):
            pool = next((p for p in self.runner.environment()["pools"] if p["id"] == pool_id), None)
            if pool is None:
                return None
            rows = []
            for slot, current in self.current.items():
                rows.append(dict(id=current["physical_unique_id"], object_id=current["physical_object_id"],
                                 device_id=current["physical_device_id"], bus="File Backed Virtual", health="Healthy",
                                 operational=["OK"], size=self.members[slot]["logical_bytes"]))
            return dict(id=pool_id, name=pool["name"], health="Healthy", operational=["OK"], read_only=False,
                        primordial=False, subsystem_ids=[self.source["authorized"]["subsystem_id"]],
                        members=rows, virtual_ids=pool["virtual_ids"])
        self.runner.staging_pool = staging_pool

    def confirmation(self):
        review = self.service.review_reattachment()
        return AttachmentConfirmation(review, review.phrase)

    def test_review_is_readonly_and_lists_original_pool_and_files(self):
        state, receipts = self.service.store.path.read_bytes(), self.journal.path.read_bytes()
        calls = list(self.runner.mutations)
        c = self.confirmation()
        self.assertIn("Reattach ONLY", c.review.describe())
        self.assertIn(self.source["identities"]["pool_id"], c.review.describe())
        for m in self.members.values():
            self.assertIn(m["path"], c.review.describe())
        self.assertEqual((state, receipts, calls), (self.service.store.path.read_bytes(), self.journal.path.read_bytes(), self.runner.mutations))

    def test_confirmed_recovery_attaches_only_and_keeps_deployment_history_unchanged(self):
        state = self.service.store.path.read_bytes()
        before = copy.deepcopy(self.journal.load()["operations"])
        calls = list(self.runner.mutations)
        result = self.service.reattach_members(self.confirmation())
        self.assertEqual(result["status"], "ATTACHMENTS VERIFIED")
        self.assertEqual(self.runner.mutations[len(calls):], [f"ATTACH_SLOT_{i}" for i in range(1, 5)])
        self.assertEqual(self.service.store.path.read_bytes(), state)
        for identifier, old in before.items():
            self.assertEqual(self.journal.load()["operations"][identifier], old)
        self.assertEqual(len(self.journal.summary()["pending"]), 2)
        self.assertEqual(result["member_proof"], self.current)

    def test_48_gib_plan_binds_recovered_addresses_and_separate_confirmation(self):
        recovered = self.service.reattach_members(self.confirmation())
        c = self.fixture.confirmation()
        binding = c.review.payload["revision"]["attachment"]
        self.assertEqual(binding["operation_id"], recovered["operation_id"])
        self.assertEqual(binding["member_proof"], self.current)
        result = self.service.revise_deployment(c)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(self.journal.summary()["status"], "CLEAR")
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")

    def test_wrong_phrase_cannot_attach(self):
        c = self.confirmation()
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.reattach_members(replace(c, phrase="REVISE STORAGE MIRROR"))
        self.assertEqual(self.runner.mutations, calls)

    def test_known_pool_can_reappear_after_first_verified_attachment(self):
        def environment():
            members = [m["virtual_identity"]["physical_unique_id"] for m in self.members.values()
                       if m["path"] in self.runner.native.attached]
            return dict(subsystem_id=self.source["authorized"]["subsystem_id"], pools=[
                dict(id=self.source["identities"]["pool_id"], name=self.source["authorized"]["pool_name"],
                     member_ids=members, virtual_ids=[])] if members else [])
        self.runner.environment = environment
        result = self.service.reattach_members(self.confirmation())
        self.assertEqual(result["status"], "ATTACHMENTS VERIFIED")
        self.assertEqual(len(self.runner.native.attached), 4)

    def test_pool_disappearing_after_discovery_stops_before_next_member(self):
        def environment():
            members = [m["virtual_identity"]["physical_unique_id"] for m in self.members.values()
                       if m["path"] in self.runner.native.attached]
            return dict(subsystem_id=self.source["authorized"]["subsystem_id"], pools=[
                dict(id=self.source["identities"]["pool_id"], name=self.source["authorized"]["pool_name"],
                     member_ids=members, virtual_ids=[])] if len(members) == 1 else [])
        self.runner.environment = environment
        with self.assertRaisesRegex(ProductionError, "pool disappeared"):
            self.service.reattach_members(self.confirmation())
        self.assertEqual(len(self.runner.native.attached), 2)

    def test_unowned_existing_attachment_blocks_review(self):
        self.runner.native.attached.add(self.members["1"]["path"])
        with self.assertRaises(ProductionError):
            self.service.review_reattachment()

    def test_changed_file_after_confirmation_blocks_before_attach(self):
        c = self.confirmation()
        calls = list(self.runner.mutations)
        with patch.object(self.runner, "assert_owned", side_effect=ProductionError("File changed")), self.assertRaises(ProductionError):
            self.service.reattach_members(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_changed_state_or_active_jobs_block_before_attach(self):
        c = self.confirmation()
        self.runner.no_storage_jobs = lambda: False
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.reattach_members(c)
        self.assertEqual(self.runner.mutations, calls)
        self.runner.no_storage_jobs = lambda: True
        data = self.service.store.load()
        self.service.store.save(data)
        with self.assertRaises(ProductionError):
            self.service.reattach_members(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_partial_attachment_failure_retains_everything_and_blocks_retry(self):
        c = self.confirmation()
        self.runner.fault = "ATTACH_SLOT_2"
        state = self.service.store.path.read_bytes()
        with self.assertRaises(RuntimeError):
            self.service.reattach_members(c)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(len(self.runner.native.attached), 2)
        self.assertEqual(len(self.journal.summary()["pending"]), 3)
        with self.assertRaises(ProductionError):
            self.service.review_reattachment()

    def test_changed_recovery_receipt_blocks_48_gib_review(self):
        result = self.service.reattach_members(self.confirmation())
        data = self.journal.load()
        data["operations"][result["operation_id"]]["postcondition"]["member_proof"]["1"]["physical_unique_id"] = "foreign"
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(ProductionError):
            self.service.review_revision()

    def test_terminal_receipt_failure_keeps_recovery_unresolved(self):
        c = self.confirmation()
        save = Receipt.save
        def fail(receipt):
            if receipt.record["operation_type"] == "StorageDeploymentService.reattach_members" and receipt.record["status"] == "SUCCEEDED":
                raise OSError("Receipt failure")
            return save(receipt)
        with patch.object(Receipt, "save", fail), self.assertRaises(OSError):
            self.service.reattach_members(c)
        self.assertEqual(len(self.journal.summary()["pending"]), 3)
        with self.assertRaises(ProductionError):
            self.service.review_revision()

    def test_foreign_pool_or_storage_topology_change_cannot_attach(self):
        c = self.confirmation()
        calls = list(self.runner.mutations)
        self.runner.environment = lambda: dict(subsystem_id=self.source["authorized"]["subsystem_id"], pools=[
            dict(id="foreign", name="unrelated", member_ids=[], virtual_ids=[])])
        with self.assertRaises(ProductionError):
            self.service.reattach_members(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_boot_change_blocks_attachment(self):
        c = self.confirmation()
        calls = list(self.runner.mutations)
        with patch.object(self.runner, "boot_time", return_value="2100-01-01T00:00:00+00:00"), self.assertRaises(ProductionError):
            self.service.reattach_members(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_unexpected_mirror_prevents_attachment_success_receipt(self):
        c = self.confirmation()
        environment = self.runner.environment
        def changed():
            value = environment()
            if value["pools"]:
                value["pools"][0]["virtual_ids"] = ["unexpected-mirror"]
            return value
        self.runner.environment = changed
        with self.assertRaises(ProductionError):
            self.service.reattach_members(c)
        self.assertEqual(len(self.journal.summary()["pending"]), 3)

    def test_changed_terminal_source_status_cannot_remove_authorization_binding(self):
        recovered = self.service.reattach_members(self.confirmation())
        c = self.fixture.confirmation()
        source = c.review.payload["revision"]
        data = self.journal.load()
        data["operations"][self.source["operation_id"]]["status"] = "ABORTED"
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(ProductionError):
            self.service._pending(source)
        self.assertEqual(recovered["status"], "ATTACHMENTS VERIFIED")

    def test_unresolved_temporary_cleanup_blocks_attachment_review(self):
        domain = self.fixture.fixture.fixture.domain
        ProbeCleanupGate(self.service.preparation.store).begin(domain.devices[0])
        calls = list(self.runner.mutations)
        with self.assertRaises(ProbeCleanupBlocked):
            self.service.review_reattachment()
        self.assertEqual(self.runner.mutations, calls)

    def test_duplicate_provider_object_addresses_never_report_verified(self):
        c = self.confirmation()
        capture = self.runner.capture_attachment
        def duplicate(member, previous):
            value = capture(member, previous)
            value["physical_object_id"] = "duplicate-object"
            self.current[str(member["slot"])] = copy.deepcopy(value)
            return value
        self.runner.capture_attachment = duplicate
        with self.assertRaises(ProductionError):
            self.service.reattach_members(c)
        self.assertEqual(len(self.journal.summary()["pending"]), 3)

    def test_removed_recovery_receipt_after_revision_success_revokes_complete(self):
        recovered = self.service.reattach_members(self.confirmation())
        self.service.revise_deployment(self.fixture.confirmation())
        data = self.journal.load()
        data["operations"].pop(recovered["operation_id"])
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_extra_ancestor_in_confirmation_cannot_expand_allowed_pending_history(self):
        self.service.reattach_members(self.confirmation())
        c = self.fixture.confirmation()
        p = c.review.payload
        p["revision"]["unreviewed_history"] = []
        review = type(c.review)(json.dumps(p))
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.revise_deployment(type(c)(review, review.phrase))
        self.assertEqual(self.runner.mutations, calls)
