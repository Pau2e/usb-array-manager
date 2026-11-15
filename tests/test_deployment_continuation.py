import copy
import json
import unittest
import uuid
from dataclasses import replace
from unittest.mock import patch

import test_storage_deployment as deployment
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.storage_deployment import DeploymentConfirmation, DeploymentError
from usb_array_manager.services.production_vhdx import digest


def stop_after_verified_pool(service):
    original = service._revalidate
    def revalidate(plan, runner, **kwargs):
        data = service.store.load()["deployment"]
        if data and data["stage"] == "POOL_CREATED":
            raise RuntimeError("Simulated original ownership reader failure after verified pool")
        return original(plan, runner, **kwargs)
    review = service.review()
    with patch.object(service, "_revalidate", side_effect=revalidate):
        try:
            service.deploy(DeploymentConfirmation(review, review.phrase))
        except RuntimeError:
            pass
        else:
            raise AssertionError("Expected an interrupted original deployment")


class DeploymentContinuationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deployment.StorageDeploymentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service
        self.runner = self.fixture.runner
        stop_after_verified_pool(self.service)
        self.original = self.service.store.load()["deployment"]
        self.source_id = self.original["operation_id"]
        self.receipts = self.fixture.journal

    def confirmation(self):
        review = self.service.review_continuation()
        return DeploymentConfirmation(review, review.phrase)

    def test_extra_ancestor_cannot_authorize_an_unrelated_pending_operation(self):
        c = self.confirmation()
        data = self.receipts.load()
        foreign = copy.deepcopy(data["operations"][self.source_id])
        foreign["operation_id"] = uuid.uuid4().hex
        foreign["operation_type"] = "ProductionVhdxService.create"
        data["operations"][foreign["operation_id"]] = foreign
        StateFile(self.receipts.path).commit(data)
        plan = c.review.payload
        plan["continuation"]["ancestors"] = [dict(operation_id=foreign["operation_id"], receipt_digest=digest(foreign))]
        review = type(c.review)(json.dumps(plan))
        calls = list(self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.continue_deployment(DeploymentConfirmation(review, review.phrase))
        self.assertEqual(self.runner.mutations, calls)

    def test_readonly_review_preserves_state_receipts_and_existing_objects(self):
        state = self.service.store.path.read_bytes()
        receipts = self.receipts.path.read_bytes()
        calls = list(self.runner.mutations)
        review = self.service.review_continuation()
        self.assertTrue(review.phrase.startswith("CONTINUE STORAGE MIRROR "))
        self.assertIn("Existing verified pool", review.describe())
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(self.receipts.path.read_bytes(), receipts)
        self.assertEqual(self.runner.mutations, calls)

    def test_confirmed_continuation_creates_only_remaining_stages_and_links_history(self):
        old_receipt = copy.deepcopy(self.receipts.load()["operations"][self.source_id])
        calls = list(self.runner.mutations)
        # Pooled members are expected to be ineligible for a new pool.
        self.fixture.domain.runner.mutate_rows = lambda rows: [dict(r, can_pool=False) for r in rows]
        result = self.service.continue_deployment(self.confirmation())
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(self.runner.mutations[len(calls):], [
            "MIRROR_CREATED", "DISK_INITIALIZED", "PARTITION_CREATED", "FORMAT_COMPLETED", "IO_VERIFIED",
        ])
        self.assertEqual(result["previous_deployment"], self.original)
        self.assertEqual(result["continued_from"]["operation_id"], self.source_id)
        summary = self.receipts.summary()
        self.assertEqual(summary["status"], "CLEAR")
        self.assertEqual(summary["operations"][self.source_id], old_receipt)
        self.assertEqual(summary["resolved_operations"][self.source_id], result["operation_id"])
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")
        receipt = summary["operations"][result["operation_id"]]
        self.assertEqual(receipt["operation_type"], "StorageDeploymentService.continue_deployment")
        self.assertEqual(len(receipt["steps"]), 5)

    def test_original_deploy_phrase_cannot_authorize_continuation(self):
        c = self.confirmation()
        calls = list(self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.continue_deployment(replace(c, phrase=c.phrase.replace("CONTINUE", "DEPLOY")))
        self.assertEqual(self.runner.mutations, calls)

    def test_state_revision_change_after_review_blocks_before_remaining_writes(self):
        c = self.confirmation()
        data = self.service.store.load()
        self.service.store.save(data)
        calls = list(self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.continue_deployment(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_unexpected_mirror_after_review_blocks_continuation(self):
        c = self.confirmation()
        def changed(snapshot):
            snapshot["pool"]["virtual_ids"] = ["unexpected-existing-mirror"]
            return snapshot
        self.runner.change = changed
        calls = list(self.runner.mutations)
        with self.assertRaises(DeploymentError):
            self.service.continue_deployment(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_missing_owned_attachment_blocks_review(self):
        self.fixture.domain.runner.attached.clear()
        with self.assertRaises(DeploymentError):
            self.service.review_continuation()

    def test_original_receipt_must_prove_the_same_pool(self):
        data = self.receipts.load()
        data["operations"][self.source_id]["steps"][-1]["result"]["command_result"]["pool_id"] = "foreign-pool"
        StateFile(self.receipts.path).commit(data)
        with self.assertRaises(DeploymentError):
            self.service.review_continuation()

    def test_other_pending_operation_is_never_ignored(self):
        data = self.receipts.load()
        other = copy.deepcopy(data["operations"][self.source_id])
        other["operation_id"] = uuid.uuid4().hex
        data["operations"][other["operation_id"]] = other
        StateFile(self.receipts.path).commit(data)
        with self.assertRaises(DeploymentError):
            self.service.review_continuation()

    def test_reboot_after_review_blocks_continuation(self):
        c = self.confirmation()
        calls = list(self.runner.mutations)
        with patch.object(self.runner, "boot_time", return_value="2100-01-01T00:00:00+00:00"):
            with self.assertRaises(DeploymentError):
                self.service.continue_deployment(c)
        self.assertEqual(self.runner.mutations, calls)

    def test_failure_retains_both_unresolved_receipts_and_cannot_retry_unknown_mirror(self):
        c = self.confirmation()
        self.runner.fault = "MIRROR_CREATED"
        with self.assertRaises(RuntimeError):
            self.service.continue_deployment(c)
        d = self.service.store.load()["deployment"]
        self.assertEqual(d["status"], "RECOVERY REQUIRED")
        self.assertEqual(d["pending_stage"], "MIRROR_CREATED")
        self.assertEqual(len(self.receipts.summary()["pending"]), 2)
        with self.assertRaises(DeploymentError):
            self.service.review_continuation()
        self.assertEqual(self.runner.mutations.count("POOL_CREATED"), 1)

    def test_history_tampering_cannot_resolve_an_old_pending_receipt(self):
        self.service.continue_deployment(self.confirmation())
        data = self.receipts.load()
        data["operations"][self.source_id]["exception"] = "Changed historical evidence"
        StateFile(self.receipts.path).commit(data)
        self.assertEqual(self.receipts.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")
        data = self.receipts.load()
        data["operations"].pop(self.source_id)
        StateFile(self.receipts.path).commit(data)
        self.assertEqual(self.receipts.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_indeterminate_pool_creation_is_ineligible_for_continuation(self):
        data = self.service.store.load()
        data["deployment"]["stage"] = "ATTACHED"
        data["deployment"]["pending_stage"] = "POOL_CREATED"
        self.service.store.save(data)
        with self.assertRaises(DeploymentError):
            self.service.review_continuation()

    def test_failed_terminal_receipt_keeps_both_operations_unresolved(self):
        c = self.confirmation()
        save = Receipt.save
        def fail_terminal(receipt):
            if (receipt.record["operation_type"] == "StorageDeploymentService.continue_deployment"
                    and receipt.record["status"] == "SUCCEEDED"):
                raise OSError("Simulated terminal receipt failure")
            return save(receipt)
        with patch.object(Receipt, "save", fail_terminal), self.assertRaises(OSError):
            self.service.continue_deployment(c)
        self.assertEqual(self.receipts.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_restoring_old_state_cannot_replay_a_completed_continuation(self):
        self.service.continue_deployment(self.confirmation())
        data = self.service.store.load()
        data["deployment"] = copy.deepcopy(self.original)
        self.service.store.save(data)
        calls = list(self.runner.mutations)
        with self.assertRaisesRegex(DeploymentError, "continuation command already exists"):
            self.service.review_continuation()
        self.assertEqual(self.runner.mutations, calls)
