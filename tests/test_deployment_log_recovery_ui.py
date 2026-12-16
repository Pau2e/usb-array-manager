"""Manual log-recovery UI binding; all storage and review results are fake."""
import json
import threading
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QPlainTextEdit

import test_storage_deployment_ui as deployment_ui
from usb_array_manager.services.deployment_log_recovery import LogRecoveryConfirmation, LogRecoveryReview, LogRecoveryStore
from usb_array_manager.ui.storage_deployment import DeploymentPage, LogRecoveryDialog


class UiLogRecoveryReview(LogRecoveryReview):
    """A review with visible evidence, independent of the native service fixture."""
    @property
    def phrase(self):
        return "REPLAY VHDX LOGS ABCD1234"

    def describe(self):
        return "\n".join(
            ["Immutable backups and disposable-copy tests are prepared on C:.",
             "Windows may write original VHDX logs. No attachment or pool/mirror creation or format."]
            + [f"Slot {slot}: source X:\\owned-{slot}.vhdx; file key FILE-{slot}; "
               f"SHA-256 SHA-{slot}; native ID ID-{slot}; backup C:\\state\\backup-{slot}.vhdx"
               for slot in range(1, 5)]
        )


def ui_review():
    return UiLogRecoveryReview(json.dumps({"kind": "UI_TEST_LOG_RECOVERY"}))


class LogRecoveryDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_distinct_confirmation_requires_phrase_and_unchecked_acknowledgement(self):
        review = ui_review()
        dialog = LogRecoveryDialog(review)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertFalse(dialog.execute.isEnabled())
        with self.assertRaises(ValueError):
            dialog.confirmation()
        self.assertIn("Windows", dialog.acknowledge.text())
        self.assertIn("logs only", dialog.acknowledge.text())
        details = dialog.findChild(QPlainTextEdit)
        self.assertTrue(details.isReadOnly())
        self.assertEqual(details.toPlainText(), review.describe())
        buttons = dialog.findChild(QDialogButtonBox)
        self.assertTrue(buttons.button(QDialogButtonBox.StandardButton.Cancel).isDefault())
        self.assertFalse(dialog.execute.autoDefault())
        dialog.phrase.setText(review.phrase)
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        self.assertTrue(dialog.execute.isEnabled())
        confirmation = dialog.confirmation()
        self.assertIsInstance(confirmation, LogRecoveryConfirmation)
        self.assertIs(confirmation.review, review)
        self.assertEqual(confirmation.phrase, review.phrase)
        for phrase in (review.phrase.lower(), review.phrase + " ", "REATTACH OWNED MEMBERS ABCD1234"):
            dialog.phrase.setText(phrase)
            self.assertFalse(dialog.execute.isEnabled())
            with self.assertRaises(ValueError):
                dialog.confirmation()
        dialog.reject()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)

    def test_recovery_button_requires_recorded_revisable_missing_pool_and_no_blocker(self):
        page = DeploymentPage()
        self.addCleanup(page.close)
        record = dict(status="RECOVERY REQUIRED", stage="POOL_CREATED", pending_stage="MIRROR_CREATED",
                      continued_from={"operation_id": "original"}, identities={"pool_id": "pool"},
                      authorized={"geometry": dict(resiliency="Mirror", copies=2, columns=2, provisioning="Fixed")})
        page.set_result(dict(status="RECOVERY REQUIRED", recorded=record, live={"pool_candidates": []}))
        self.assertTrue(page.log_recovery_button.isEnabled())
        for busy in (True, False):
            page.set_busy(busy)
            self.assertEqual(page.log_recovery_button.isEnabled(), not busy)
        page.continuation_blocker = "Untrusted evidence"
        page.set_busy(False)
        self.assertFalse(page.log_recovery_button.isEnabled())
        page.continuation_blocker = ""
        page.pool_missing = False
        page.set_busy(False)
        self.assertFalse(page.log_recovery_button.isEnabled())
        page.set_result(dict(status="NOT DEPLOYED", recorded=None, live=None))
        self.assertFalse(page.log_recovery_button.isEnabled())


