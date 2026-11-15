"""Fresh authorization finishes only an exactly verified existing RAW mirror."""
import copy
import json
import unittest
import uuid
from dataclasses import replace
from unittest.mock import patch

import test_deployment_revision as revision
from usb_array_manager.services.deployment_log_recovery import LogRecoveryStore
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.storage_deployment import DeploymentConfirmation


OPERATION = "StorageDeploymentService.finalize_deployment"
REMAINING = ["DISK_INITIALIZED", "PARTITION_CREATED", "FORMAT_COMPLETED", "IO_VERIFIED"]


def stop_after_verified_mirror(case):
    """The native command succeeded; the following boundary's jobs gate stopped it."""
    case.runner.no_storage_jobs = lambda: case.runner.stage != "MIRROR_CREATED"
    confirmation = case.confirmation()
    with case.assertRaisesRegex(ProductionError, "Active or unknown storage jobs"):
        case.service.revise_deployment(confirmation)
    case.runner.no_storage_jobs = lambda: True


class DeploymentFinalizationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = revision.RevisedMirrorTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        stop_after_verified_mirror(self.fixture)
        self.service, self.runner, self.journal = (
            self.fixture.service, self.fixture.runner, self.fixture.journal)
        self.original = copy.deepcopy(self.service.store.load()["deployment"])
        self.source_id = self.original["operation_id"]
        self.history = copy.deepcopy(self.journal.load()["operations"])
        self.marker = LogRecoveryStore(self.service.preparation.store.path.parent)
        self.assertEqual(self.original["stage"], "MIRROR_CREATED")
        self.assertIsNone(self.original["pending_stage"])
        source = self.history[self.source_id]
        self.assertEqual(source["status"], "NEEDS_REVIEW")
        self.assertEqual([s["command"] for s in source["steps"]], ["MIRROR_CREATED"])
        self.assertEqual(source["steps"][0]["result"]["status"], "VERIFIED")

    def confirmation(self):
        review = self.service.review_finalization()
        return DeploymentConfirmation(review, review.phrase)

    def assert_no_dispatch(self, confirmation):
        before = list(self.runner.mutations)
        with self.assertRaises((ProductionError, OSError)):
            self.service.finalize_deployment(confirmation)
        self.assertEqual(self.runner.mutations, before)

    def test_readonly_review_has_distinct_phrase_and_binds_current_evidence(self):
        before = (self.service.store.path.read_bytes(), self.journal.path.read_bytes(),
                  self.marker.path.read_bytes() if self.marker.path.exists() else None,
                  list(self.runner.mutations))
        confirmation = self.confirmation()
        plan = confirmation.review.payload
        self.assertEqual(confirmation.phrase,
                         "FINISH STORAGE MIRROR " + plan["deployment_id"][:8].upper())
        self.assertNotIn("revision", plan)
        self.assertNotIn("continuation", plan)
        self.assertEqual(plan["size"], 48 * 1024**3)
        binding = plan["finalization"]
        self.assertEqual(binding["operation_id"], self.source_id)
        self.assertEqual(binding["state_revision"], self.service.store.load()["_state_revision"])
        self.assertEqual(binding["boot_time"], self.runner.boot_time())
        self.assertTrue(binding["observed_digest"])
        self.assertTrue(binding["code_hashes"])
        self.assertEqual(before, (self.service.store.path.read_bytes(), self.journal.path.read_bytes(),
                                 self.marker.path.read_bytes() if self.marker.path.exists() else None,
                                 self.runner.mutations))

    def test_confirmed_finish_journals_only_remaining_stages_and_resolves_history(self):
        calls = list(self.runner.mutations)
        result = self.service.finalize_deployment(self.confirmation())
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["stage"], "FINAL_VERIFIED")
        self.assertIs(result["io_verified"], True)
        self.assertEqual(result["previous_deployment"], self.original)
        self.assertEqual(result["finalized_from"]["operation_id"], self.source_id)
        self.assertEqual(self.runner.mutations[len(calls):], REMAINING)
        self.assertEqual(result["identities"]["pool_id"], self.original["identities"]["pool_id"])
        self.assertEqual(result["identities"]["mirror_id"], self.original["identities"]["mirror_id"])
        self.assertEqual(result["identities"]["disk_id"], self.original["identities"]["disk_id"])
        summary = self.journal.summary()
        self.assertEqual(summary["status"], "CLEAR")
        receipt = summary["operations"][result["operation_id"]]
        self.assertEqual(receipt["operation_type"], OPERATION)
        self.assertEqual([s["command"] for s in receipt["steps"]], REMAINING)
        self.assertTrue(all(s["result"]["status"] == "VERIFIED" for s in receipt["steps"]))
        for identifier, original in self.history.items():
            self.assertEqual(summary["operations"][identifier], original)
            if original["status"] == "NEEDS_REVIEW":
                self.assertEqual(summary["resolved_operations"][identifier], result["operation_id"])
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")

    def test_old_confirmation_and_wrong_phrase_cannot_authorize_finish(self):
        confirmation = self.confirmation()
        self.assert_no_dispatch(replace(confirmation,
            phrase=confirmation.phrase.replace("FINISH", "REVISE")))
        old_review = type(confirmation.review)(json.dumps(self.original["authorized"]))
        self.assert_no_dispatch(DeploymentConfirmation(old_review, old_review.phrase))

    def test_raw_source_validation_checks_stage_receipt_and_observed_associations(self):
        from usb_array_manager.services.deployment_finalization import mirror_finalization_source

        changes = {
            "pending native intent": lambda d, r: d.update(pending_stage="DISK_INITIALIZED"),
            "different stage": lambda d, r: d.update(stage="POOL_CREATED"),
            "missing disk identity": lambda d, r: d["identities"].pop("disk_id"),
            "unverified mirror command": lambda d, r: r["steps"][0].update(result=None),
            "extra old command": lambda d, r: r["steps"].append(copy.deepcopy(r["steps"][0])),
            "wrong native mirror result": lambda d, r: r["steps"][0]["result"]["command_result"].update(mirror_id="foreign"),
            "wrong pre-command identities": lambda d, r: r["steps"][0]["final_identity_proof"]["identities"].update(mirror_id="foreign"),
            "changed recovered proof": lambda d, r: r["steps"][0]["final_identity_proof"]["member_proof"]["1"].update(device_path="foreign"),
            "changed authorized phrase": lambda d, r: r["authorized_identity_snapshot"].update(phrase="DEPLOY STORAGE MIRROR"),
            "changed recovered deployment": lambda d, r: r["recovery_evidence"]["deployment"].update(exception="different error"),
            "wrong observed disk": lambda d, r: d["observed"]["disk"].update(id="foreign"),
        }
        for label, change in changes.items():
            with self.subTest(change=label):
                deployment, operations = copy.deepcopy(self.original), copy.deepcopy(self.history)
                change(deployment, operations[self.source_id])
                with self.assertRaises((ProductionError, OSError)):
                    mirror_finalization_source(deployment, operations, log_marker=None)

    def test_changed_historical_receipt_blocks_review(self):
        data = self.journal.load()
        root = self.original["previous_deployment"]["previous_deployment"]["operation_id"]
        data["operations"][root]["exception"] = "changed original history"
        StateFile(self.journal.path).commit(data)
        calls = list(self.runner.mutations)
        with self.assertRaises((ProductionError, OSError)):
            self.service.review_finalization()
        self.assertEqual(self.runner.mutations, calls)

    def test_source_receipt_change_after_review_blocks_dispatch(self):
        confirmation = self.confirmation()
        data = self.journal.load()
        data["operations"][self.source_id]["exception"] = "changed stopped revision"
        StateFile(self.journal.path).commit(data)
        self.assert_no_dispatch(confirmation)

    def test_state_revision_and_persistent_fingerprint_changes_block_dispatch(self):
        confirmation = self.confirmation()
        fingerprints = self.service._fingerprints()
        with patch.object(self.service, "_fingerprints", return_value=dict(fingerprints, plan="changed")):
            self.assert_no_dispatch(confirmation)
        data = self.service.store.load()
        self.service.store.save(data)
        self.assert_no_dispatch(confirmation)

    def test_source_code_change_after_review_blocks_dispatch(self):
        confirmation = self.confirmation()
        changed = dict(confirmation.review.payload["finalization"]["code_hashes"])
        changed[next(iter(changed))] = "0" * 64
        with patch("usb_array_manager.services.deployment_finalization.finalization_code_hashes", return_value=changed):
            self.assert_no_dispatch(confirmation)

    def test_boot_change_after_review_blocks_dispatch(self):
        confirmation = self.confirmation()
        with patch.object(self.runner, "boot_time", return_value="2100-01-01T00:00:00+00:00"):
            self.assert_no_dispatch(confirmation)

    def test_active_or_unknown_jobs_block_review_and_confirmed_dispatch(self):
        confirmation = self.confirmation()
        for value in (False, None):
            with self.subTest(jobs_clear=value), patch.object(self.runner, "no_storage_jobs", return_value=value):
                calls = list(self.runner.mutations)
                with self.assertRaises(ProductionError):
                    self.service.review_finalization()
                self.assert_no_dispatch(confirmation)
                self.assertEqual(self.runner.mutations, calls)

    def test_missing_current_native_member_blocks_review_and_dispatch(self):
        confirmation = self.confirmation()
        member = self.original["authorized"]["members"]["1"]
        self.runner.native.attached.remove(member["path"])
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.review_finalization()
        self.assert_no_dispatch(confirmation)
        self.assertEqual(self.runner.mutations, calls)

    def test_changed_healthy_live_observation_after_review_blocks_dispatch(self):
        confirmation = self.confirmation()
        def changed(observed):
            observed["mirror"]["interleave"] *= 2
            return observed
        self.runner.change = changed
        self.assert_no_dispatch(confirmation)

    def test_unexpected_geometry_partitions_or_target_disk_block_review(self):
        changes = {
            "size": lambda o: o["mirror"].update(size=46 * 1024**3),
            "copies": lambda o: o["mirror"].update(copies=1),
            "columns": lambda o: o["mirror"].update(columns=1),
            "provisioning": lambda o: o["mirror"].update(provisioning="Thin"),
            "health": lambda o: o["mirror"].update(health="Warning"),
            "foreign disk": lambda o: o["disk"].update(id="foreign"),
            "system disk": lambda o: o["disk"].update(system=True),
            "initialized disk": lambda o: o["disk"].update(style="GPT"),
            "existing data": lambda o: o.update(partitions=[dict(id="foreign")]),
        }
        for label, change in changes.items():
            with self.subTest(change=label):
                def changed(observed, mutate=change):
                    mutate(observed)
                    return observed
                self.runner.change = changed
                calls = list(self.runner.mutations)
                with self.assertRaises(ProductionError):
                    self.service.review_finalization()
                self.assertEqual(self.runner.mutations, calls)
        self.runner.change = lambda observed: observed

    def test_unrelated_pending_operation_is_never_authorized(self):
        data = self.journal.load()
        foreign = copy.deepcopy(data["operations"][self.source_id])
        foreign["operation_id"] = uuid.uuid4().hex
        foreign["operation_type"] = "ProductionVhdxService.create"
        data["operations"][foreign["operation_id"]] = foreign
        StateFile(self.journal.path).commit(data)
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.review_finalization()
        self.assertEqual(self.runner.mutations, calls)

    def test_jobs_are_rechecked_between_remaining_stage_commands(self):
        confirmation = self.confirmation()
        self.runner.no_storage_jobs = lambda: self.runner.stage == "MIRROR_CREATED"
        calls = list(self.runner.mutations)
        with self.assertRaisesRegex(ProductionError, "Active or unknown storage jobs"):
            self.service.finalize_deployment(confirmation)
        self.assertEqual(self.runner.mutations[len(calls):], ["DISK_INITIALIZED"])
        deployment = self.service.store.load()["deployment"]
        self.assertEqual(deployment["stage"], "DISK_INITIALIZED")
        self.assertIsNone(deployment["pending_stage"])
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        self.runner.no_storage_jobs = lambda: True
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.review_finalization()
        self.assertEqual(self.runner.mutations, calls)

    def test_uncertain_initialization_is_retained_and_old_source_cannot_replay(self):
        confirmation = self.confirmation()
        self.runner.fault = "DISK_INITIALIZED"
        calls = list(self.runner.mutations)
        with self.assertRaises(RuntimeError):
            self.service.finalize_deployment(confirmation)
        self.assertEqual(self.runner.mutations[len(calls):], ["DISK_INITIALIZED"])
        deployment = self.service.store.load()["deployment"]
        self.assertEqual(deployment["stage"], "MIRROR_CREATED")
        self.assertEqual(deployment["pending_stage"], "DISK_INITIALIZED")
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        data = self.service.store.load()
        data["deployment"] = copy.deepcopy(self.original)
        self.service.store.save(data)
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.review_finalization()
        self.assertEqual(self.runner.mutations, calls)

    def test_terminal_receipt_failure_never_resolves_historical_operations(self):
        save = Receipt.save
        def fail_terminal(receipt):
            if receipt.record["operation_type"] == OPERATION and receipt.record["status"] == "SUCCEEDED":
                raise OSError("Simulated finalization terminal receipt failure")
            return save(receipt)
        with patch.object(Receipt, "save", fail_terminal), self.assertRaises(OSError):
            self.service.finalize_deployment(self.confirmation())
        summary = self.journal.summary()
        self.assertEqual(summary["status"], "NEEDS_REVIEW")
        self.assertNotIn(self.source_id, summary["resolved_operations"])
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_removed_source_after_success_revokes_complete(self):
        self.service.finalize_deployment(self.confirmation())
        data = self.journal.load()
        data["operations"].pop(self.source_id)
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_missing_successful_finalization_receipt_revokes_complete(self):
        result = self.service.finalize_deployment(self.confirmation())
        data = self.journal.load()
        data["operations"].pop(result["operation_id"])
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.review_finalization()
        self.assertEqual(self.runner.mutations, calls)

    def test_tampered_terminal_proof_after_success_revokes_complete(self):
        result = self.service.finalize_deployment(self.confirmation())
        data = self.journal.load()
        data["operations"][result["operation_id"]]["steps"][-1]["result"]["status"] = "UNVERIFIED"
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()["status"], "NEEDS_REVIEW")
        self.assertEqual(self.service.inspect()["status"], "RECOVERY REQUIRED")

    def test_restoring_old_verified_mirror_cannot_replay_successful_finish(self):
        self.service.finalize_deployment(self.confirmation())
        data = self.service.store.load()
        data["deployment"] = copy.deepcopy(self.original)
        self.service.store.save(data)
        calls = list(self.runner.mutations)
        with self.assertRaises(ProductionError):
            self.service.review_finalization()
        self.assertEqual(self.runner.mutations, calls)


