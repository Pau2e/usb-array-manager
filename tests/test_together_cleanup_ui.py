"""Durable four-member cleanup across worker/UI boundaries; storage I/O is fake."""

import json
import threading
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

import test_batch_operations as batch
from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate


class TogetherCleanupIntegrationTests(unittest.TestCase):
    def setUp(self):
        # Compose the existing isolated-window fixture without rediscovering its
        # test methods or exposing any actual user state to this test module.
        self.fixture = batch.BatchOperationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.window = self.fixture.window
        self.gate = self.window._probe_cleanup_gate
        self.store = self.gate.store

    def records(self):
        return self.store.load()["probe_cleanup"]["records"]

    def run_validation(self, outcome):
        with patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together", return_value=outcome):
            self.window._start_vhdx_together()
            self.fixture.finish()

    def failed_result(self):
        result = self.fixture.together_result()
        failed = replace(result.members[1], status="CLEANUP FAILED",
                         cleanup_status="FAILED: UNPROVEN / INCOMPLETE: detach failed",
                         leftover_path=result.members[1].vhdx_path, may_remain_attached=True)
        return replace(result, status="FAILED", members=(result.members[0], failed, *result.members[2:]))

    def assert_blocked_ui(self):
        tab = self.window._backend_tab
        self.assertIn("Production prerequisites: BLOCKED", tab.explanation.text())
        self.assertNotIn("Production prerequisites: READY", tab.explanation.text())
        self.assertFalse(tab.probe_button.isEnabled())
        self.assertFalse(tab.probe_all_button.isEnabled())
        self.assertFalse(tab.together_button.isEnabled())

    def test_four_running_receipts_are_durable_before_worker_executes(self):
        observed = []

        def validate(_devices, **_kwargs):
            reopened = PreparationStore(self.store.path).load()["probe_cleanup"]["records"]
            observed.extend((r["source"]["slot"], r["state"]) for r in reopened)
            return self.fixture.together_result()

        with patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together", side_effect=validate):
            self.window._start_vhdx_together()
            self.fixture.finish()
        self.assertEqual(observed, [(slot, "RUNNING") for slot in range(1, 5)])
        self.assertEqual({r["state"] for r in self.records()}, {"RESOLVED"})

    def test_worker_checkpoint_is_durable_and_cannot_publish_ready_early(self):
        saved = []

        def validate(_devices, **kwargs):
            result = self.fixture.together_result()
            kwargs["receipt"](replace(result.members[0], status="ATTACHED", cleanup_status="Pending"))
            saved.append(PreparationStore(self.store.path).load()["probe_cleanup"]["records"][0])
            return result

        with patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together", side_effect=validate):
            self.window._start_vhdx_together()
            self.fixture.finish()
        self.assertEqual(saved[0]["state"], "RUNNING")
        self.assertEqual(saved[0]["result"]["cleanup_identity"], self.fixture.together_result().members[0].cleanup_identity)
        self.assertEqual(saved[0]["result"]["cleanup_attachment_identity"]["disk_unique_id"], "VHDX-1")
        self.assertFalse(self.gate.block_reason())

    def test_successful_cleanup_allows_next_simultaneous_validation(self):
        with patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together", return_value=self.fixture.together_result()) as validate:
            for _ in range(2):
                self.window._start_vhdx_together()
                self.fixture.finish()
        self.assertEqual(validate.call_count, 2)
        self.assertEqual(len(self.records()), 8)
        self.assertEqual({r["state"] for r in self.records()}, {"RESOLVED"})
        self.assertFalse(self.gate.block_reason())
        self.assertTrue(self.window._backend_tab.together_button.isEnabled())

    def test_one_unresolved_member_blocks_all_probe_dispatch_after_gate_reload(self):
        self.run_validation(self.failed_result())
        self.assertEqual([r["state"] for r in self.records()], ["RESOLVED", "UNRESOLVED", "RESOLVED", "RESOLVED"])
        # Remove transient UI memory and reload the gate to require the saved
        # receipt itself, rather than the old modal, to enforce this block.
        self.window._probe_cleanup_gate = ProbeCleanupGate(PreparationStore(self.store.path))
        self.window._together_cleanup_blocker = ""
        self.window._active_together_receipts = None
        with patch("usb_array_manager.ui.main_window.probe_vhdx_backend") as probe, patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together") as together:
            self.window._start_vhdx_probe(1)
            self.window._start_vhdx_batch(performance=False, runs=1)
            self.window._start_vhdx_together()
            self.fixture.finish()
        probe.assert_not_called()
        together.assert_not_called()
        self.assert_blocked_ui()

    def test_refresh_and_navigation_do_not_erase_failed_cleanup(self):
        self.run_validation(self.failed_result())
        before = self.store.path.read_bytes()
        for _ in range(2):
            self.window._show_devices(self.fixture.devices)
            self.window._refresh_backend_assessments(set())
            self.window._backend_tab.backend_selector.setCurrentText(self.window._vhdx_backend.name)
            self.fixture.application.processEvents()
            self.assert_blocked_ui()
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_begin_persistence_failure_starts_no_worker(self):
        with patch.object(self.store, "save", side_effect=OSError("write-ahead disk full")), patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together") as validate:
            self.window._start_vhdx_together()
            self.fixture.application.processEvents()
        validate.assert_not_called()
        self.assertIsNone(self.window._together_thread)
        self.assertFalse(self.window._storage_job_active())
        self.assertIn("write-ahead disk full", self.window._logs_tab.output.toPlainText())

    def test_completion_persistence_failure_preserves_running_and_never_reports_ready(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def validate(_devices, **_kwargs):
            started.set()
            if not release.wait(10):
                raise RuntimeError("Test worker timed out")
            return self.fixture.together_result()

        with patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together", side_effect=validate):
            self.window._start_vhdx_together()
            self.fixture.wait_until(started.is_set)
            before = self.store.path.read_bytes()
            with patch.object(self.store, "save", side_effect=OSError("completion disk full")):
                release.set()
                self.fixture.finish()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual({r["state"] for r in self.records()}, {"RUNNING"})
        self.assertIn("FAILED", self.window._backend_tab.batch_summary.text())
        self.assertIn("completion disk full", self.window._backend_tab.batch_summary.text())
        self.assertTrue(ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())
        self.assert_blocked_ui()

    def test_unexpected_worker_failure_keeps_durable_running_block(self):
        with patch("usb_array_manager.ui.vhdx_together_worker.validate_vhdxs_together", side_effect=RuntimeError("worker interrupted")):
            self.window._start_vhdx_together()
            self.fixture.finish()
        self.assertEqual({r["state"] for r in self.records()}, {"RUNNING"})
        self.assertIn("worker interrupted", self.window._together_cleanup_blocker)
        self.assertIn("RUNNING", ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())
        self.assert_blocked_ui()

    def test_host_validation_callback_cannot_restore_ready_after_persistence_failure(self):
        original = self.fixture.together_result()
        with patch.object(self.gate, "complete_together", side_effect=OSError("cleanup receipt cannot be saved")):
            self.run_validation(original)
        # Both signal subscribers receive the worker's original object. The
        # second must honor the first subscriber's durable-failure decision.
        self.window._host_validation_completed(original)
        progress = self.window._backend_tab.host_preparation.progress.text()
        self.assertNotIn("finished: READY", progress)
        self.assertTrue("BLOCKED" in progress or "FAILED" in progress, progress)
        self.assertEqual({r["state"] for r in self.records()}, {"RUNNING"})
        self.assert_blocked_ui()

    def test_strong_readonly_reconciliation_clears_recorded_memory_and_ui_block(self):
        self.run_validation(self.failed_result())
        reader = Mock(absent=Mock(return_value=True))
        runner = Mock(_run_powershell=Mock(return_value=json.dumps({
            "disks": ["OS-DISK"], "physical": ["OS-DISK"],
        })))
        message = self.gate.reconcile(reader, runner)
        self.window._cleanup_rechecked(message)
        self.assertEqual(reader.absent.call_count, 2)
        self.assertFalse(self.window._together_cleanup_blocker)
        self.assertIsNone(self.window._active_together_receipts)
        self.assertFalse(self.gate.block_reason())
        self.assertTrue(self.window._backend_tab.together_button.isEnabled())
        self.assertTrue(self.window._backend_tab.cleanup_recheck_button.isHidden())
        self.assertNotIn("Temporary VHDX cleanup", self.window._backend_tab.requirements.toPlainText())

    def test_clean_unrelated_journal_cannot_clear_unrecorded_legacy_failure(self):
        self.window._together_cleanup_blocker = "Legacy artifact remains unproven"
        self.window._active_together_receipts = None
        self.window._update_cleanup_ui()
        self.window._cleanup_rechecked("Other records reconciled")
        self.assertEqual(self.window._together_cleanup_blocker, "Legacy artifact remains unproven")
        self.assert_blocked_ui()


if __name__ == "__main__":
    unittest.main()
