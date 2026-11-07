"""Ownership/deletion regressions use ordinary disposable files, never real VHDXs."""

import ctypes as C
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_vhdx_probe import FakeRunner, device

from usb_array_manager.models.raid_backend import PROBE_FAILED, SUPPORTED
from usb_array_manager.services.temporary_file_owner import (
    FileOwnershipError,
    OwnedTemporaryFile,
    _FileIdInfo,
)
from usb_array_manager.services.vhdx_probe import (
    ELIGIBILITY_PROBE_BYTES,
    DiskPartVhdxRunner,
    VhdxProbeError,
    VhdxProbeSettings,
    probe_vhdx_backend,
)
from usb_array_manager.services.windows_unbuffered_io import UnbufferedFile


@unittest.skipUnless(os.name == "nt", "Windows-native handle identity tests")
class NativeFileOwnershipTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "ordinary-fixture.txt"
        self.path.write_bytes(b"original")
        self.owner = OwnedTemporaryFile(self.path)
        self.addCleanup(self.owner.close)

    def test_original_identity_matches_and_deletes_by_handle_only(self):
        with patch.object(
            Path, "unlink", side_effect=AssertionError("No pathname deletion")
        ):
            self.owner.delete()
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.owner._handle)

    def test_creation_handle_receipt_survives_exclusive_io_reopens(self):
        path = self.root / "created-by-benchmark.bin"
        with UnbufferedFile.create_for_sequential_write(path) as file:
            owner = OwnedTemporaryFile.from_created_handle(path, file.handle)
            self.addCleanup(owner.close)
            self.assertEqual(owner.identity, owner._identity(file.handle))
        for factory in (UnbufferedFile.open_for_sequential_read, UnbufferedFile.open_for_random_access):
            with factory(path) as reopened:
                owner.verify_handle(reopened.handle)
                with self.assertRaises(OSError):
                    path.rename(path.with_suffix(".moved"))
        owner.delete()
        self.assertFalse(path.exists())

    def test_foreign_creation_handle_cannot_authorize_path_receipt(self):
        path = self.root / "other-created-file.bin"
        with (
            UnbufferedFile.create_for_sequential_write(path) as file,
            self.assertRaisesRegex(FileOwnershipError, "I/O identity changed"),
        ):
            OwnedTemporaryFile.from_created_handle(self.path, file.handle)
        self.assertEqual(self.path.read_bytes(), b"original")
        self.assertTrue(path.exists())

    def test_closed_creation_anchor_cannot_authorize_io(self):
        self.owner.close()
        with (
            UnbufferedFile.open_for_sequential_read(self.path) as file,
            self.assertRaises(FileOwnershipError),
        ):
            self.owner.verify_handle(file.handle)

    def test_lifecycle_guard_alone_blocks_file_and_parent_rename(self):
        with self.owner.guard():
            with self.assertRaises(OSError):
                self.path.rename(self.root / "moved.txt")
            with self.assertRaises(OSError):
                self.root.rename(self.root.with_name(self.root.name + "-moved"))
        self.owner.delete()
        self.assertFalse(self.path.exists())

    def test_lifecycle_guard_is_compatible_with_driver_that_does_not_share_delete(self):
        # Model a driver's read/write handle that does not share DELETE access.
        driver = self.owner.kernel.CreateFileW(
            str(self.path), 0xC0000000, 3, None, 3, 0, None
        )
        self.assertNotIn(driver, (None, C.c_void_p(-1).value))
        try:
            with self.owner.guard():
                self.assertEqual(self.path.read_bytes(), b"original")
        finally:
            self.owner.kernel.CloseHandle(driver)
        self.owner.delete()
        self.assertFalse(self.path.exists())

    def test_lifecycle_guard_rejects_replacement_without_entering_operation(self):
        moved = self.root / "original.txt"
        self.path.rename(moved)
        self.path.write_bytes(b"foreign replacement")
        with self.assertRaises(FileOwnershipError), self.owner.guard():
            self.fail("Operation entered on a replacement file")
        self.assertEqual(self.path.read_bytes(), b"foreign replacement")
        self.assertEqual(moved.read_bytes(), b"original")

    def test_lifecycle_guard_lookup_failure_releases_guard_but_keeps_anchor(self):
        with (
            patch.object(self.owner, "_identity", side_effect=FileOwnershipError("lookup failed")),
            self.assertRaises(FileOwnershipError),
            self.owner.guard(),
        ):
            self.fail("Operation entered with unavailable identity")
        self.assertIsNotNone(self.owner._handle)
        moved = self.root / "moved.txt"
        self.path.rename(moved)  # The failed guard must not leave a sharing lock.
        self.assertEqual(moved.read_bytes(), b"original")

    def test_lifecycle_guard_releases_on_operation_error_and_closed_anchor_blocks(self):
        with self.assertRaisesRegex(RuntimeError, "operation failed"), self.owner.guard():
            raise RuntimeError("operation failed")
        self.owner.delete()  # A leaked guard would deny this DELETE-access open.
        with self.assertRaises(FileOwnershipError), self.owner.guard():
            self.fail("Operation entered without the creation anchor")

    def test_replacement_at_same_path_is_not_deleted(self):
        moved = self.path.with_name("original-renamed.txt")
        self.path.rename(moved)
        self.path.write_bytes(b"replacement")
        with (
            patch.object(
                self.owner.kernel, "SetFileInformationByHandle"
            ) as disposition,
            self.assertRaises(FileOwnershipError),
        ):
            self.owner.delete()
        disposition.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"replacement")
        self.assertEqual(moved.read_bytes(), b"original")

    def test_original_disappeared_never_deletes_another_file(self):
        self.path.unlink()
        sentinel = self.root / "unrelated.txt"
        sentinel.write_bytes(b"preserve")
        with (
            patch.object(
                self.owner.kernel, "SetFileInformationByHandle"
            ) as disposition,
            self.assertRaises(FileOwnershipError),
        ):
            self.owner.delete()
        disposition.assert_not_called()
        self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_identity_lookup_failure_never_dispatches_delete(self):
        with (
            patch.object(
                self.owner,
                "_identity",
                side_effect=FileOwnershipError("lookup unavailable"),
            ),
            patch.object(
                self.owner.kernel, "SetFileInformationByHandle"
            ) as disposition,
            self.assertRaises(FileOwnershipError),
        ):
            self.owner.delete()
        disposition.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"original")

    def test_conflicting_current_identity_never_dispatches_delete(self):
        conflict = replace(self.owner.identity, file_id=b"x" * 16)
        with (
            patch.object(
                self.owner, "_identity", side_effect=(self.owner.identity, conflict)
            ),
            patch.object(
                self.owner.kernel, "SetFileInformationByHandle"
            ) as disposition,
            self.assertRaisesRegex(FileOwnershipError, "identity changed"),
        ):
            self.owner.delete()
        disposition.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"original")

    def test_conflicting_native_evidence_is_rejected(self):
        actual = self.owner.kernel.GetFileInformationByHandleEx

        def conflicting(handle, kind, buffer, size):
            result = actual(handle, kind, buffer, size)
            C.cast(buffer, C.POINTER(_FileIdInfo)).contents.identifier[0] ^= 0xFF
            return result

        with (
            patch.object(
                self.owner.kernel,
                "GetFileInformationByHandleEx",
                side_effect=conflicting,
            ),
            patch.object(
                self.owner.kernel, "SetFileInformationByHandle"
            ) as disposition,
            self.assertRaisesRegex(FileOwnershipError, "Conflicting"),
        ):
            self.owner.delete()
        disposition.assert_not_called()

    def test_missing_extended_identity_has_no_legacy_fallback(self):
        with (
            patch.object(
                self.owner.kernel, "GetFileInformationByHandleEx", return_value=False
            ),
            patch.object(
                self.owner.kernel, "SetFileInformationByHandle"
            ) as disposition,
            self.assertRaisesRegex(FileOwnershipError, "128-bit"),
        ):
            self.owner.delete()
        disposition.assert_not_called()
        self.assertTrue(self.path.exists())

    def test_rename_between_final_proof_and_delete_is_blocked(self):
        actual = self.owner.kernel.SetFileInformationByHandle
        attempts = []

        def try_replace(handle, kind, buffer, size):
            try:
                self.path.rename(self.root / "would-be-original.txt")
            except OSError as error:
                attempts.append(error.winerror)
            else:
                self.fail("Rename was permitted across final proof and deletion")
            return actual(handle, kind, buffer, size)

        with patch.object(
            self.owner.kernel, "SetFileInformationByHandle", side_effect=try_replace
        ):
            self.owner.delete()
        self.assertEqual(attempts, [32])  # ERROR_SHARING_VIOLATION
        self.assertFalse(self.path.exists())

    def test_hard_link_addition_is_unproven(self):
        link = self.root / "second-link.txt"
        os.link(self.path, link)
        with (
            patch.object(
                self.owner.kernel, "SetFileInformationByHandle"
            ) as disposition,
            self.assertRaises(FileOwnershipError),
        ):
            self.owner.delete()
        disposition.assert_not_called()
        self.assertEqual(link.read_bytes(), b"original")
        self.assertEqual(self.path.read_bytes(), b"original")


