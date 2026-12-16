"""Recovery lifecycle on fake storage; source writes need a distinct confirmation."""
import copy
import hashlib
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_deployment_attachments as attachments
from usb_array_manager.services.deployment_log_recovery import LogRecoveryConfirmation, LogRecoveryStore, OPERATION
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile, StateError
from usb_array_manager.services.vhdx_write_target import VHDX_IMAGE_ID_KIND


class FakeLogRunner:
    def __init__(self, fixture):
        self.fixture = fixture
        self.dirty = {s: True for s in fixture.members}
        self.proofs, self.results, self.writes = {}, {}, []
        self.trials = []
        self.fault, self.copy_fault = None, None
        self.changed, self.backup_changed, self.attached = False, False, False

    def __getattr__(self, name):
        return getattr(self.fixture.runner, name)

    def is_detached_recovery(self, member):
        return not self.attached

    def prepare_copy_proof(self, member, directory):
        slot = str(member["slot"])
        self.trials.append(slot)
        if self.copy_fault == slot:
            raise ProductionError("Disposable copy verification failed")
        sha = hashlib.sha256(("original-" + slot).encode()).hexdigest()
        native = dict(image_id=member["expected_image_id"], image_id_kind=VHDX_IMAGE_ID_KIND,
                      logical_bytes=member["logical_bytes"], dynamic=True, vhdx=True, attached=False)
        header = dict(status="NONZERO_LOG_GUID")
        proof = dict(slot=member["slot"], source_path=member["path"], source_file_key=member["ownership"]["file_key"],
                     backup_file_key=dict(volume_serial=333, file_index=100+member["slot"], created=3),
                     trial_file_key=dict(volume_serial=333, file_index=200+member["slot"], created=3),
                     source_sha256=sha, backup_sha256=sha, backup_dir=str(directory),
                     backup_path=str(directory / f"slot{slot}.reference.vhdx"), trial_path=str(directory / f"slot{slot}.trial.vhdx"),
                     trial_sha256_before=sha, trial_sha256_after=hashlib.sha256(("trial-" + slot).encode()).hexdigest(),
                     source_headers_before=header, source_headers_after=header,
                     trial_headers_after=dict(status="NO_LOG_INDICATOR"), trial_native_info=native)
        self.proofs[slot] = copy.deepcopy(proof)
        return proof

    def verify_recovery_source(self, member, proof):
        slot = str(member["slot"])
        if self.changed or self.backup_changed or proof != self.proofs[slot] or not self.dirty[slot]:
            raise ProductionError("Source/copy/backup bytes changed")

    def pin_recovery_set(self, members, proofs):
        for slot, member in members.items():
            self.verify_recovery_source(member, proofs[slot])

    def replay_log(self, member, proof):
        slot = str(member["slot"])
        self.verify_recovery_source(member, proof)
        self.writes.append("REPLAY_LOG_SLOT_" + slot)
        self.dirty[slot] = False
        if self.fault == slot:
            raise RuntimeError("Native completion uncertain")
        result = dict(recovered=True, slot=member["slot"], source_path=member["path"],
                      source_file_key=proof["source_file_key"], source_sha256_before=proof["source_sha256"],
                      source_sha256_after=hashlib.sha256(("recovered-" + slot).encode()).hexdigest(),
                      backup_path=proof["backup_path"], backup_sha256=proof["backup_sha256"],
                      backup_dir=proof["backup_dir"], backup_file_key=proof["backup_file_key"],
                      source_headers_before=proof["source_headers_before"], source_headers_after=dict(status="NO_LOG_INDICATOR"),
                      native_info=proof["trial_native_info"])
        self.results[slot] = copy.deepcopy(result)
        return result

    def verify_recovered(self, member, result):
        slot = str(member["slot"])
        if self.changed or self.backup_changed or self.dirty[slot] or result != self.results[slot]:
            raise ProductionError("Recovered bytes/native identity changed")


class LogRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = attachments.AttachmentRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service, self.journal = self.fixture.service, self.fixture.journal
        self.runner = FakeLogRunner(self.fixture)
        self.service.log_recovery_runner_factory = lambda: self.runner
        self.fixture.runner.verify_recovered = self.runner.verify_recovered
        self.marker = LogRecoveryStore(self.service.preparation.store.path.parent)

    def confirmation(self):
        review = self.service.review_log_recovery()
        return LogRecoveryConfirmation(review, review.phrase)

    def test_review_tests_all_four_copies_without_original_writes_or_state_receipts(self):
        state, receipts = self.service.store.path.read_bytes(), self.journal.path.read_bytes()
        confirmation = self.confirmation()
        self.assertEqual(self.runner.trials, ["1", "2", "3", "4"])
        self.assertEqual(self.runner.writes, [])
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(self.journal.path.read_bytes(), receipts)
        self.assertFalse(self.marker.path.exists())
        self.assertIn("exact byte hashes", confirmation.review.describe())
        self.assertIn("REPLAY VHDX LOGS", confirmation.phrase)

    def test_confirmed_replay_preserves_original_history_and_requires_separate_attachment(self):
        state = self.service.store.path.read_bytes()
        history = copy.deepcopy(self.journal.load()["operations"])
        result = self.service.recover_logs(self.confirmation())
        self.assertEqual(result["status"], "LOGS RECOVERED")
        self.assertEqual(self.runner.writes, [f"REPLAY_LOG_SLOT_{i}" for i in range(1, 5)])
        self.assertFalse(self.fixture.runner.native.attached)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        for identifier, record in history.items():
            self.assertEqual(self.journal.load()["operations"][identifier], record)
        self.assertEqual(len(self.journal.summary()["pending"]), 2)
        source = self.service._revision_source(self.service.store.load())
        self.assertEqual(source["log_recovery"]["operation_id"], result["operation_id"])
        with self.assertRaises(ProductionError):
            self.service.review_log_recovery()

    def test_full_replay_attachment_and_48_gib_chain_resolves_only_after_final_success(self):
        self.service.recover_logs(self.confirmation())
        self.service.reattach_members(self.fixture.confirmation())
        result = self.service.revise_deployment(self.fixture.fixture.confirmation())
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(self.journal.summary()["status"], "CLEAR")
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")

    def test_bad_phrase_or_failed_trial_never_authorizes_source_replay(self):
        confirmation = self.confirmation()
        with self.assertRaises(ProductionError):
            self.service.recover_logs(replace(confirmation, phrase="REATTACH OWNED MEMBERS"))
        self.assertEqual(self.runner.writes, [])
        self.assertFalse(self.marker.path.exists())
        self.runner.copy_fault = "4"
        with self.assertRaises(ProductionError):
            self.service.review_log_recovery()
        self.assertEqual(self.runner.writes, [])

    def test_changed_source_or_backup_after_confirmation_aborts_before_intent(self):
        confirmation = self.confirmation()
        for attribute in ("changed", "backup_changed"):
            with self.subTest(attribute=attribute):
                setattr(self.runner, attribute, True)
                with self.assertRaises(ProductionError):
                    self.service.recover_logs(confirmation)
                setattr(self.runner, attribute, False)
        self.assertFalse(self.marker.path.exists())
        self.assertEqual(self.runner.writes, [])

    def test_stale_state_boot_jobs_or_other_attached_images_block_before_write(self):
        confirmation = self.confirmation()
        for method, value in (("boot_time", "2100-01-01T00:00:00+00:00"), ("no_storage_jobs", False), ("is_detached_recovery", False)):
            with self.subTest(method=method), patch.object(self.runner, method, return_value=value):
                with self.assertRaises(ProductionError):
                    self.service.recover_logs(confirmation)
        data = self.service.store.load()
        self.service.store.save(data)
        with self.assertRaises(ProductionError):
            self.service.recover_logs(confirmation)
        self.assertEqual(self.runner.writes, [])
        self.assertFalse(self.marker.path.exists())

    def test_partial_failure_at_each_slot_never_retries_or_allows_attachment(self):
        # Independent fixtures ensure every boundary gets its own original history.
        for slot in ("1", "2", "3", "4"):
            with self.subTest(slot=slot):
                case = LogRecoveryTests()
                case.setUp()
                try:
                    case.runner.fault = slot
                    with self.assertRaises(RuntimeError):
                        case.service.recover_logs(case.confirmation())
                    self.assertEqual(len(case.runner.writes), int(slot))
                    self.assertEqual(len(case.journal.summary()["pending"]), 3)
                    with self.assertRaises(ProductionError):
                        case.service.review_log_recovery()
                    with self.assertRaises(ProductionError):
                        case.service.review_reattachment()
                    self.assertIsNotNone(case.marker.load()["marker"])
                finally:
                    case.doCleanups()

    def test_receipt_failure_after_replay_keeps_recovery_required(self):
        confirmation = self.confirmation()
        save = Receipt.save
        def fail(receipt):
            if receipt.record["operation_type"] == OPERATION and receipt.record["status"] == "SUCCEEDED":
                raise OSError("Terminal receipt unavailable")
            return save(receipt)
        with patch.object(Receipt, "save", fail), self.assertRaises(OSError):
            self.service.recover_logs(confirmation)
        self.assertEqual(len(self.runner.writes), 4)
        self.assertEqual(len(self.journal.summary()["pending"]), 3)
        with self.assertRaises(ProductionError):
            self.service.review_reattachment()

    def test_removed_receipt_or_marker_cannot_forget_a_successful_source_replay(self):
        result = self.service.recover_logs(self.confirmation())
        data = self.journal.load()
        data["operations"].pop(result["operation_id"])
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(StateError):
            self.journal.summary()
        with self.assertRaises(ProductionError):
            self.service.review_reattachment()

    def test_changed_receipt_or_missing_marker_after_final_deployment_revokes_complete(self):
        result = self.service.recover_logs(self.confirmation())
        self.service.reattach_members(self.fixture.confirmation())
        self.service.revise_deployment(self.fixture.fixture.confirmation())
        data = self.journal.load()
        data["operations"][result["operation_id"]]["postcondition"]["members"]["1"]["source_sha256_after"] = "f" * 64
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(StateError):
            self.journal.summary()
        with self.assertRaises(StateError):
            self.service.inspect()

    def test_persistence_failure_before_source_intent_dispatches_zero_writes(self):
        confirmation = self.confirmation()
        with patch.object(LogRecoveryStore, "begin", side_effect=OSError("Intent unavailable")), self.assertRaises(OSError):
            self.service.recover_logs(confirmation)
        self.assertEqual(self.runner.writes, [])
        self.assertFalse(self.marker.path.exists())

    def test_precondition_change_during_durable_intent_stops_before_first_native_open(self):
        confirmation = self.confirmation()
        from usb_array_manager.services import deployment_log_recovery
        step = deployment_log_recovery.mutation_step
        def changed(*args):
            step(*args)
            self.runner.changed = True
        with patch.object(deployment_log_recovery, "mutation_step", side_effect=changed), self.assertRaises(ProductionError):
            self.service.recover_logs(confirmation)
        self.assertEqual(self.runner.writes, [])
        self.assertEqual(len(self.journal.summary()["pending"]), 3)

    def test_lost_marker_after_success_stays_blocked(self):
        self.service.recover_logs(self.confirmation())
        data = self.marker.load()
        data["marker"] = None
        StateFile(self.marker.path).commit(data)
        with self.assertRaises(StateError):
            self.journal.summary()
        with self.assertRaises(ProductionError):
            self.service.review_reattachment()

    def test_changed_old_authorization_receipt_blocks_replay_before_source_intent(self):
        confirmation = self.confirmation()
        data = self.journal.load()
        operation = self.service.store.load()["deployment"]["operation_id"]
        data["operations"][operation]["status"] = "ABORTED"
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(ProductionError):
            self.service.recover_logs(confirmation)
        self.assertEqual(self.runner.writes, [])
        self.assertFalse(self.marker.path.exists())

    def test_replayed_source_bytes_must_stay_exact_until_explicit_attachment(self):
        self.service.recover_logs(self.confirmation())
        self.runner.changed = True
        with self.assertRaises(ProductionError):
            self.service.review_reattachment()
        self.assertFalse(self.fixture.runner.native.attached)
