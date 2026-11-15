"""Human-confirmed continuation of an exact verified attachment prefix only."""
import copy
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_deployment_attachments as attachments
from usb_array_manager.services.deployment_attachment_resume import AttachmentResumeConfirmation
from usb_array_manager.services.deployment_attachments import AttachmentRecovery
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile


TOPOLOGY_FAILURE = "Unexpected pool presence, membership or virtual disk during reattachment."
ATTACH_OPERATION = "StorageDeploymentService.reattach_members"
RESUME_OPERATION = "StorageDeploymentService.resume_attachments"


class AttachmentResumeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = attachments.AttachmentRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service
        self.runner = self.fixture.runner
        self.journal = self.fixture.journal
        self.members = self.fixture.members
        original_check = AttachmentRecovery._check

        def stop_after_verified_first(recovery, plan, runner, proof):
            if set(proof) == {"1"}:
                raise ProductionError(TOPOLOGY_FAILURE)
            return original_check(recovery, plan, runner, proof)

        confirmation = self.fixture.confirmation()
        with patch.object(AttachmentRecovery, "_check", stop_after_verified_first):
            with self.assertRaisesRegex(ProductionError, "Unexpected pool presence"):
                self.service.reattach_members(confirmation)
        records = self.journal.load()["operations"]
        self.original = next(record for record in records.values()
                             if record["operation_type"] == ATTACH_OPERATION)
        self.original_id = self.original["operation_id"]
        self.assertEqual(self.original["status"], "NEEDS_REVIEW")
        self.assertEqual([step["command"] for step in self.original["steps"]], ["REATTACH_SLOT_1"])
        self.assertEqual(self.original["steps"][0]["result"]["status"], "VERIFIED")
        self.assertEqual(self.runner.native.attached, {self.members["1"]["path"]})

    def confirmation(self):
        review = self.service.review_attachment_resume()
        return AttachmentResumeConfirmation(review, review.phrase)

    def change_original(self, change):
        data = self.journal.load()
        change(data["operations"][self.original_id])
        StateFile(self.journal.path).commit(data)

    def assert_resume_blocked_before_attachment(self, confirmation):
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.resume_attachments(confirmation)
        self.assertEqual(self.runner.mutations, calls)

    def finish_revision(self):
        recovered = self.service.resume_attachments(self.confirmation())
        result = self.service.revise_deployment(self.fixture.fixture.confirmation())
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(self.journal.summary()["status"], "CLEAR")
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")
        return recovered, result

    def test_review_is_readonly_and_requires_a_distinct_phrase(self):
        before = (self.service.store.path.read_bytes(), self.journal.path.read_bytes(),
                  list(self.runner.mutations))
        confirmation = self.confirmation()
        deployment_id = self.fixture.source["authorized"]["deployment_id"]
        self.assertEqual(confirmation.phrase,
                         "CONTINUE OWNED ATTACHMENTS " + deployment_id[:8].upper())
        description = confirmation.review.describe()
        self.assertIn(self.original_id, description)
        for member in self.members.values():
            self.assertIn(member["path"], description)
        self.assertEqual(before, (self.service.store.path.read_bytes(), self.journal.path.read_bytes(),
                                  self.runner.mutations))

    def test_resume_attaches_only_remaining_slots_and_final_revision_resolves_history(self):
        state = self.service.store.path.read_bytes()
        before = copy.deepcopy(self.journal.load()["operations"])
        calls = list(self.runner.mutations)
        result = self.service.resume_attachments(self.confirmation())
        self.assertEqual(result["status"], "ATTACHMENTS VERIFIED")
        self.assertEqual(result["member_proof"], self.fixture.current)
        self.assertEqual(self.runner.mutations[len(calls):],
                         ["ATTACH_SLOT_2", "ATTACH_SLOT_3", "ATTACH_SLOT_4"])
        self.assertEqual(self.service.store.path.read_bytes(), state)
        operations = self.journal.load()["operations"]
        for identifier, old in before.items():
            self.assertEqual(operations[identifier], old)
        receipt = operations[result["operation_id"]]
        self.assertEqual(receipt["operation_type"], RESUME_OPERATION)
        self.assertEqual([step["command"] for step in receipt["steps"]],
                         ["REATTACH_SLOT_2", "REATTACH_SLOT_3", "REATTACH_SLOT_4"])
        self.assertTrue(all(step["result"]["status"] == "VERIFIED" for step in receipt["steps"]))
        pending = {record["operation_id"] for record in self.journal.summary()["pending"]}
        self.assertIn(self.original_id, pending)
        review = self.fixture.fixture.confirmation()
        self.assertEqual(review.review.payload["revision"]["attachment"]["operation_id"], result["operation_id"])
        finished = self.service.revise_deployment(review)
        self.assertEqual(finished["status"], "COMPLETE")
        self.assertEqual(self.journal.summary()["status"], "CLEAR")
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")
        self.assertEqual(self.journal.load()["operations"][self.original_id], self.original)

    def test_wrong_phrase_cannot_attach(self):
        confirmation = self.confirmation()
        self.assert_resume_blocked_before_attachment(replace(
            confirmation, phrase="REATTACH OWNED MEMBERS " +
            self.fixture.source["authorized"]["deployment_id"][:8].upper()))

    def test_changed_prefix_object_identity_blocks_before_attachment(self):
        confirmation = self.confirmation()
        self.fixture.current["1"]["physical_object_id"] = "foreign-provider-object"
        self.assert_resume_blocked_before_attachment(confirmation)

    def test_changed_prefix_file_ownership_blocks_before_attachment(self):
        confirmation = self.confirmation()
        with patch.object(self.runner, "assert_owned", side_effect=ProductionError("File changed")):
            self.assert_resume_blocked_before_attachment(confirmation)

    def test_changed_boot_history_and_state_block_before_attachment(self):
        confirmation = self.confirmation()
        with self.subTest(change="boot"):
            with patch.object(self.runner, "boot_time", return_value="2100-01-01T00:00:00+00:00"):
                self.assert_resume_blocked_before_attachment(confirmation)
        with self.subTest(change="source receipt"):
            data = self.journal.load()
            data["operations"][self.original_id]["traceback"] += "\nChanged history"
            StateFile(self.journal.path).commit(data)
            self.assert_resume_blocked_before_attachment(confirmation)
            data = self.journal.load()
            data["operations"][self.original_id] = copy.deepcopy(self.original)
            StateFile(self.journal.path).commit(data)
        with self.subTest(change="deployment state"):
            self.service.store.save(self.service.store.load())
            self.assert_resume_blocked_before_attachment(confirmation)

    def test_extra_attachment_and_missing_verified_attachment_block(self):
        confirmation = self.confirmation()
        with self.subTest(change="extra attachment"):
            self.runner.native.attached.add(self.members["2"]["path"])
            self.assert_resume_blocked_before_attachment(confirmation)
            self.runner.native.attached.remove(self.members["2"]["path"])
        with self.subTest(change="missing verified attachment"):
            self.runner.native.attached.remove(self.members["1"]["path"])
            self.assert_resume_blocked_before_attachment(confirmation)

    def test_source_unverified_result_or_later_intent_cannot_be_resumed(self):
        for change in ("unverified result", "later intent"):
            with self.subTest(change=change):
                data = self.journal.load()
                record = copy.deepcopy(self.original)
                if change == "unverified result":
                    record["steps"][0]["result"] = None
                else:
                    intent = copy.deepcopy(record["steps"][0])
                    intent["command"] = "REATTACH_SLOT_2"
                    intent["result"] = None
                    record["steps"].append(intent)
                data["operations"][self.original_id] = record
                StateFile(self.journal.path).commit(data)
                calls = list(self.runner.mutations)
                with self.assertRaises(ProductionError):
                    self.service.review_attachment_resume()
                self.assertEqual(self.runner.mutations, calls)

    def test_different_source_failure_or_changed_authorization_is_rejected(self):
        for change in ("failure", "authorization"):
            with self.subTest(change=change):
                data = self.journal.load()
                record = copy.deepcopy(self.original)
                if change == "failure":
                    record["exception"] = "Native attach completion was unproven"
                else:
                    record["authorized_identity_snapshot"]["phrase"] = "UNREVIEWED ATTACHMENTS"
                data["operations"][self.original_id] = record
                StateFile(self.journal.path).commit(data)
                calls = list(self.runner.mutations)
                with self.assertRaises(ProductionError):
                    self.service.review_attachment_resume()
                self.assertEqual(self.runner.mutations, calls)

    def test_failed_resume_retains_uncertain_attachment_and_blocks_another_resume(self):
        confirmation = self.confirmation()
        self.runner.fault = "ATTACH_SLOT_2"
        calls = list(self.runner.mutations)
        with self.assertRaises(RuntimeError):
            self.service.resume_attachments(confirmation)
        self.assertEqual(self.runner.mutations[len(calls):], ["ATTACH_SLOT_2"])
        self.assertEqual(self.runner.native.attached,
                         {self.members[slot]["path"] for slot in ("1", "2")})
        self.assertEqual(self.journal.load()["operations"][self.original_id], self.original)
        failed = [record for record in self.journal.load()["operations"].values()
                  if record["operation_type"] == RESUME_OPERATION]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["status"], "NEEDS_REVIEW")
        self.assertIsNone(failed[0]["steps"][0]["result"])
        with self.assertRaises(ProductionError):
            self.service.review_attachment_resume()
        self.assert_resume_blocked_before_attachment(confirmation)

    def test_removing_original_prefix_receipt_revokes_final_completion(self):
        self.finish_revision()
        data = self.journal.load()
        data["operations"].pop(self.original_id)
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_removing_resume_receipt_revokes_final_completion(self):
        recovered, _ = self.finish_revision()
        data = self.journal.load()
        data["operations"].pop(recovered["operation_id"])
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")