class LogRecoveryWorkerUiTests(unittest.TestCase):
    def setUp(self):
        self.ui = deployment_ui.DeploymentUiTests()
        self.ui.setUp()
        self.addCleanup(self.ui.doCleanups)
        self.ui.prepare_failed_size_revision()
        self.window, self.page = self.ui.window, self.ui.page
        self.service, self.runner = self.ui.service, self.ui.runner
        self.review = ui_review()
        self.window._deployment_completed("inspect", dict(
            status="RECOVERY REQUIRED", recorded=self.service.store.load()["deployment"],
            live={"pool_candidates": []}, blockers=["Recorded pool not discovered"]))
        self.window._set_storage_controls_busy(False)

    def test_cancel_runs_review_only_and_never_recovers_originals(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        with (
            patch.object(self.service, "review_log_recovery", return_value=self.review, create=True) as review,
            patch.object(self.service, "recover_logs", create=True) as recover,
            patch("usb_array_manager.ui.main_window.LogRecoveryDialog") as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.log_recovery_button.click()
            self.ui.finish()
            review.assert_called_once()
            recover.assert_not_called()
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertTrue(self.page.pool_missing)
        self.assertIn("cancelled", self.page.progress.text())

    def test_dispatched_recovery_intent_with_missing_receipt_blocks_actions_after_refresh(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        data = self.service.store.load()
        source = self.service._revision_source(data)
        marker_store = LogRecoveryStore(self.service.preparation.store.path.parent)
        marker_store.begin(dict(source=source, boot_time="fake-boot-for-ui-test"))
        marker = marker_store.path.read_bytes()
        self.window._deployment_failed("Source recovery receipt is unavailable")
        self.window._deployment_finished()
        for refresh in (lambda: None, self.window._refresh_recorded_deployment):
            refresh()
            self.assertTrue(self.page.continuation_blocker)
            self.assertFalse(self.page.log_recovery_button.isEnabled())
            self.assertFalse(self.page.reattach_button.isEnabled())
            self.assertFalse(self.page.revision_button.isEnabled())
            self.assertFalse(self.page.continue_button.isEnabled())
            self.assertIn("RECOVERY REQUIRED", self.page.summary.text())
        self.assertEqual(marker_store.path.read_bytes(), marker)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(self.runner.mutations, calls)

    def test_review_failure_before_source_intent_allows_a_fresh_manual_review(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        marker_store = LogRecoveryStore(self.service.preparation.store.path.parent)
        with (
            patch.object(self.service, "review_log_recovery", side_effect=RuntimeError("Backup space is unavailable")),
            patch.object(self.service, "recover_logs") as recover,
            patch("usb_array_manager.ui.main_window.LogRecoveryDialog") as dialog,
        ):
            self.page.log_recovery_button.click()
            self.ui.finish()
            recover.assert_not_called()
            dialog.assert_not_called()
        self.assertFalse(marker_store.path.exists())
        self.assertFalse(self.page.continuation_blocker)
        self.assertTrue(self.page.log_recovery_button.isEnabled())
        self.assertIn("RECOVERY REQUIRED", self.page.summary.text())
        self.assertFalse(self.window._operation_feedback.outcome[0])
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(self.runner.mutations, calls)

    def test_confirmed_worker_recovers_once_without_automatic_reattachment_or_deployment(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        ui_thread = threading.get_ident()
        worker_threads = []
        def review(log):
            worker_threads.append(threading.get_ident())
            log("Prepared immutable backups and disposable-copy proof on C:.")
            return self.review
        def recover(confirmation, log):
            worker_threads.append(threading.get_ident())
            self.assertIsInstance(confirmation, LogRecoveryConfirmation)
            self.assertIs(confirmation.review, self.review)
            self.assertEqual(confirmation.phrase, self.review.phrase)
            return dict(status="LOGS RECOVERED", verified_originals=[1, 2, 3, 4])
        with (
            patch.object(self.service, "review_log_recovery", side_effect=review, create=True) as reviewed,
            patch.object(self.service, "recover_logs", side_effect=recover, create=True) as recovered,
            patch.object(self.service, "reattach_members") as reattach,
            patch.object(self.service, "revise_deployment") as revise,
            patch.object(self.service, "continue_deployment") as continuing,
            patch.object(self.service, "deploy") as deploy,
            patch("usb_array_manager.ui.main_window.LogRecoveryDialog") as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            dialog.return_value.confirmation.side_effect = lambda: LogRecoveryConfirmation(
                dialog.call_args.args[0], dialog.call_args.args[0].phrase)
            self.page.log_recovery_button.click()
            self.assertFalse(self.page.log_recovery_button.isEnabled())
            self.window._review_deployment_log_recovery()
            self.ui.finish()
            reviewed.assert_called_once()
            recovered.assert_called_once()
            for action in (reattach, revise, continuing, deploy):
                action.assert_not_called()
        self.assertEqual(len(worker_threads), 2)
        self.assertTrue(all(thread != ui_thread for thread in worker_threads))
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(self.service.store.load()["deployment"]["status"], "RECOVERY REQUIRED")
        self.assertTrue(self.page.pool_missing)
        self.assertFalse(self.page.revision_button.isEnabled())
        self.assertFalse(self.page.continue_button.isEnabled())
        self.assertIn("LOGS RECOVERED", self.page.summary.text())
        self.assertIn("deployment remains RECOVERY REQUIRED", self.page.summary.text())
        self.assertIn("Review reattaching the original four VHDXs separately", self.page.progress.text())
        self.assertIn('"log_recovery"', self.page.details.toPlainText())
        self.assertTrue(self.window._operation_feedback.outcome[0])
        self.assertFalse(self.window._operation_feedback.active)
        self.assertEqual(self.window._operation_feedback.bar.value(), 100)