class FinalizationRecoveryHistoryTests(unittest.TestCase):
    """Preserve the complete replay, stopped attachment and resume evidence chain."""

    def setUp(self):
        import test_deployment_log_recovery as log_recovery
        from usb_array_manager.services.deployment_attachments import AttachmentRecovery
        from usb_array_manager.services.deployment_attachment_resume import AttachmentResumeConfirmation

        self.fixture = log_recovery.LogRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service, self.journal = self.fixture.service, self.fixture.journal
        self.runner = self.fixture.fixture.runner
        self.marker = self.fixture.marker
        self.service.recover_logs(self.fixture.confirmation())
        original_check = AttachmentRecovery._check

        def stop_after_one(recovery, plan, runner, proof):
            if set(proof) == {"1"}:
                raise ProductionError("Unexpected pool presence, membership or virtual disk during reattachment.")
            return original_check(recovery, plan, runner, proof)

        confirmation = self.fixture.fixture.confirmation()
        with patch.object(AttachmentRecovery, "_check", stop_after_one):
            with self.assertRaisesRegex(ProductionError, "Unexpected pool presence"):
                self.service.reattach_members(confirmation)
        review = self.service.review_attachment_resume()
        self.resume = self.service.resume_attachments(AttachmentResumeConfirmation(review, review.phrase))
        stop_after_verified_mirror(self.fixture.fixture.fixture)
        self.original = copy.deepcopy(self.service.store.load()["deployment"])
        self.history = copy.deepcopy(self.journal.load()["operations"])

    def confirmation(self):
        review = self.service.review_finalization()
        return DeploymentConfirmation(review, review.phrase)

    def test_finish_preserves_log_marker_all_receipts_and_current_resume_addresses(self):
        marker = self.marker.path.read_bytes()
        calls = list(self.runner.mutations)
        confirmation = self.confirmation()
        binding = confirmation.review.payload["finalization"]
        self.assertEqual(binding["attachment"]["operation_id"], self.resume["operation_id"])
        self.assertIn("prefix", binding["attachment"])
        self.assertEqual(binding["attachment"]["member_proof"], self.resume["member_proof"])
        self.assertIn("log_recovery", binding)
        result = self.service.finalize_deployment(confirmation)
        self.assertEqual(self.runner.mutations[len(calls):], REMAINING)
        self.assertEqual(result["member_proof"], self.resume["member_proof"])
        self.assertEqual(result["previous_deployment"], self.original)
        self.assertEqual(self.marker.path.read_bytes(), marker)
        summary = self.journal.summary()
        self.assertEqual(summary["status"], "CLEAR")
        for identifier, original in self.history.items():
            self.assertEqual(summary["operations"][identifier], original)
            if original["status"] == "NEEDS_REVIEW":
                self.assertEqual(summary["resolved_operations"][identifier], result["operation_id"])
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")

    def test_changed_log_marker_after_review_blocks_all_remaining_commands(self):
        confirmation = self.confirmation()
        data = self.marker.load()
        data["marker"]["created_at"] = "changed recovery evidence"
        StateFile(self.marker.path).commit(data)
        calls = list(self.runner.mutations)
        with self.assertRaises((ProductionError, OSError)):
            self.service.finalize_deployment(confirmation)
        self.assertEqual(self.runner.mutations, calls)

    def test_changed_stopped_attachment_prefix_after_review_blocks_finish(self):
        confirmation = self.confirmation()
        data = self.journal.load()
        prefix = next(r for r in data["operations"].values()
                      if r["operation_type"] == "StorageDeploymentService.reattach_members")
        prefix["steps"][0]["result"]["command_result"]["attached"] = False
        StateFile(self.journal.path).commit(data)
        calls = list(self.runner.mutations)
        with self.assertRaises((ProductionError, OSError)):
            self.service.finalize_deployment(confirmation)
        self.assertEqual(self.runner.mutations, calls)


