"""Read-only cleanup feedback and worker lifecycle; all storage dispatch is fake."""

import threading
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QTimer
from PySide6.QtGui import QCloseEvent

import test_batch_operations as batch


class CleanupRecheckUiTests(unittest.TestCase):
    def setUp(self):
        self.fixture = batch.BatchOperationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.window = self.fixture.window
        self.page = self.window._backend_tab
        self.gate = self.window._probe_cleanup_gate
        self.token = self.gate.begin(batch.device(1))
        self.window._update_cleanup_ui()
        self.window.refresh_devices = Mock()
        self.window._poll_inventory = Mock()

    def delayed_check(self, *, fail=False):
        started, release = threading.Event(), threading.Event()

        def check(*, progress):
            progress("Slot 1: checking original file identity.")
            started.set()
            if not release.wait(10):
                raise RuntimeError("Test did not release the fake inspection")
            if fail:
                raise RuntimeError("Slot 1: original file identity is incomplete")
            return "Inspection finished; original identity still unproven."

        return started, release, check

    def test_pending_check_keeps_ui_responsive_and_never_reads_locked_gate_on_gui(self):
        started, release, check = self.delayed_check()
        before = self.gate.store.path.read_bytes()
        ticks = []
        try:
            with patch.object(self.gate, "reconcile", side_effect=check) as reconcile:
                self.page.cleanup_recheck_button.click()
                self.fixture.wait_until(started.is_set)
                self.assertTrue(self.window._storage_job_active())
                self.assertFalse(self.page.cleanup_recheck_button.isEnabled())
                self.assertIn("Checking", self.page.cleanup_recheck_button.text())
                self.assertFalse(self.page.cleanup_recheck_progress.isHidden())
                with patch.object(self.gate, "block_reason", side_effect=AssertionError("GUI accessed worker-held gate")):
                    self.window._update_cleanup_ui()
                    self.window._recheck_probe_cleanup()
                    QTimer.singleShot(0, lambda: ticks.append(True))
                    self.window._tabs.setCurrentWidget(self.window._logs_tab)
                    self.fixture.wait_until(lambda: bool(ticks))
                self.assertIn("Slot 1", self.page.cleanup_recheck_status.text())
                self.assertIs(self.window._tabs.currentWidget(), self.window._logs_tab)
                self.assertEqual(reconcile.call_count, 1)
                self.assertEqual(self.gate.store.path.read_bytes(), before)
                release.set()
                self.fixture.finish()
        finally:
            release.set()
            self.fixture.finish()
        self.assertTrue(self.gate.block_reason())
        self.assertFalse(self.page.probe_button.isEnabled())
        self.assertTrue(self.page.cleanup_recheck_button.isEnabled())
        self.assertTrue(self.page.cleanup_recheck_progress.isHidden())
        self.assertIn("unresolved", self.page.cleanup_recheck_status.text())

    def test_detailed_failure_is_inline_persistent_and_does_not_change_journal(self):
        error = RuntimeError("Original identity receipt is incomplete")
        error.details = "Slot 1 / record abc: missing disk_unique_id; inspect existing evidence."
        before = self.gate.store.path.read_bytes()
        with (
            patch.object(self.gate, "reconcile", side_effect=error) as reconcile,
            patch("usb_array_manager.ui.main_window.QMessageBox.warning") as warning,
            patch("usb_array_manager.ui.main_window.probe_vhdx_backend") as probe,
            patch("usb_array_manager.ui.main_window.run_benchmark") as benchmark,
            patch("usb_array_manager.ui.main_window.detect_usb_storage_devices") as scan,
        ):
            self.window._recheck_probe_cleanup()
            self.fixture.finish()
        reconcile.assert_called_once()
        warning.assert_not_called()
        probe.assert_not_called()
        benchmark.assert_not_called()
        scan.assert_not_called()
        self.assertEqual(self.gate.store.path.read_bytes(), before)
        self.assertIn("missing disk_unique_id", self.page.cleanup_recheck_details.toPlainText())
        self.assertIn("Next step:", self.page.cleanup_recheck_details.toPlainText())
        self.assertIn("does not detach or delete", self.page.cleanup_recheck_details.toPlainText())
        self.assertIn("safety block remains", self.page.cleanup_recheck_status.text())
        self.assertFalse(self.page.cleanup_recheck_result.isHidden())
        self.assertFalse(self.page.probe_button.isEnabled())
        self.assertTrue(self.page.cleanup_recheck_button.isEnabled())
        self.window._update_cleanup_ui()
        self.assertIn("missing disk_unique_id", self.page.cleanup_recheck_details.toPlainText())

    def test_verified_result_only_reenables_probes_after_gate_is_clear(self):
        def verify(*, progress):
            self.gate.complete(self.token, batch.probe_result(1))
            return "Original file and virtual disk absence verified."

        with patch.object(self.gate, "reconcile", side_effect=verify):
            self.window._recheck_probe_cleanup()
            self.fixture.finish()
        self.assertFalse(self.gate.block_reason())
        self.assertIn("saved cleanup block is clear", self.page.cleanup_recheck_status.text())
        self.assertTrue(self.page.cleanup_recheck_button.isHidden())
        self.assertTrue(self.page.probe_button.isEnabled())
        self.assertFalse(self.page.cleanup_recheck_result.isHidden())

    def test_clean_journal_cannot_clear_unrecorded_memory_block(self):
        self.gate.complete(self.token, batch.probe_result(1))
        self.window._together_cleanup_blocker = "Legacy attachment lacks a saved receipt"
        self.window._active_together_receipts = None
        self.window._cleanup_rechecked("No unresolved journal records.")
        self.assertIn("unresolved", self.page.cleanup_recheck_status.text())
        self.assertIn("Legacy attachment", self.page.cleanup_recheck_details.toPlainText())
        self.assertFalse(self.page.probe_button.isEnabled())

    def test_new_unresolved_record_replaces_previous_success_message(self):
        self.gate.complete(self.token, batch.probe_result(1))
        self.window._cleanup_rechecked("Original file and virtual disk absence verified.")
        self.assertIn("block is clear", self.page.cleanup_recheck_status.text())
        next_token = self.gate.begin(batch.device(2))
        self.window._update_cleanup_ui()
        self.assertNotIn("block is clear", self.page.cleanup_recheck_status.text())
        self.assertIn("Cleanup needs review", self.page.cleanup_recheck_status.text())
        self.assertIn(next_token, self.page.cleanup_recheck_details.toPlainText())
        self.assertFalse(self.page.probe_button.isEnabled())

    def test_changed_blocker_replaces_failure_details_but_same_blocker_preserves_them(self):
        self.window._cleanup_recheck_failed("Specific failure for the original record")
        self.window._update_cleanup_ui()
        self.assertIn("Specific failure", self.page.cleanup_recheck_details.toPlainText())
        self.gate.complete(self.token, batch.probe_result(1))
        next_token = self.gate.begin(batch.device(2))
        self.window._update_cleanup_ui()
        self.assertNotIn("Specific failure", self.page.cleanup_recheck_details.toPlainText())
        self.assertIn(next_token, self.page.cleanup_recheck_details.toPlainText())
        self.gate.complete(next_token, batch.probe_result(2))
        self.window._update_cleanup_ui()
        self.assertIn("block is clear", self.page.cleanup_recheck_status.text())
        self.assertEqual(self.page.cleanup_recheck_details.toPlainText(), "")

    def test_start_failure_restores_controls_and_retains_block(self):
        with (
            patch("usb_array_manager.ui.main_window.ProductionWorker.start", side_effect=RuntimeError("thread unavailable")),
            patch.object(self.gate, "reconcile") as reconcile,
        ):
            self.window._recheck_probe_cleanup()
        reconcile.assert_not_called()
        self.assertIsNone(self.window._cleanup_thread)
        self.assertFalse(self.window._storage_job_active())
        self.assertIn("could not start", self.page.cleanup_recheck_details.toPlainText())
        self.assertIn("thread unavailable", self.page.cleanup_recheck_details.toPlainText())
        self.assertTrue(self.page.cleanup_recheck_button.isEnabled())
        self.assertTrue(self.page.cleanup_recheck_progress.isHidden())
        self.assertFalse(self.page.probe_button.isEnabled())

    def test_other_operation_or_close_reports_rejection_without_dispatch(self):
        with patch("usb_array_manager.ui.main_window.ProductionWorker") as worker:
            for attribute in ("_host_review_active", "_closing"):
                setattr(self.window, attribute, True)
                try:
                    self.window._recheck_probe_cleanup()
                finally:
                    setattr(self.window, attribute, False)
                self.assertIn("not started", self.page.cleanup_recheck_status.text())
        worker.assert_not_called()

    def test_close_waits_without_claiming_readonly_check_deletes_files(self):
        started, release, check = self.delayed_check(fail=True)
        try:
            with patch.object(self.gate, "reconcile", side_effect=check):
                self.window._recheck_probe_cleanup()
                self.fixture.wait_until(started.is_set)
                event = QCloseEvent()
                self.window.closeEvent(event)
                self.assertFalse(event.isAccepted())
                self.assertIn("read-only cleanup check", self.window._status.text())
                self.assertNotIn("deleting", self.window._status.text())
                self.assertTrue(self.window._storage_job_active())
                release.set()
                self.fixture.finish()
        finally:
            release.set()
            self.fixture.finish()

    def test_unexpected_worker_end_retains_unresolved_and_repeated_finish_is_safe(self):
        thread = Mock()
        self.window._cleanup_thread = thread
        self.window._cleanup_recheck_outcome = None
        self.window._cleanup_recheck_finished()
        self.window._cleanup_recheck_finished()
        thread.deleteLater.assert_called_once()
        self.assertIn("without a verified result", self.page.cleanup_recheck_details.toPlainText())
        self.assertTrue(self.gate.block_reason())
        self.assertFalse(self.page.probe_button.isEnabled())


if __name__ == "__main__":
    unittest.main()
