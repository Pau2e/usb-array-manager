"""Single-probe detach ownership: disposable local files and simulated storage."""

import json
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
from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.probe_attachment import ProbeAttachment
from usb_array_manager.services.probe_cleanup import (
    ProbeCleanupBlocked,
    ProbeCleanupGate,
)
from usb_array_manager.services.temporary_file_owner import (
    FileOwnershipError,
    OwnedTemporaryFile,
)
from usb_array_manager.services.vhdx_probe import (
    TEST_FOLDER_NAME,
    DiskPartVhdxRunner,
    VhdxProbeError,
    VhdxProbeSettings,
    probe_vhdx_backend,
)


@unittest.skipUnless(
    os.name == "nt", "Native identity checks on disposable Windows files"
)
class ProbeDetachOwnershipTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        host = patch(
            "usb_array_manager.services.vhdx_probe.HostWriteTarget",
            return_value=SimpleNamespace(root=self.root, revalidate=lambda: None),
        )
        host.start()
        self.addCleanup(host.stop)

    def probe(self, runner, before_cleanup=None):
        confirm = ProbeAttachment.confirm

        def confirmed(attachment, disk):
            confirm(attachment, disk)
            if before_cleanup is not None:
                before_cleanup(attachment)

        with patch.object(ProbeAttachment, "confirm", confirmed):
            return probe_vhdx_backend(
                device(),
                runner=runner,
                root=self.root,
                settings=VhdxProbeSettings(),
                elevation_checker=lambda: True,
                name_factory=lambda: "detach-owned",
            )

    def assert_unresolved(self, result, runner):
        self.assertEqual(result.status, PROBE_FAILED)
        self.assertIn("UNPROVEN / INCOMPLETE", result.cleanup_status)
        self.assertTrue(result.leftover_path)
        self.assertFalse(runner.detached)
        if hasattr(runner, "attachment_native"):
            self.assertEqual(runner.attachment_native.detaches, [])

    def test_normal_owned_eight_gib_probe_detaches_then_closes_then_deletes(self):
        runner = FakeRunner()
        delete = OwnedTemporaryFile.delete
        deletions = []

        def checked_delete(owner):
            native = runner.attachment_native
            self.assertEqual(native.detaches, [native.handle])
            self.assertEqual(native.closed, [native.handle])
            self.assertFalse(native.attached)
            deletions.append(owner.identity)
            delete(owner)

        with patch.object(OwnedTemporaryFile, "delete", checked_delete):
            result = self.probe(runner)
        self.assertEqual(result.status, SUPPORTED)
        self.assertEqual(runner.created_size, 8192 * 1024**2)
        self.assertEqual(result.cleanup_status, "Detached and temporary file deleted")
        self.assertEqual(len(deletions), 1)
        self.assertFalse(Path(result.vhdx_path).exists())
        self.assertTrue(result.cleanup_attachment_identity["attachment_verified"])

    def test_real_runner_keeps_dynamic_creation_script_but_never_uses_path_detach(self):
        # Run the real combined runner/cleanup wiring. Only Windows storage I/O
        # is simulated; file pinning and final deletion use a disposable file.
        runner = DiskPartVhdxRunner()
        runner.created_size = 8192 * 1024**2
        path = self.root / TEST_FOLDER_NAME / "probe-detach-owned.vhdx"
        native = FakeProbeNative(runner, path)
        disk = FakeRunner().attach(path, prepare_filesystem=False)
        runner._enumerate_disks = Mock(side_effect=[{}, {42: disk}])
        runner._inspect_attached_storage_disk = Mock(return_value=disk)
        runner.detach = Mock(
            side_effect=AssertionError("Path-based detach is forbidden")
        )

        def diskpart(commands):
            self.assertIn("maximum=8192 type=expandable", commands[0])
            self.assertEqual(commands[2], "attach vdisk")
            path.write_bytes(b"simulated dynamic VHDX")
            native.attached = True
            return "Created and attached"

        def query(_path, expected, operation):
            self.assertEqual(
                operation, "(Assert-VhdxTarget).Evidence | ConvertTo-Json -Compress"
            )
            return {
                **expected,
                "disk_number": 42,
                "disk_object_id": "DISK",
                "physical_object_id": "PHYSICAL",
            }

        def detach(handle, flags, provider):
            self.assertIs(handle, native.handle)
            self.assertEqual((flags, provider), (0, 0))
            native.detaches.append(handle)
            native.attached = False
            return 0

        runner._run_diskpart = Mock(side_effect=diskpart)
        runner._query_write_target = Mock(side_effect=query)
        native.virtual.DetachVirtualDisk = detach
        with patch(
            "usb_array_manager.services.production_windows.WindowsProductionRunner",
            return_value=native,
        ):
            result = self.probe(runner)
        self.assertEqual(result.status, SUPPORTED)
        runner.detach.assert_not_called()
        runner._run_diskpart.assert_called_once()
        self.assertEqual(native.detaches, [native.handle])
        self.assertEqual(native.closed, [native.handle])
        self.assertFalse(path.exists())

    def test_native_capture_failure_never_detaches_or_deletes_partial_combined_image(
        self,
    ):
        for fail_at in ("open", "read"):
            with self.subTest(fail_at=fail_at):

                class Combined(FakeRunner):
                    def create_and_attach(
                        self, path, size, *, created_file_callback, **kwargs
                    ):
                        self.create(
                            path, size, created_file_callback=created_file_callback
                        )
                        return self.attach(path, prepare_filesystem=False)

                runner = Combined()

                def capture(path, owner, fail_at=fail_at, runner=runner):
                    native = FakeProbeNative(runner, path)
                    runner.attachment_native = native
                    method = "_open_image" if fail_at == "open" else "_image_info"
                    setattr(
                        native,
                        method,
                        Mock(side_effect=OSError("native identity unavailable")),
                    )
                    return ProbeAttachment(owner, Mock(), native=native)

                runner.capture_probe_attachment = capture
                with patch.object(OwnedTemporaryFile, "delete") as delete:
                    result = self.probe(runner)
                delete.assert_not_called()
                self.assert_unresolved(result, runner)
                self.assertTrue(result.cleanup_identity["file_id"])
                self.assertIsNone(result.cleanup_attachment_identity)
                self.assertTrue(Path(result.vhdx_path).exists())
                self.assertEqual(
                    len(runner.attachment_native.closed), int(fail_at == "read")
                )
                Path(result.vhdx_path).unlink()

    def test_combined_creation_collision_has_no_detach_authorization(self):
        class Collision(FakeRunner):
            def create_and_attach(self, path, size, **kwargs):
                path.write_bytes(b"foreign attached image")
                raise VhdxProbeError("exclusive creation collision")

        runner = Collision()
        result = self.probe(runner)
        self.assertFalse(
            runner.detached, "Foreign file must receive zero detach commands"
        )
        self.assertIsNone(result.cleanup_identity)
        self.assertIn("UNPROVEN / INCOMPLETE", result.cleanup_status)
        self.assertEqual(Path(result.vhdx_path).read_bytes(), b"foreign attached image")

    def test_replaced_owned_file_has_no_detach_authorization(self):
        class Replaced(FakeRunner):
            def attach(self, path, **kwargs):
                disk = super().attach(path, **kwargs)
                path.rename(path.with_suffix(".original"))
                path.write_bytes(b"replacement attached elsewhere")
                return disk

        runner = Replaced()
        result = self.probe(runner)
        self.assertFalse(
            runner.detached, "Replacement must receive zero detach commands"
        )
        self.assertIn("UNPROVEN / INCOMPLETE", result.cleanup_status)
        self.assertEqual(
            Path(result.vhdx_path).read_bytes(), b"replacement attached elsewhere"
        )

    def test_failed_attachment_without_identity_proof_is_not_detached(self):
        runner = FakeRunner(attach_error="attachment outcome unproven")
        result = self.probe(runner)
        self.assertFalse(runner.detached, "Unproven attachment must not be detached")
        self.assertIn("UNPROVEN / INCOMPLETE", result.cleanup_status)
        self.assertTrue(Path(result.vhdx_path).exists())

    def test_failed_combined_creation_without_file_or_receipt_never_detaches(self):
        class FailedCreation(FakeRunner):
            def create_and_attach(self, path, size, **kwargs):
                raise VhdxProbeError("command failed without a creation receipt")

        runner = FailedCreation()
        result = self.probe(runner)
        self.assert_unresolved(result, runner)
        self.assertIsNone(result.cleanup_identity)
        self.assertIsNone(result.cleanup_attachment_identity)
        self.assertFalse(Path(result.vhdx_path).exists())

    def test_reported_attachment_without_creation_receipt_never_authorizes_detach(self):
        class MissingReceipt(FakeRunner):
            def create_and_attach(self, path, size, **kwargs):
                path.write_bytes(b"unowned file")
                return super().attach(path, prepare_filesystem=False)

        runner = MissingReceipt()
        result = self.probe(runner)
        self.assert_unresolved(result, runner)
        self.assertIsNone(result.cleanup_identity)
        self.assertEqual(Path(result.vhdx_path).read_bytes(), b"unowned file")

    def test_replacement_after_valid_attachment_proof_receives_zero_detaches(self):
        runner = FakeRunner()

        def replace_file(attachment):
            attachment.owner.path.rename(attachment.owner.path.with_suffix(".original"))
            attachment.owner.path.write_bytes(b"foreign replacement")

        with patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe(runner, replace_file)
        delete.assert_not_called()
        self.assert_unresolved(result, runner)
        self.assertEqual(Path(result.vhdx_path).read_bytes(), b"foreign replacement")
        self.assertEqual(
            Path(result.vhdx_path).with_suffix(".original").read_bytes(),
            b"temporary-vhdx",
        )

    def test_rename_without_replacement_is_incomplete_not_clean(self):
        runner = FakeRunner()

        def rename(attachment):
            attachment.owner.path.rename(attachment.owner.path.with_suffix(".moved"))

        result = self.probe(runner, rename)
        self.assert_unresolved(result, runner)
        self.assertFalse(Path(result.vhdx_path).exists())
        self.assertTrue(Path(result.vhdx_path).with_suffix(".moved").exists())
        self.assertTrue(result.cleanup_identity["file_id"])
        self.assertEqual(
            result.cleanup_attachment_identity["disk_unique_id"], "VHDX-UNIQUE"
        )

    def test_unavailable_or_conflicting_file_identity_cannot_authorize_detach_or_delete(
        self,
    ):
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                runner = FakeRunner()

                def lose_proof(attachment, conflict=conflict):
                    if conflict:
                        attachment.owner._identity = Mock(
                            return_value=replace(
                                attachment.owner.identity,
                                file_id=b"\xff" * 16,
                            )
                        )
                    else:
                        attachment.owner._identity = Mock(
                            side_effect=FileOwnershipError("lookup unavailable")
                        )

                with patch.object(OwnedTemporaryFile, "delete") as delete:
                    result = self.probe(runner, lose_proof)
                delete.assert_not_called()
                self.assert_unresolved(result, runner)
                self.assertTrue(Path(result.vhdx_path).exists())
                # Disposable test fixture only, never a real VHDX.
                Path(result.vhdx_path).unlink()

    def test_exact_owned_file_with_wrong_attachment_never_detaches_or_deletes(self):
        class WrongDisk(FakeRunner):
            def attach(self, path, **kwargs):
                disk = super().attach(path, **kwargs)
                self.attachment_native.unique_id = "FOREIGN-VIRTUAL-DISK"
                return disk

        runner = WrongDisk()
        with patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe(runner)
        delete.assert_not_called()
        self.assert_unresolved(result, runner)
        self.assertFalse(result.cleanup_attachment_identity["attachment_verified"])
        self.assertEqual(Path(result.vhdx_path).read_bytes(), b"temporary-vhdx")

    def test_stale_storage_identity_blocks_cleanup_even_when_file_proof_still_passes(
        self,
    ):
        runner = FakeRunner()

        def stale(attachment):
            with attachment.owner.guard():
                pass  # Original file is still strongly proven; attachment is independent.
            runner.attachment_native.unique_id = "OTHER-DISK"

        with patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe(runner, stale)
        delete.assert_not_called()
        self.assert_unresolved(result, runner)
        self.assertEqual(
            result.cleanup_attachment_identity["disk_unique_id"], "VHDX-UNIQUE"
        )

    def test_native_mapping_change_after_provider_query_aborts_at_dispatch_boundary(
        self,
    ):
        for mutation in ("uuid", "disk_number", "detached"):
            with self.subTest(mutation=mutation):
                runner = FakeRunner()

                def stale_after_query(attachment, runner=runner, mutation=mutation):
                    native = runner.attachment_native

                    def change():
                        if mutation == "uuid":
                            native.image_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
                        elif mutation == "disk_number":
                            native.number += 1
                        else:
                            native.attached = False

                    native.after_query = change

                result = self.probe(runner, stale_after_query)
                self.assert_unresolved(result, runner)
                self.assertTrue(Path(result.vhdx_path).exists())
                Path(result.vhdx_path).unlink()

    def test_missing_ambiguous_or_unavailable_storage_proof_blocks_detach(self):
        for response in (
            None,
            [],
            {"disk_number": 42},
            OSError("provider unavailable"),
        ):
            with self.subTest(response=response):
                runner = FakeRunner()

                def lose_mapping(attachment, response=response):
                    attachment.query = Mock(
                        side_effect=response
                        if isinstance(response, Exception)
                        else None,
                        return_value=response,
                    )

                result = self.probe(runner, lose_mapping)
                self.assert_unresolved(result, runner)
                self.assertTrue(Path(result.vhdx_path).exists())
                Path(result.vhdx_path).unlink()

    def test_disk_number_change_with_same_strong_identity_is_allowed(self):
        runner = FakeRunner()

        def renumber(attachment):
            runner.attachment_native.number = 123

        result = self.probe(runner, renumber)
        self.assertEqual(result.status, SUPPORTED)
        self.assertEqual(
            runner.attachment_native.detaches, [runner.attachment_native.handle]
        )
        self.assertFalse(Path(result.vhdx_path).exists())

    def test_rename_is_blocked_through_actual_native_detach_dispatch(self):
        runner = FakeRunner()
        attempted = []

        def race(attachment):
            native = runner.attachment_native
            detach = native.virtual.DetachVirtualDisk

            def mutate(handle, flags, provider):
                with self.assertRaises(PermissionError):
                    attachment.owner.path.rename(
                        attachment.owner.path.with_suffix(".raced")
                    )
                attempted.append(True)
                return detach(handle, flags, provider)

            native.virtual.DetachVirtualDisk = mutate

        result = self.probe(runner, race)
        self.assertEqual(attempted, [True])
        self.assertEqual(result.status, SUPPORTED)

    def test_success_return_while_image_remains_attached_never_authorizes_delete(self):
        runner = FakeRunner()

        def stuck(attachment):
            runner.attachment_native.keep_attached = True

        with patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe(runner, stuck)
        delete.assert_not_called()
        self.assertEqual(len(runner.attachment_native.detaches), 1)
        self.assertEqual(result.status, PROBE_FAILED)
        self.assertIn("UNPROVEN / INCOMPLETE", result.cleanup_status)
        self.assertTrue(Path(result.vhdx_path).exists())

    def test_native_detach_failure_preserves_owned_file(self):
        runner = FakeRunner(detach_error="access denied")
        with patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe(runner)
        delete.assert_not_called()
        self.assertEqual(len(runner.attachment_native.detaches), 1)
        self.assertIn("UNPROVEN / INCOMPLETE", result.cleanup_status)
        self.assertTrue(Path(result.vhdx_path).exists())

    def test_native_handle_release_failure_keeps_cleanup_unresolved(self):
        runner = FakeRunner()

        def bad_close(attachment):
            runner.attachment_native.kernel.CloseHandle = Mock(return_value=False)

        with patch.object(OwnedTemporaryFile, "delete") as delete:
            result = self.probe(runner, bad_close)
        delete.assert_not_called()
        self.assertEqual(result.status, PROBE_FAILED)
        self.assertIn("handle release is incomplete", result.cleanup_status)
        self.assertTrue(Path(result.vhdx_path).exists())

    def test_unresolved_detach_evidence_survives_reload_without_changing_cleanup_gate(
        self,
    ):
        store = PreparationStore(self.root / "host_preparation.json")
        gate = ProbeCleanupGate(store)
        token = gate.begin(device())
        runner = FakeRunner()

        def stale(attachment):
            runner.attachment_native.unique_id = "FOREIGN"

        result = self.probe(runner, stale)
        gate.complete(token, result)
        reloaded = ProbeCleanupGate(PreparationStore(store.path))
        with self.assertRaises(ProbeCleanupBlocked):
            reloaded.begin(device(2))
        saved = json.loads(store.path.read_text(encoding="utf-8"))["probe_cleanup"][
            "records"
        ][0]
        self.assertEqual(saved["state"], "UNRESOLVED")
        self.assertEqual(saved["result"]["cleanup_identity"], result.cleanup_identity)
        self.assertEqual(
            saved["result"]["cleanup_attachment_identity"],
            result.cleanup_attachment_identity,
        )
        self.assertIn("Cleanup attachment receipt:", result.diagnostic_details)
        self.assertIn("VHDX-UNIQUE", result.diagnostic_details)
