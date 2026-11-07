"""Connection recovery UI: fake inventory, isolated metadata, no storage actions."""

import threading
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox

import test_batch_operations as fixtures
import test_host_connection_recovery as recovery_fixtures
from usb_array_manager.ui.host_preparation import (
    HostConnectionDialog, HostPreparationPage, HostPreparationThread,
)


class ConnectionPageTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.fixture = recovery_fixtures.HostConnectionRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_dialog_requires_exact_phrase_and_displays_old_and_new_evidence(self):
        review = self.fixture.review()
        dialog = HostConnectionDialog(review)
        self.addCleanup(dialog.close)
        ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        self.assertFalse(ok.isEnabled())
        for text in ("RECHECK SLOT 2", "FORMAT SLOT 1", "recheck slot 1"):
            dialog.phrase.setText(text)
            self.assertFalse(ok.isEnabled())
        dialog.phrase.setText("RECHECK SLOT 1")
        self.assertTrue(ok.isEnabled())

    def test_review_button_obeys_scan_busy_and_explicit_eligibility(self):
        page = HostPreparationPage()
        self.addCleanup(page.close)
        rows = {i: (None, "BLOCKED", "No proof") for i in range(1, 5)}
        rows[1] = (self.fixture.moved, "BLOCKED", "Old connection")
        page.set_state(rows, "Blocked")
        page.table.selectRow(0)
        self.assertFalse(page.connection_button.isEnabled())
        page.set_connection_reviews({1})
        self.assertTrue(page.connection_button.isEnabled())
        page.set_busy(True)
        self.assertFalse(page.connection_button.isEnabled())
        page.set_busy(False)
        page.set_scanning(True)
        self.assertFalse(page.connection_button.isEnabled())
        page.set_scanning(False)
        requested = []
        page.connection_requested.connect(requested.append)
        page.connection_button.click()
        self.assertEqual(requested, [1])
        page.begin_action("connection", 1)
        self.assertFalse(page.connection_button.isEnabled())
        self.assertFalse(page.prepare_button.isEnabled())

    def test_worker_routes_only_explicit_connection_metadata_recheck(self):
        service = Mock()
        review = self.fixture.review()
        thread = HostPreparationThread(service, 1, connection_review=review,
                                       connection_phrase="RECHECK SLOT 1")
        completed = []
        thread.completed.connect(completed.append)
        thread.run()
        service.approve_connection.assert_called_once()
        self.assertEqual(service.approve_connection.call_args.args[:2], (review, "RECHECK SLOT 1"))
        service.prepare.assert_not_called()
        service.recheck.assert_not_called()
        service.record_identity.assert_not_called()
        self.assertEqual(completed, [service.approve_connection.return_value])


class ConnectionWindowTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.BatchOperationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.recovery = recovery_fixtures.HostConnectionRecoveryTests()
        self.recovery.setUp()
        self.addCleanup(self.recovery.doCleanups)
        self.window = self.fixture.window
        self.window._slot_store = self.recovery.slots
        self.window._preparation_service = self.recovery.service
        self.window._show_devices([self.recovery.moved])
        self.window._backend_tab.host_preparation.table.selectRow(0)
        self.window.refresh_devices = Mock()  # Never start a real Windows scan.

    def dialog(self, *, accepted=True):
        dialog = Mock()
        dialog.exec.return_value = QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected
        dialog.phrase.text.return_value = "RECHECK SLOT 1"
        return patch("usb_array_manager.ui.main_window.HostConnectionDialog", return_value=dialog)

    def test_cancel_leaves_proof_and_prior_validation_unchanged(self):
        before = self.recovery.store.path.read_bytes()
        self.window._host_validation_at = "previous"
        with self.dialog(accepted=False):
            self.window._review_host_connection(1)
        self.recovery.detector.assert_not_called()
        self.assertEqual(self.recovery.store.path.read_bytes(), before)
        self.assertEqual(self.window._host_validation_at, "previous")
        self.assertIsNone(self.window._host_thread)
        self.assertFalse(self.window._storage_job_active())

    def test_confirmed_worker_blocks_duplicates_then_refreshes_prepared_status(self):
        started, release = threading.Event(), threading.Event()

        def scan():
            started.set()
            if not release.wait(10):
                raise RuntimeError("Test failed to release inventory")
            return [self.recovery.moved]

        self.recovery.detector.side_effect = scan
        try:
            with self.dialog():
                self.window._review_host_connection(1)
                self.assertTrue(started.wait(2))
                self.assertTrue(self.window._storage_job_active())
                self.assertFalse(self.window._backend_tab.host_preparation.connection_button.isEnabled())
                self.window._review_host_connection(1)
                self.recovery.detector.assert_called_once()
        finally:
            release.set()
            self.fixture.finish()
        self.assertEqual(self.recovery.service.status(1, [self.recovery.moved])[0], "PREPARED")
        self.assertIsNone(self.window._host_validation_at)
        self.assertFalse(self.window._backend_tab.host_preparation.connection_button.isEnabled())
        self.recovery.formatter.format.assert_not_called()

    def test_confirmation_close_does_not_start_recovery(self):
        with self.dialog():
            self.window._closing = True
            self.window._review_host_connection(1)
        self.recovery.detector.assert_not_called()
        self.assertIsNone(self.window._host_thread)
        self.window._closing = False
