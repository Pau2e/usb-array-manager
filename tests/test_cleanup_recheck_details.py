"""Read-only cleanup diagnostics never manufacture recovery authorization."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from test_batch_operations import device
from test_probe_cleanup_gate import failed_result
from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.probe_cleanup import ProbeCleanupBlocked, ProbeCleanupGate


class CleanupRecheckDetailsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = PreparationStore(Path(directory.name) / "state.json")
        self.gate = ProbeCleanupGate(self.store)
        self.reader = Mock(absent=Mock(return_value=True))
        self.runner = Mock(_run_powershell=Mock(return_value=json.dumps(
            {"disks": ["OS-DISK"], "physical": ["OS-DISK"]}
        )))

    def save_unresolved(self, result=None):
        token = self.gate.begin(device(1), performance=True)
        self.gate.complete(token, result or failed_result())
        return token

    def test_legacy_preconfirmation_failure_explains_missing_receipt_without_queries(self):
        result = replace(
            failed_result(), virtual_disk=None,
            cleanup_attachment_identity={
                "image_id": "22199750-8a32-4216-a154-9f86f26b3506",
                "attachment_verified": False,
            },
            diagnostic_details="Historical log: Disk 8; UniqueId=6002248050971922328A9F86F26B3506",
        )
        token = self.save_unresolved(result)
        before = self.store.path.read_bytes()
        with self.assertRaises(ProbeCleanupBlocked) as caught:
            self.gate.reconcile(self.reader, self.runner)
        text = str(caught.exception)
        for fragment in ("receipt is incomplete", "Slot: 1", token,
                         "Storage UniqueId: missing", "attachment confirmation: not confirmed",
                         "Live file/disk absence was not checked", "cannot reconstruct",
                         "does not detach or delete", result.leftover_path):
            self.assertIn(fragment, text)
        self.reader.absent.assert_not_called()
        self.runner._run_powershell.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertTrue(ProbeCleanupGate(self.store).block_reason())

    def test_native_or_attachment_identity_cannot_replace_missing_original_disk_receipt(self):
        result = replace(failed_result(), virtual_disk=None, cleanup_attachment_identity={
            "attachment_verified": True, "disk_unique_id": "ORIGINAL-VHDX-UID",
            "image_id": "22199750-8a32-4216-a154-9f86f26b3506",
        })
        self.save_unresolved(result)
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.reconcile(self.reader, self.runner)
        self.reader.absent.assert_not_called()
        self.runner._run_powershell.assert_not_called()

    def test_read_failure_includes_original_record_and_preserves_bytes(self):
        token = self.save_unresolved()
        before = self.store.path.read_bytes()
        self.reader.absent.side_effect = OSError("Original volume unavailable")
        with self.assertRaises(ProbeCleanupBlocked) as caught:
            self.gate.reconcile(self.reader, self.runner)
        self.assertIn("Original volume unavailable", str(caught.exception))
        self.assertIn(token, str(caught.exception))
        self.assertIn("Next step:", str(caught.exception))
        self.runner._run_powershell.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_truthy_nonboolean_file_absence_is_not_proof(self):
        self.save_unresolved()
        before = self.store.path.read_bytes()
        for value in (1, "true", {"absent": True}, None, False):
            with self.subTest(value=value):
                self.reader.absent.return_value = value
                with self.assertRaises(ProbeCleanupBlocked):
                    self.gate.reconcile(self.reader, self.runner)
                self.assertEqual(self.store.path.read_bytes(), before)
        self.runner._run_powershell.assert_not_called()

    def test_second_absence_check_must_also_be_true(self):
        self.save_unresolved()
        before = self.store.path.read_bytes()
        self.reader.absent.side_effect = [True, "true"]
        with self.assertRaisesRegex(ProbeCleanupBlocked, "absence changed"):
            self.gate.reconcile(self.reader, self.runner)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_malformed_inventory_reports_failure_without_commit(self):
        self.save_unresolved()
        before = self.store.path.read_bytes()
        for value in ([], None, "invalid", {"disks": [], "physical": []}):
            with self.subTest(value=value):
                self.runner._run_powershell.return_value = json.dumps(value)
                with self.assertRaisesRegex(ProbeCleanupBlocked, "inventory is unproven"):
                    self.gate.reconcile(self.reader, self.runner)
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_invalid_operation_receipt_is_actionable_and_never_queries(self):
        token = self.save_unresolved()
        data = self.store.load()
        data["probe_cleanup"]["records"][0]["result"] = ["invalid"]
        self.store.save(data)
        before = self.store.path.read_bytes()
        with self.assertRaises(ProbeCleanupBlocked) as caught:
            self.gate.reconcile(self.reader, self.runner)
        self.assertIn("operation receipt is invalid", str(caught.exception))
        self.assertIn(token, str(caught.exception))
        self.assertEqual(self.store.path.read_bytes(), before)
        self.reader.absent.assert_not_called()

    def test_progress_reports_real_stages_and_noop_does_not_rewrite_state(self):
        self.save_unresolved()
        progress = Mock()
        self.gate.reconcile(self.reader, self.runner, progress=progress)
        messages = [call.args[0] for call in progress.call_args_list]
        self.assertEqual(len(messages), 5)
        self.assertIn("receipt 1/1", messages[0])
        self.assertIn("file ID", messages[1])
        self.assertIn("Windows", messages[2])
        self.assertIn("after Windows", messages[3])
        self.assertIn("Saving verified", messages[4])
        before = self.store.path.read_bytes()
        self.reader.reset_mock()
        self.runner.reset_mock()
        message = self.gate.reconcile(self.reader, self.runner)
        self.assertIn("No live absence check was needed", message)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.reader.absent.assert_not_called()
        self.runner._run_powershell.assert_not_called()


if __name__ == "__main__":
    unittest.main()
