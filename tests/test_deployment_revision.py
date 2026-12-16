"""Fresh human authorization after a recorded rejected mirror command."""
import copy
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_deployment_continuation as continuation
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.storage_deployment import DeploymentConfirmation, DeploymentError


class RevisedMirrorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = continuation.DeploymentContinuationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service, self.runner = self.fixture.service, self.fixture.runner
        self.journal = self.fixture.receipts
        c = self.fixture.confirmation()
        def reject(stage, plan, state):
            self.runner.mutations.append(stage)
            raise ProductionError("Windows storage mutation failed: New-VirtualDisk : Not Supported")
        with patch.object(self.runner, "mutate", side_effect=reject), self.assertRaises(ProductionError):
            self.service.continue_deployment(c)
        self.original = self.service.store.load()["deployment"]
        self.old_operations = copy.deepcopy(self.journal.load()["operations"])
        self.runner.no_storage_jobs = lambda: True
        snapshot = self.runner.snapshot
        self.capacity_max = 48 * 1024**3
        self.runner.snapshot = lambda plan, data: dict(snapshot(plan, data), mirror_capacity=dict(
            requested=plan["size"], maximum=self.capacity_max, minimum=2 * 1024**3,
            divisor=2 * 1024**3, supported=plan["size"] <= self.capacity_max))

    def confirmation(self):
        review = self.service.review_revision()
        return DeploymentConfirmation(review, review.phrase)

    def test_readonly_review_binds_two_receipts_and_exact_new_size(self):
        before = (self.service.store.path.read_bytes(), self.journal.path.read_bytes(), list(self.runner.mutations))
        c = self.confirmation()
        self.assertEqual(c.review.payload["size"], 48 * 1024**3)
        self.assertIn("TO 48 GIB", c.phrase)
        self.assertEqual(len(c.review.payload["revision"]["ancestors"]), 1)
        self.assertEqual(before, (self.service.store.path.read_bytes(), self.journal.path.read_bytes(), self.runner.mutations))

    def test_confirmed_revision_reuses_remaining_stages_and_resolves_unchanged_history(self):
        calls = list(self.runner.mutations)
        result = self.service.revise_deployment(self.confirmation())
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["authorized"]["size"], 48 * 1024**3)
        self.assertEqual(result["previous_deployment"], self.original)
        self.assertEqual(self.runner.mutations[len(calls):], [
            "MIRROR_CREATED", "DISK_INITIALIZED", "PARTITION_CREATED", "FORMAT_COMPLETED", "IO_VERIFIED"])
        summary = self.journal.summary()
        self.assertEqual(summary["status"], "CLEAR")
        for identifier, record in self.old_operations.items():
            self.assertEqual(summary["operations"][identifier], record)
        for identifier in (self.original["operation_id"], self.original["previous_deployment"]["operation_id"]):
            self.assertEqual(summary["resolved_operations"][identifier], result["operation_id"])
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")

    def test_old_confirmation_cannot_authorize_new_size(self):
        c = self.confirmation()
        calls = list(self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.revise_deployment(replace(c, phrase=c.phrase.replace("REVISE", "CONTINUE")))
        self.assertEqual(self.runner.mutations, calls)

    def test_capacity_change_after_review_aborts_before_write(self):
        c = self.confirmation()
        self.capacity_max = 46 * 1024**3
        calls = list(self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.revise_deployment(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_active_jobs_and_unexpected_mirror_block_review(self):
        self.runner.no_storage_jobs = lambda: False
        with self.assertRaises(DeploymentError):
            self.service.review_revision()
        self.runner.no_storage_jobs = lambda: True
        self.runner.stage = "MIRROR_CREATED"
        with self.assertRaises(DeploymentError):
            self.service.review_revision()

    def test_state_revision_change_after_review_blocks_write(self):
        c = self.confirmation()
        data = self.service.store.load()
        self.service.store.save(data)
        calls = list(self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.revise_deployment(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_tampered_source_history_blocks_review(self):
        data = self.journal.load()
        root = self.original["previous_deployment"]["operation_id"]
        data["operations"][root]["exception"] = "changed"
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(DeploymentError):
            self.service.review_revision()

    def test_failed_revision_stays_unresolved_without_retry(self):
        c = self.confirmation()
        self.runner.fault = "MIRROR_CREATED"
        with self.assertRaises(RuntimeError):
            self.service.revise_deployment(c)
        self.assertEqual(len(self.journal.summary()["pending"]), 3)
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")
        with self.assertRaises(DeploymentError):
            self.service.review_revision()

    def test_removed_history_after_success_revokes_complete(self):
        self.service.revise_deployment(self.confirmation())
        data = self.journal.load()
        data["operations"].pop(self.original["operation_id"])
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_restored_old_deployment_cannot_replay_revision(self):
        self.service.revise_deployment(self.confirmation())
        data = self.service.store.load()
        data["deployment"] = self.original
        self.service.store.save(data)
        with self.assertRaises(DeploymentError):
            self.service.review_revision()

    def test_terminal_receipt_failure_never_resolves_history(self):
        c = self.confirmation()
        save = Receipt.save
        def fail(receipt):
            if receipt.record["operation_type"] == "StorageDeploymentService.revise_deployment" and receipt.record["status"] == "SUCCEEDED":
                raise OSError("Injected terminal receipt failure")
            return save(receipt)
        with patch.object(Receipt, "save", fail), self.assertRaises(OSError):
            self.service.revise_deployment(c)
        self.assertEqual(len(self.journal.summary()["pending"]), 3)
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_boot_change_after_review_blocks_dispatch(self):
        c = self.confirmation()
        calls = list(self.runner.mutations)
        with patch.object(self.runner, "boot_time", return_value="2100-01-01T00:00:00+00:00"), self.assertRaises(DeploymentError):
            self.service.revise_deployment(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_changed_member_in_reviewed_plan_cannot_dispatch(self):
        c = self.confirmation()
        plan = c.review.payload
        plan["members"]["1"]["path"] = "unrelated.vhdx"
        bad = type(c.review)(json.dumps(plan))
        calls = list(self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.revise_deployment(DeploymentConfirmation(bad, bad.phrase))
        self.assertEqual(self.runner.mutations, calls)

    def test_valid_free_space_change_between_io_and_final_does_not_corrupt_receipt(self):
        snapshot = self.runner.snapshot
        counter = 0
        def changed(plan, data):
            nonlocal counter
            observed = snapshot(plan, data)
            if observed.get("volume") and observed["volume"]["filesystem"] == "NTFS":
                counter += 1
                observed["volume"]["free"] -= counter * 4096
            return observed
        self.runner.snapshot = changed
        self.service.revise_deployment(self.confirmation())
        self.assertEqual(self.journal.summary()["status"], "CLEAR")
