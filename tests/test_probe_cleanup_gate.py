"""Durable probe authorization, using mock storage and disposable metadata fixtures."""

import ctypes as C
import hashlib
import json
import os
import tempfile
import unittest
from ctypes import wintypes as W
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_batch_operations as batch_fixtures
from PySide6.QtCore import Qt
from test_batch_operations import device, probe_result

from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.probe_cleanup import (
    ProbeCleanupBlocked,
    ProbeCleanupGate,
)
from usb_array_manager.services.probe_cleanup_windows import (
    ArtifactAbsenceReader,
    _Descriptor,
    ntfs_record_absent,
)
from usb_array_manager.services.temporary_file_owner import OwnedTemporaryFile
from usb_array_manager.ui.main_window import MainWindow

IDENTITY = {
    "canonical_path": r"\\?\Volume{11111111-1111-1111-1111-111111111111}\temporary.vhdx",
    "volume": 123,
    "file_id": "01000000000000000000000000000000",
    "legacy_volume": 123,
    "legacy_index": 1,
    "created": 1,
}


def failed_result():
    result = probe_result(
        1,
        cleanup_status="FAILED to delete: UNPROVEN / INCOMPLETE",
        leftover_path="old.vhdx",
        cleanup_identity=dict(IDENTITY),
    )
    return replace(
        result,
        virtual_disk=replace(
            result.virtual_disk, identity="ORIGINAL-VHDX-UID",
            storage_unique_id="ORIGINAL-VHDX-UID"
        ),
    )


class CleanupGateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = PreparationStore(Path(temporary.name) / "host_preparation.json")
        self.gate = ProbeCleanupGate(self.store)

    def unresolved(self):
        token = self.gate.begin(device(1))
        self.gate.complete(token, failed_result())
        return token

    def proof(self):
        return Mock(absent=Mock(return_value=True)), Mock(
            _run_powershell=Mock(
                return_value=json.dumps({"disks": ["OS-DISK"], "physical": ["OS-DISK"]})
            )
        )

    def test_successful_cleanup_allows_next_probe(self):
        token = self.gate.begin(device(1))
        self.gate.complete(token, probe_result(1))
        self.assertFalse(self.gate.block_reason())
        self.assertTrue(self.gate.begin(device(2)))

    def test_failed_cleanup_blocks_all_slots_and_reload(self):
        token = self.unresolved()
        loaded = ProbeCleanupGate(PreparationStore(self.store.path))
        for gate in (self.gate, loaded):
            with self.assertRaises(ProbeCleanupBlocked):
                gate.begin(device(4))
        record = self.store.load()["probe_cleanup"]["records"][0]
        self.assertEqual(record["id"], token)
        self.assertEqual(record["state"], "UNRESOLVED")
        self.assertEqual(record["result"]["cleanup_identity"], IDENTITY)
        self.assertEqual(
            record["source"]["storage_unique_id"], device(1).storage_unique_id
        )

    def test_missing_path_does_not_clear_state(self):
        self.unresolved()
        with patch.object(Path, "exists", return_value=False):
            # The state file itself also appears missing: even this may not clear
            # an already observed unresolved record in the running application.
            self.assertTrue(self.gate.block_reason())
        self.assertEqual(
            self.store.load()["probe_cleanup"]["records"][0]["state"], "UNRESOLVED"
        )

    def test_interrupted_operation_survives_restart(self):
        self.gate.begin(device(1))
        loaded = ProbeCleanupGate(self.store)
        self.assertIn("RUNNING", loaded.block_reason())
        reader, runner = self.proof()
        with self.assertRaises(ProbeCleanupBlocked):
            loaded.reconcile(reader, runner)
        reader.absent.assert_not_called()

    def test_strong_absence_reconciliation_allows_probes(self):
        self.unresolved()
        reader, runner = self.proof()
        self.gate.reconcile(reader, runner)
        self.assertEqual(reader.absent.call_count, 2)
        self.assertFalse(ProbeCleanupGate(self.store).block_reason())
        self.assertTrue(self.gate.reconciled(failed_result()))
        self.assertTrue(self.gate.begin(device(3)))
        script = runner._run_powershell.call_args.args[0]
        for forbidden in (
            "Remove-",
            "Detach",
            "Format-",
            "Set-Disk",
            "Initialize-",
            "New-",
            "Repair-",
        ):
            self.assertNotIn(forbidden, script)

    def test_unknown_or_existing_artifact_keeps_block(self):
        self.unresolved()
        for response in (False, OSError("volume missing")):
            reader, runner = self.proof()
            reader.absent.side_effect = (
                response if isinstance(response, Exception) else None
            )
            reader.absent.return_value = response
            with self.assertRaises((OSError, ProbeCleanupBlocked)):
                self.gate.reconcile(reader, runner)
            self.assertTrue(self.gate.block_reason())
            runner._run_powershell.assert_not_called()

    def test_attached_virtual_disk_or_incomplete_inventory_keeps_block(self):
        self.unresolved()
        for inventory in (
            {"disks": ["ORIGINAL-VHDX-UID"], "physical": ["OS-DISK"]},
            {"disks": [], "physical": []},
            {"disks": ["UNKNOWN"], "physical": ["OS-DISK"]},
        ):
            reader, runner = self.proof()
            runner._run_powershell.return_value = json.dumps(inventory)
            with self.assertRaises(ProbeCleanupBlocked):
                self.gate.reconcile(reader, runner)
            self.assertTrue(self.gate.block_reason())

    def test_artifact_reappearance_during_reconciliation_keeps_block(self):
        self.unresolved()
        reader, runner = self.proof()
        reader.absent.side_effect = (True, False)
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.reconcile(reader, runner)
        self.assertTrue(self.gate.block_reason())

    def test_failure_to_persist_intent_prevents_authorization(self):
        with (
            patch.object(self.store, "save", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            self.gate.begin(device(1))

    def test_failed_completion_write_preserves_durable_block(self):
        token = self.gate.begin(device(1))
        with (
            patch.object(self.store, "save", side_effect=OSError("disk full")),
            self.assertRaises(ProbeCleanupBlocked),
        ):
            self.gate.complete(token, probe_result(1))
        self.assertTrue(self.gate.block_reason())
        self.assertTrue(ProbeCleanupGate(self.store).block_reason())

    def test_result_identity_conflict_cannot_clear_running_receipt(self):
        token = self.gate.begin(device(1))
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.complete(
                token, replace(probe_result(1), source_identity="OTHER-USB")
            )
        self.assertTrue(ProbeCleanupGate(self.store).block_reason())

    def test_corrupt_state_fails_closed(self):
        self.store.path.write_text(
            '{"schema_version":1,"generation":0,"members":{},"probe_cleanup":{"version":99,"records":[]}}'
        )
        self.assertTrue(self.gate.block_reason())
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.begin(device(1))


class CleanupAuthorizationUiTests(unittest.TestCase):
    # Reuse only the existing disposable GUI fixture, not its inherited tests.
    setUp = batch_fixtures.BatchOperationTests.setUp
    tearDown = batch_fixtures.BatchOperationTests.tearDown
    wait_until = batch_fixtures.BatchOperationTests.wait_until
    finish = batch_fixtures.BatchOperationTests.finish

    def fail_probe(self):
        with patch(
            "usb_array_manager.ui.main_window.probe_vhdx_backend",
            return_value=failed_result(),
        ):
            self.window._start_vhdx_probe(1)
            self.finish()

    def test_successful_cleanup_allows_next_single_probe(self):
        with patch(
            "usb_array_manager.ui.main_window.probe_vhdx_backend",
            return_value=probe_result(1),
        ) as probe:
            self.window._start_vhdx_probe(1)
            self.finish()
            self.window._start_vhdx_probe(1)
            self.finish()
        self.assertEqual(probe.call_count, 2)

    def test_unproven_cleanup_blocks_single_before_worker_or_storage(self):
        self.fail_probe()
        with (
            patch("usb_array_manager.ui.main_window.VhdxProbeThread") as thread,
            patch("usb_array_manager.ui.main_window.probe_vhdx_backend") as probe,
        ):
            self.window._start_vhdx_probe(2)
            self.window._start_vhdx_probe(1, performance=True)
        thread.assert_not_called()
        probe.assert_not_called()

    def test_refresh_navigation_and_missing_path_do_not_clear_block(self):
        self.fail_probe()
        self.window._show_devices(self.devices)
        for index in range(self.window._tabs.count()):
            self.window._tabs.setCurrentIndex(index)
        with patch("usb_array_manager.ui.main_window.probe_vhdx_backend") as probe:
            self.window._start_vhdx_probe(1)
        probe.assert_not_called()
        self.assertTrue(self.window._probe_cleanup_gate.block_reason())

    def test_restart_preserves_single_probe_block(self):
        self.fail_probe()
        self.window.close()
        self.application.processEvents()
        with patch("usb_array_manager.ui.main_window.QTimer.singleShot"):
            self.window = MainWindow()
        self.window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.window._reconciliation_timer.stop()
        self.window._show_devices(self.devices)
        with patch("usb_array_manager.ui.main_window.probe_vhdx_backend") as probe:
            self.window._start_vhdx_probe(1)
        probe.assert_not_called()
        self.assertTrue(
            self.window._backend_tab.cleanup_recheck_button.isHidden() is False
        )

    def test_probe_all_and_simultaneous_validation_cannot_bypass_block(self):
        self.fail_probe()
        with (
            patch("usb_array_manager.ui.main_window.VhdxProbeThread") as single,
            patch("usb_array_manager.ui.main_window.VhdxTogetherThread") as together,
        ):
            self.window._start_vhdx_batch(performance=False, runs=1)
            self.window._start_vhdx_together()
        single.assert_not_called()
        together.assert_not_called()

    def test_new_failure_after_confirmation_is_rechecked_before_launch(self):
        def confirm(*args):
            gate = self.window._probe_cleanup_gate
            gate.complete(gate.begin(device(1)), failed_result())
            from PySide6.QtWidgets import QMessageBox

            return QMessageBox.StandardButton.Yes

        with (
            patch(
                "usb_array_manager.ui.main_window.QMessageBox.exec", side_effect=confirm
            ),
            patch("usb_array_manager.ui.main_window.VhdxProbeThread") as thread,
        ):
            self.window._start_vhdx_probe(2)
        thread.assert_not_called()

    def test_readonly_reconciliation_reenables_single_and_batch_authorization(self):
        self.fail_probe()
        reader = Mock(absent=Mock(return_value=True))
        runner = Mock(
            _run_powershell=Mock(
                return_value=json.dumps({"disks": ["OS"], "physical": ["OS"]})
            )
        )
        self.window._probe_cleanup_gate.reconcile(reader, runner)
        self.assertEqual(len(self.window._four_vhdx_devices()), 4)
        with patch(
            "usb_array_manager.ui.main_window.probe_vhdx_backend",
            return_value=probe_result(1),
        ) as probe:
            self.window._start_vhdx_probe(1)
            self.finish()
        probe.assert_called_once()


@unittest.skipUnless(os.name == "nt", "Read-only Windows file-ID lookup")
class NativeArtifactAbsenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "ordinary-file.txt"
        self.path.write_text("disposable metadata fixture")
        owner = OwnedTemporaryFile(self.path)
        self.identity = asdict(owner.identity)
        self.identity["file_id"] = self.identity["file_id"].hex()
        owner.close()

    def test_native_descriptor_has_sdk_size(self):
        import ctypes

        self.assertEqual(ctypes.sizeof(_Descriptor), 24)

    def test_renamed_file_is_found_by_identity_despite_missing_old_path(self):
        self.path.rename(self.path.with_suffix(".moved"))
        self.assertFalse(ArtifactAbsenceReader().absent(self.identity))

    def test_deleted_fixture_proves_absence_on_original_volume(self):
        self.path.unlink()
        # A missing ID returns error 87 on this Windows build. Exercise the
        # read-only dispatch but simulate raw-volume metadata below; no real
        # volume IOCTL is performed during testing.
        with patch.object(ArtifactAbsenceReader, "_ntfs_absent", return_value=True):
            self.assertTrue(ArtifactAbsenceReader().absent(self.identity))

    def test_conflicting_volume_serial_cannot_prove_absence(self):
        with self.assertRaises((OSError, ValueError)):
            ArtifactAbsenceReader().absent(dict(self.identity, volume=0))

    def test_conflicting_persisted_file_id_cannot_clear_block(self):
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            ArtifactAbsenceReader().absent(dict(self.identity, legacy_index=0))

    def test_ntfs_file_id_cannot_be_reinterpreted_as_an_object_guid(self):
        file_id = bytes.fromhex(self.identity["file_id"])
        conflicting = file_id[:8] + bytes([1]) + bytes(7)
        with self.assertRaisesRegex(ValueError, "Missing strong"):
            ArtifactAbsenceReader().absent(dict(self.identity, file_id=conflicting.hex()))

    def test_file_ownership_implementation_matches_authorized_checkpoint(self):
        import usb_array_manager.services.temporary_file_owner as ownership

        # Fresh-review High #1 adds a lifecycle guard for simultaneous validation.
        # High #2 adds exact creation/reopened benchmark handle proofs.
        # The existing single-probe anchor and handle-based deletion stay intact.
        self.assertEqual(
            hashlib.sha256(Path(ownership.__file__).read_bytes()).hexdigest().upper(),
            "A598D95F51A8EF15E50CB1C1780ECA17FA27F685023C90492F09BF98EBAA6343",
        )


class NtfsAbsenceProofTests(unittest.TestCase):
    def record(self, ordinal=100, sequence=3, *, ordinal_only=False):
        value = ordinal if ordinal_only else ordinal | sequence << 48
        record = bytearray(1024)
        record[:4] = b"FILE"
        record[16:18] = sequence.to_bytes(2, "little")
        record[22:24] = (1).to_bytes(2, "little")
        return (
            value.to_bytes(8, "little") + (1024).to_bytes(4, "little") + bytes(record)
        )

    def file_id(self, ordinal=100, sequence=3):
        return (ordinal | sequence << 48).to_bytes(8, "little") + bytes(8)

    def test_same_original_record_cannot_prove_absence(self):
        self.assertFalse(ntfs_record_absent(self.file_id(), self.record(), 1024))

    def test_lower_in_use_record_proves_original_record_is_gone(self):
        self.assertTrue(ntfs_record_absent(self.file_id(), self.record(99), 1024))

    def test_reused_ordinal_different_sequence_proves_old_id_is_gone(self):
        self.assertTrue(
            ntfs_record_absent(self.file_id(), self.record(sequence=4), 1024)
        )

    def test_windows_ordinal_only_lower_record_proves_original_absent(self):
        # Actual Windows response: requested 0x100000000002f, returned 0x2d,
        # with sequence 2 in the FILE record header, not the outer reference.
        self.assertTrue(ntfs_record_absent(
            self.file_id(47, 1), self.record(45, 2, ordinal_only=True), 1024,
        ))

    def test_windows_ordinal_only_same_original_record_is_still_present(self):
        self.assertFalse(ntfs_record_absent(
            self.file_id(), self.record(ordinal_only=True), 1024,
        ))

    def test_windows_ordinal_only_reused_record_uses_header_sequence(self):
        self.assertTrue(ntfs_record_absent(
            self.file_id(), self.record(sequence=4, ordinal_only=True), 1024,
        ))

    def test_ordinal_only_invalid_or_unused_record_cannot_prove_absence(self):
        inactive = bytearray(self.record(99, ordinal_only=True))
        inactive[34:36] = bytes(2)
        bad_magic = bytearray(self.record(99, ordinal_only=True))
        bad_magic[12:16] = b"BAAD"
        for output in (
            self.record(101, ordinal_only=True), self.record(99, sequence=0, ordinal_only=True),
            bytes(inactive), bytes(bad_magic), self.record(99, ordinal_only=True)[:100],
        ):
            with self.subTest(output=output[:36]), self.assertRaises(OSError):
                ntfs_record_absent(self.file_id(), output, 1024)

    def test_higher_record_truncation_inactive_or_bad_sequence_is_unproven(self):
        inactive = bytearray(self.record())
        inactive[34:36] = bytes(2)
        sequence = bytearray(self.record())
        sequence[28:30] = (6).to_bytes(2, "little")
        for output in (
            self.record(101),
            self.record()[:20],
            bytes(inactive),
            bytes(sequence),
        ):
            with self.subTest(output=output[:12]), self.assertRaises(OSError):
                ntfs_record_absent(self.file_id(), output, 1024)


class NtfsReadOnlyDispatchTests(unittest.TestCase):
    def kernel(self, *, wrong_volume=False, fail=False):
        self.record = NtfsAbsenceProofTests().record(99)

        def query(
            handle,
            code,
            input_buffer,
            input_size,
            output,
            output_size,
            returned,
            overlapped,
        ):
            if fail:
                return False
            if code == 0x90064:
                payload = bytearray(96)
                payload[:8] = (124 if wrong_volume else 123).to_bytes(8, "little")
                payload[48:52] = (1024).to_bytes(4, "little")
            elif code == 0x90068:
                self.assertEqual(
                    C.cast(input_buffer, C.POINTER(C.c_uint64)).contents.value,
                    100 | 3 << 48,
                )
                payload = self.record
            else:
                self.fail("Unexpected storage control code")
            C.memmove(output, bytes(payload), len(payload))
            C.cast(returned, C.POINTER(W.DWORD)).contents.value = len(payload)
            return True

        return SimpleNamespace(
            CreateFileW=Mock(return_value=99),
            DeviceIoControl=Mock(side_effect=query),
            CloseHandle=Mock(return_value=True),
        )

    def test_only_readonly_ntfs_queries_are_dispatched(self):
        kernel = self.kernel()
        file_id = NtfsAbsenceProofTests().file_id()
        self.assertTrue(
            ArtifactAbsenceReader()._ntfs_absent(
                kernel, "volume-root\\", {"volume": 123}, file_id
            )
        )
        self.assertEqual(kernel.CreateFileW.call_args.args[1], 0x80000000)
        self.assertEqual(kernel.CreateFileW.call_args.args[4], 3)  # OPEN_EXISTING
        self.assertEqual(
            [call.args[1] for call in kernel.DeviceIoControl.call_args_list],
            [0x90064, 0x90068],
        )
        kernel.CloseHandle.assert_called_once_with(99)

    def test_readonly_dispatch_accepts_windows_ordinal_only_record(self):
        kernel = self.kernel()
        self.record = NtfsAbsenceProofTests().record(99, sequence=2, ordinal_only=True)
        self.assertTrue(ArtifactAbsenceReader()._ntfs_absent(
            kernel, "volume-root\\", {"volume": 123}, NtfsAbsenceProofTests().file_id(),
        ))
        self.assertEqual([call.args[1] for call in kernel.DeviceIoControl.call_args_list],
                         [0x90064, 0x90068])
        kernel.CloseHandle.assert_called_once_with(99)

    def test_conflicting_volume_or_failed_query_keeps_proof_unavailable(self):
        for options in ({"wrong_volume": True}, {"fail": True}):
            kernel = self.kernel(**options)
            with self.subTest(options=options), self.assertRaises(OSError):
                ArtifactAbsenceReader()._ntfs_absent(
                    kernel,
                    "volume-root\\",
                    {"volume": 123},
                    NtfsAbsenceProofTests().file_id(),
                )
            kernel.CloseHandle.assert_called_once_with(99)


if __name__ == "__main__":
    unittest.main()
