"""Real performance orchestration with tiny PC files and fake storage dispatch."""

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from probe_attachment_fakes import FakeProbeNative
from test_vhdx_probe import FakeRunner, device

from usb_array_manager.models.raid_backend import PROBE_FAILED, SUPPORTED
from usb_array_manager.models.vhdx_probe import VhdxBenchmarkComparison
from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.probe_attachment import ProbeAttachment
from usb_array_manager.services.probe_cleanup import ProbeCleanupBlocked, ProbeCleanupGate
from usb_array_manager.services.temporary_file_owner import OwnedTemporaryFile
from usb_array_manager.services.vhdx_probe import (
    DiskPartVhdxRunner, TEST_FOLDER_NAME, VhdxProbeError, probe_vhdx_backend,
)


@unittest.skipUnless(os.name == "nt", "Handle ownership on disposable Windows files")
class PerformanceAttachmentLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / TEST_FOLDER_NAME / "probe-performance-owned.vhdx"
        self.runner = DiskPartVhdxRunner()
        self.runner.created_size = 8192 * 1024**2
        self.native = FakeProbeNative(self.runner, self.path)
        self.disk = replace(
            FakeRunner().attach(self.path, prepare_filesystem=False),
            size_bytes=self.runner.created_size, size_is_exact=True,
        )
        self.attachment = None
        self.queries = []
        self.runner._enumerate_disks = Mock(side_effect=[{}, {42: self.disk}])
        self.runner._inspect_attached_storage_disk = Mock(return_value=self.disk)
        self.runner._run_powershell = Mock(side_effect=AssertionError("No real storage queries"))
        self.runner.detach = Mock(side_effect=AssertionError("No pathname detach"))

        def diskpart(commands):
            self.assertIn("maximum=8192 type=expandable", commands[0])
            self.assertEqual(commands[2], "attach vdisk")
            self.path.write_bytes(b"tiny simulated VHDX")
            self.native.attached = True
            return "created and attached"

        def query(path, expected, operation):
            self.queries.append((dict(expected), operation))
            return {
                **{key: value for key, value in expected.items() if key != "attachment_verified"},
                "image_id": self.native.image_id,
                "disk_unique_id": self.native.unique_id,
                "disk_number": self.native.number,
                "disk_object_id": "DISK", "physical_object_id": "PHYSICAL",
            }

        def detach(handle, flags, provider):
            self.assertIs(handle, self.native.handle)
            self.assertEqual((flags, provider), (0, 0))
            self.native.detaches.append(handle)
            self.native.attached = False
            return 0

        capture = self.runner.capture_probe_attachment

        def remember(path, owner):
            self.attachment = capture(path, owner)
            return self.attachment

        self.native.virtual.DetachVirtualDisk = detach
        self.runner._run_diskpart = Mock(side_effect=diskpart)
        self.runner._query_write_target = Mock(side_effect=query)
        self.runner.capture_probe_attachment = remember
        self.runner._prepare_filesystem = Mock(side_effect=self.prepare)

    def prepare(self, path):
        self.assertEqual(path, self.path)
        self.assertTrue(self.attachment.receipt["attachment_verified"])
        self.assertIs(self.attachment.handle, self.native.handle)
        # The initial write target must include the original native/file proof,
        # not only the Storage UniqueId returned by the capability query.
        expected, operation = self.queries[-1]
        self.assertEqual(expected["image_id"], self.attachment.image["image_id"])
        self.assertEqual(expected["file_index"], self.attachment.owner.identity.legacy_index)
        self.assertIn("performance-capture", operation)
        return "V:\\"

    def probe(self, **patches):
        with (
            patch("usb_array_manager.services.vhdx_probe.HostWriteTarget",
                  return_value=SimpleNamespace(root=self.root, revalidate=lambda: None)),
            patch("usb_array_manager.services.production_windows.WindowsProductionRunner", return_value=self.native),
            patch("usb_array_manager.services.vhdx_probe._benchmark_comparison",
                  return_value=VhdxBenchmarkComparison(100, 50, 40, 95, 45, 36)) as benchmark,
        ):
            result = probe_vhdx_backend(
                device(), performance=True, runner=self.runner, root=self.root,
                elevation_checker=lambda: True, name_factory=lambda: "performance-owned",
            )
        self.benchmark = benchmark
        return result

    def assert_journal(self, result, state):
        store = PreparationStore(self.root / "isolated-state.json")
        gate = ProbeCleanupGate(store)
        ticket = gate.begin(device(), performance=True)
        gate.complete(ticket, result)
        reloaded = ProbeCleanupGate(PreparationStore(store.path))
        self.assertEqual(store.load()["probe_cleanup"]["records"][0]["state"], state)
        if state == "UNRESOLVED":
            with self.assertRaises(ProbeCleanupBlocked):
                reloaded.require_clear()

    def test_confirmed_original_attachment_precedes_performance_writes(self):
        result = self.probe()
        self.assertEqual(result.status, SUPPORTED)
        self.runner._prepare_filesystem.assert_called_once()
        self.benchmark.assert_called_once()
        self.assertEqual(self.native.detaches, [self.native.handle])
        self.assertFalse(self.path.exists())
        self.assertTrue(result.cleanup_attachment_identity["attachment_verified"])
        self.assert_journal(result, "RESOLVED")

    def test_prepare_failure_retains_disk_receipt_and_cleans_only_original(self):
        def fail(path):
            self.prepare(path)
            raise VhdxProbeError("simulated format failure")

        self.runner._prepare_filesystem.side_effect = fail
        result = self.probe()
        self.assertEqual(result.status, PROBE_FAILED)
        self.assertIsNotNone(result.virtual_disk)
        self.assertIn("Attached as Disk 42; detached", result.attach_status)
        self.assertTrue(result.cleanup_attachment_identity["attachment_verified"])
        self.assertEqual(result.cleanup_status, "Detached and temporary file deleted")
        self.assertEqual(self.native.detaches, [self.native.handle])
        self.assertFalse(self.path.exists())
        self.benchmark.assert_not_called()
        self.assert_journal(result, "RESOLVED")

    def test_data_write_guid_change_during_prepare_keeps_stable_owned_cleanup(self):
        original = self.native.image_id

        def write_data(path):
            self.prepare(path)
            self.native.data_write_id = "dfb305d2-dfb9-4c10-be53-5fd5f87c255f"
            return "V:\\"

        self.runner._prepare_filesystem.side_effect = write_data
        result = self.probe()
        self.assertEqual(result.status, SUPPORTED)
        self.assertEqual(result.cleanup_attachment_identity["image_id"], original)
        self.assertEqual(result.cleanup_attachment_identity["image_id_kind"], "VHDX_VIRTUAL_DISK_ID")
        self.assertEqual(self.native.detaches, [self.native.handle])
        self.assertFalse(self.path.exists())
        self.benchmark.assert_called_once()
        self.assert_journal(result, "RESOLVED")

    def test_conflicting_identity_before_confirmation_gets_zero_writes_or_cleanup(self):
        def conflicting(disk):
            self.native.image_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            return disk

        self.runner._inspect_attached_storage_disk.side_effect = conflicting
        with patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe()
        self.runner._prepare_filesystem.assert_not_called()
        self.benchmark.assert_not_called()
        delete.assert_not_called()
        self.assertEqual(self.native.detaches, [])
        self.assertFalse(result.cleanup_attachment_identity["attachment_verified"])
        self.assertIn("identity not yet confirmed", result.attach_status)
        self.assertEqual(self.path.read_bytes(), b"tiny simulated VHDX")
        self.assert_journal(result, "UNRESOLVED")

    def test_real_identity_change_during_prepare_never_detaches_or_deletes_foreign(self):
        def changed(path):
            self.prepare(path)
            self.native.image_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            raise VhdxProbeError("VHDX target identity changed: image_id")

        self.runner._prepare_filesystem.side_effect = changed
        with patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe()
        self.assertEqual(result.status, PROBE_FAILED)
        self.assertIsNotNone(result.virtual_disk)
        self.assertTrue(result.cleanup_attachment_identity["attachment_verified"])
        self.assertNotEqual(result.cleanup_attachment_identity["image_id"], self.native.image_id)
        self.assertEqual(self.native.detaches, [])
        delete.assert_not_called()
        self.benchmark.assert_not_called()
        self.assertTrue(self.path.exists())
        self.assert_journal(result, "UNRESOLVED")

    def test_lost_retained_handle_after_confirmation_blocks_all_performance_writes(self):
        confirm = ProbeAttachment.confirm

        def lose_handle(attachment, disk):
            confirm(attachment, disk)
            attachment.close()

        with patch.object(ProbeAttachment, "confirm", lose_handle), patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe()
        self.runner._prepare_filesystem.assert_not_called()
        self.benchmark.assert_not_called()
        self.assertEqual(self.native.detaches, [])
        delete.assert_not_called()
        self.assertIn("Original virtual-disk handle is unavailable", result.diagnostic_details)
        self.assert_journal(result, "UNRESOLVED")

    def test_unconfirmed_receipt_cannot_enter_performance_preparation(self):
        attachment = SimpleNamespace(owner=SimpleNamespace(path=self.path), receipt={"attachment_verified": False})
        with self.assertRaisesRegex(VhdxProbeError, "confirmed attachment receipt"):
            self.runner.prepare_performance_filesystem(self.path, self.disk, attachment)
        self.runner._prepare_filesystem.assert_not_called()
        self.runner._query_write_target.assert_not_called()
