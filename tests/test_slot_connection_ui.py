"""Connection review UI with fake inventory and disposable PC state only."""

import threading
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMessageBox

import test_batch_operations as fixtures
from test_slot_connections import connection_member
from usb_array_manager.models.raid_backend import UNKNOWN
from usb_array_manager.services.slot_store import SlotStore


class SlotConnectionUiTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.BatchOperationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.window = self.fixture.window
        self.store = SlotStore(self.fixture.root / "connections.json")
        self.window._slot_store = self.store
        self.window._preparation_service.slots = self.store
        self.original = [connection_member(n) for n in range(1, 5)]
        self.current = [connection_member(n, transport=2) for n in range(1, 5)]
        for slot, member in enumerate(self.original, 1):
            self.store.assign(member, slot)
        self.window._preparation_service.detector = Mock(return_value=self.current)
        self.window._show_devices(self.current)
        self.window._table.selectRow(0)

    def test_confirmation_recognizes_four_slots_using_fresh_inventory(self):
        self.assertEqual(self.window._assign_slot_button.text(), "Review drive connections…")
        self.assertTrue(all(d.slot is None for d in self.window._model.devices()))
        with patch("usb_array_manager.ui.main_window.probe_vhdx_backend") as probe, patch(
            "usb_array_manager.ui.main_window.run_benchmark"
        ) as benchmark:
            self.window._assign_selected_slot()
            self.fixture.finish()
        self.window._preparation_service.detector.assert_called_once()
        probe.assert_not_called()
        benchmark.assert_not_called()
        self.assertEqual([d.slot for d in self.window._model.devices()], [1, 2, 3, 4])
        self.assertEqual(self.window._slot_configuration_error, "")
        self.assertEqual(self.window._assign_slot_button.text(), "Assign/change slot…")

    def test_cancel_preserves_state_and_does_not_enumerate_or_start_worker(self):
        before = self.store.path.read_bytes()
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Cancel):
            self.window._assign_selected_slot()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.window._preparation_service.detector.assert_not_called()
        self.assertIsNone(self.window._connection_thread)
        self.assertFalse(self.window._storage_job_active())

    def test_target_changed_after_confirmation_keeps_reservations_blocked(self):
        before = self.store.path.read_bytes()
        self.window._preparation_service.detector.return_value = [
            replace(self.current[0], serial_number="FOREIGN"), *self.current[1:]
        ]
        self.window._assign_selected_slot()
        self.fixture.finish()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertTrue(self.window._slot_configuration_error)
        self.assertIn("changed after confirmation", self.window._logs_tab.output.toPlainText())
        self.assertTrue(all(d.slot is None for d in self.window._model.devices()))

    def test_inventory_failure_cannot_save_profiles(self):
        before = self.store.path.read_bytes()
        self.window._preparation_service.detector.side_effect = RuntimeError("Inventory unavailable")
        self.window._assign_selected_slot()
        self.fixture.finish()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertIn("Inventory unavailable", self.window._logs_tab.output.toPlainText())

    def test_worker_blocks_duplicate_dispatch_and_storage_controls(self):
        started, release = threading.Event(), threading.Event()

        def scan():
            started.set()
            if not release.wait(5):
                raise RuntimeError("Test did not release the fake inventory")
            return self.current

        self.window._preparation_service.detector.side_effect = scan
        try:
            self.window._assign_selected_slot()
            self.assertTrue(started.wait(2))
            self.assertTrue(self.window._storage_job_active())
            self.assertFalse(self.window._assign_slot_button.isEnabled())
            self.assertFalse(self.window._backend_tab.probe_all_button.isEnabled())
            self.window._assign_selected_slot()
            self.window._preparation_service.detector.assert_called_once()
        finally:
            release.set()
            self.fixture.finish()

    def test_review_preserves_cleanup_gates_and_revokes_successful_session_proof(self):
        gate = self.window._probe_cleanup_gate
        gate.begin(self.original[0])  # Disposable RUNNING receipt must survive.
        before = gate.store.path.read_bytes()
        self.window._together_cleanup_blocker = "Unresolved four-member cleanup"
        previous = replace(fixtures.probe_result(1), source_identity="STORAGE-1")
        failed = replace(fixtures.probe_result(2), status="PROBE FAILED",
                         cleanup_status="FAILED to detach", leftover_path="owned.vhdx")
        self.window._vhdx_backend.record_probe(previous)
        self.window._vhdx_backend.record_probe(failed)
        self.window._backend_tab.set_probe_result(previous)
        self.window._assign_selected_slot()
        self.fixture.finish()
        self.assertEqual(gate.store.path.read_bytes(), before)
        self.assertTrue(gate.block_reason())
        self.assertEqual(self.window._together_cleanup_blocker, "Unresolved four-member cleanup")
        self.assertEqual(self.window._vhdx_backend.probe_for_slot(1).status, UNKNOWN)
        self.assertEqual(self.window._vhdx_backend.probe_for_slot(2), failed)
        self.assertFalse(self.window._backend_tab.performance_all_button.isEnabled())
        self.assertFalse(self.window._vhdx_performance_ready(replace(self.current[0], slot=1)))
        for slot, original in enumerate(self.original, 1):
            self.assertEqual(self.store.preparation_reference(slot).container_id, original.container_id)

    def test_confirming_dialog_blocks_operations_and_stale_poll_application(self):
        before_epoch = self.window._inventory_epoch

        def confirm():
            self.assertTrue(self.window._storage_job_active())
            self.assertGreater(self.window._inventory_epoch, before_epoch)
            self.assertFalse(self.window._backend_tab.together_button.isEnabled())
            return QMessageBox.StandardButton.Cancel

        with patch.object(QMessageBox, "exec", side_effect=confirm):
            self.window._assign_selected_slot()
        self.assertFalse(self.window._storage_job_active())

    def test_close_during_review_waits_without_claiming_storage_cleanup(self):
        started, release = threading.Event(), threading.Event()

        def scan():
            started.set()
            if not release.wait(5):
                raise RuntimeError("Test did not release the fake inventory")
            return self.current

        self.window._preparation_service.detector.side_effect = scan
        previous_status = self.window._benchmarks_tab.status.text()
        try:
            self.window._assign_selected_slot()
            self.assertTrue(started.wait(2))
            event = QCloseEvent()
            self.window.closeEvent(event)
            self.assertFalse(event.isAccepted())
            self.assertTrue(self.window._closing)
            self.assertIn("connection review", self.window._status.text())
            self.assertEqual(self.window._benchmarks_tab.status.text(), previous_status)
        finally:
            release.set()
            self.fixture.finish()
        self.assertEqual([d.slot for d in self.store.reconcile(self.current)], [1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