@unittest.skipUnless(os.name == "nt", "Windows-native ownership probe fixtures")
class SingleProbeOwnershipTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        from types import SimpleNamespace
        host = patch("usb_array_manager.services.vhdx_probe.HostWriteTarget",
                     return_value=SimpleNamespace(root=self.root, revalidate=lambda: None))
        host.start()
        self.addCleanup(host.stop)

    def probe(self, runner, **kwargs):
        kwargs.setdefault(
            "settings",
            VhdxProbeSettings(vhdx_size_bytes=1024, free_space_reserve_bytes=0),
        )
        return probe_vhdx_backend(
            device(),
            runner=runner,
            root=self.root,
            name_factory=lambda: "owned",
            elevation_checker=lambda: True,
            **kwargs,
        )

    def assert_unproven(self, result):
        self.assertEqual(result.status, PROBE_FAILED)
        self.assertTrue(result.cleanup_status.startswith("FAILED"))
        self.assertIn("UNPROVEN / INCOMPLETE", result.cleanup_status)
        self.assertEqual(result.leftover_path, result.vhdx_path)

    def test_normal_eight_gib_probe_cleanup_succeeds(self):
        runner = FakeRunner(size_bytes=ELIGIBILITY_PROBE_BYTES)
        result = self.probe(runner, settings=VhdxProbeSettings())
        self.assertEqual(runner.created_size, 8192 * 1024**2)
        self.assertEqual(result.status, SUPPORTED)
        self.assertEqual(result.cleanup_status, "Detached and temporary file deleted")
        self.assertIsNone(result.leftover_path)
        self.assertFalse(Path(result.vhdx_path).exists())

    def test_detach_succeeds_but_replacement_is_preserved(self):
        delete = OwnedTemporaryFile.delete

        def replace_after_detach(owner):
            owner.path.rename(owner.path.with_suffix(".original"))
            owner.path.write_bytes(b"replacement must survive")
            return delete(owner)

        runner = FakeRunner()
        with patch.object(OwnedTemporaryFile, "delete", replace_after_detach):
            result = self.probe(runner)
        self.assertTrue(runner.detached)
        self.assert_unproven(result)
        self.assertEqual(
            Path(result.vhdx_path).read_bytes(), b"replacement must survive"
        )
        self.assertIn("original_now", result.diagnostic_details)
        self.assertIn(".original", result.diagnostic_details)

    def test_disappeared_original_is_not_reported_as_deleted_successfully(self):
        delete = OwnedTemporaryFile.delete

        def move_after_detach(owner):
            owner.path.rename(owner.path.with_suffix(".moved"))
            return delete(owner)

        with patch.object(OwnedTemporaryFile, "delete", move_after_detach):
            result = self.probe(FakeRunner())
        self.assert_unproven(result)
        self.assertFalse(Path(result.vhdx_path).exists())
        self.assertIn(".moved", result.diagnostic_details)

    def test_identity_failure_after_successful_detach_reports_incomplete(self):
        class LookupFailureRunner(FakeRunner):
            def detach(self, path):
                super().detach(path)
                # Only future identity queries fail; creation proof succeeded.
                self.failure = patch.object(
                    OwnedTemporaryFile,
                    "_identity",
                    side_effect=FileOwnershipError("identity lookup failed"),
                )
                self.failure.start()

        runner = LookupFailureRunner()
        try:
            result = self.probe(runner)
        finally:
            runner.failure.stop()
        self.assertTrue(runner.detached)
        self.assert_unproven(result)
        self.assertTrue(Path(result.vhdx_path).exists())
        self.assertIn("identity lookup failed", result.diagnostic_details)

    def test_creation_identity_failure_never_adopts_file_at_cleanup(self):
        with patch.object(
            OwnedTemporaryFile,
            "_identity",
            side_effect=FileOwnershipError("capture failed"),
        ):
            result = self.probe(FakeRunner())
        self.assert_unproven(result)
        self.assertTrue(Path(result.vhdx_path).exists())
        self.assertIn("no creation receipt", result.diagnostic_details)

    def test_unexpected_identity_exception_is_reported_instead_of_escaping_cleanup(
        self,
    ):
        class LookupFailureRunner(FakeRunner):
            def detach(self, path):
                super().detach(path)
                self.failure = patch.object(
                    OwnedTemporaryFile,
                    "_identity",
                    side_effect=RuntimeError("unexpected identity failure"),
                )
                self.failure.start()

        runner = LookupFailureRunner()
        try:
            result = self.probe(runner)
        finally:
            runner.failure.stop()
        self.assert_unproven(result)
        self.assertTrue(Path(result.vhdx_path).exists())

    def test_duplicate_creation_receipt_cannot_replace_original_identity(self):
        class DuplicateReceiptRunner(FakeRunner):
            def create(self, path, size, *, created_file_callback):
                super().create(path, size, created_file_callback=created_file_callback)
                path.rename(path.with_suffix(".original"))
                path.write_bytes(b"replacement")
                created_file_callback(path)

        result = self.probe(DuplicateReceiptRunner())
        self.assert_unproven(result)
        self.assertIn("Conflicting creation receipt", result.explanation)
        self.assertEqual(Path(result.vhdx_path).read_bytes(), b"replacement")

    def test_failed_creation_residue_is_not_adopted_from_path_existence(self):
        class FailedCombinedRunner(FakeRunner):
            def create_and_attach(
                self, path, size, *, prepare_filesystem, created_file_callback
            ):
                path.write_bytes(b"ambiguous creation residue")
                raise VhdxProbeError("create/attach failed before receipt")

        runner = FailedCombinedRunner()
        result = self.probe(runner)
        self.assertFalse(runner.detached)
        self.assert_unproven(result)
        self.assertEqual(
            Path(result.vhdx_path).read_bytes(), b"ambiguous creation residue"
        )

    def test_proven_creation_survives_later_inventory_failure(self):
        class FailedInspectionRunner(FakeRunner):
            def create_and_attach(
                self, path, size, *, prepare_filesystem, created_file_callback
            ):
                self.created_size = size
                path.write_bytes(b"owned creation fixture")
                created_file_callback(path)
                raise VhdxProbeError("inventory failed after creation")

        runner = FailedInspectionRunner()
        result = self.probe(runner)
        self.assertEqual(result.status, PROBE_FAILED)
        self.assertFalse(runner.detached)
        self.assert_unproven(result)
        self.assertTrue(result.cleanup_identity)
        self.assertIsNotNone(result.cleanup_attachment_identity)
        self.assertFalse(result.cleanup_attachment_identity["attachment_verified"])

    def test_diskpart_commands_and_creation_receipt_order_are_preserved(self):
        path = self.root / "fixture.txt"
        runner = DiskPartVhdxRunner()
        commands, receipts = [], []

        def diskpart(items):
            commands.append(items)
            path.write_bytes(b"synthetic diskpart result")
            return "created and attached"

        def capture(created):
            self.assertEqual(created, path)
            receipts.append(OwnedTemporaryFile(path))
            self.addCleanup(receipts[-1].close)

        def inspect(*args, **kwargs):
            self.assertEqual(len(receipts), 1)
            raise VhdxProbeError("stop before any real inventory")

        with (
            patch.object(runner, "_enumerate_disks", return_value={}),
            patch.object(runner, "_run_diskpart", side_effect=diskpart),
            patch.object(runner, "_identify_attached_disk", side_effect=inspect),
            self.assertRaises(VhdxProbeError),
        ):
            runner.create_and_attach(
                path,
                ELIGIBILITY_PROBE_BYTES,
                prepare_filesystem=False,
                created_file_callback=capture,
            )
        self.assertEqual(len(commands), 1)
        self.assertEqual(
            commands[0],
            (
                f'create vdisk file="{path}" maximum=8192 type=expandable',
                f'select vdisk file="{path}"',
                "attach vdisk",
            ),
        )


if __name__ == "__main__":
    unittest.main()