class FinalizationStageFailureTests(unittest.TestCase):
    def test_failure_and_interruption_after_each_remaining_stage_preserve_unknown_outcomes(self):
        for attribute, error in (("fault", RuntimeError), ("interrupt", KeyboardInterrupt)):
            for stage in REMAINING:
                with self.subTest(failure=attribute, stage=stage):
                    case = DeploymentFinalizationTests()
                    case.setUp()
                    try:
                        confirmation = case.confirmation()
                        setattr(case.runner, attribute, stage)
                        before = list(case.runner.mutations)
                        with self.assertRaises(error):
                            case.service.finalize_deployment(confirmation)
                        expected = REMAINING[:REMAINING.index(stage) + 1]
                        self.assertEqual(case.runner.mutations[len(before):], expected)
                        deployment = case.service.store.load()["deployment"]
                        self.assertEqual(deployment["status"], "RECOVERY REQUIRED")
                        self.assertEqual(deployment["pending_stage"], stage)
                        self.assertEqual(deployment["previous_deployment"], case.original)
                        self.assertIs(deployment["io_verified"], False)
                        summary = case.journal.summary()
                        self.assertEqual(summary["status"], "NEEDS_REVIEW")
                        self.assertNotIn(case.source_id, summary["resolved_operations"])
                        receipt = summary["operations"][deployment["operation_id"]]
                        self.assertEqual(receipt["status"], "NEEDS_REVIEW")
                        self.assertEqual([step["command"] for step in receipt["steps"]], expected)
                        self.assertIsNone(receipt["steps"][-1]["result"])
                        self.assertEqual(case.service.inspect()["status"], "RECOVERY REQUIRED")
                        case.assert_no_dispatch(confirmation)
                        # Even replacing current evidence with the earlier RAW snapshot
                        # cannot erase the later operation's durable native intent.
                        data = case.service.store.load()
                        data["deployment"] = copy.deepcopy(case.original)
                        case.service.store.save(data)
                        before = list(case.runner.mutations)
                        with self.assertRaises(ProductionError):
                            case.service.review_finalization()
                        self.assertEqual(case.runner.mutations, before)
                    finally:
                        case.doCleanups()
