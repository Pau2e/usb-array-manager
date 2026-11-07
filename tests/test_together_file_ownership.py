"""Simultaneous cleanup regressions: tiny local files, no real VHDX operations."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_vhdx_together as fixtures

from usb_array_manager.services.temporary_file_owner import (
    FileOwnershipError,
    OwnedTemporaryFile,
)
from usb_array_manager.services.vhdx_probe import VhdxProbeError


@unittest.skipUnless(os.name == "nt", "Windows-native file ownership")
class TogetherFileOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.TogetherWorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)

    def run_validation(self, runner):
        return self.fixture.run_validation(runner)

    def assert_unresolved(self, result, slot=2):
        member = result.members[slot - 1]
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(member.status, "CLEANUP FAILED")
        self.assertIn("UNPROVEN / INCOMPLETE", member.cleanup_status)
        self.assertEqual(member.leftover_path, member.vhdx_path)
        return member

    def test_failed_creation_does_not_adopt_foreign_replacement(self):
        class Runner(fixtures.FakeTogetherRunner):
            def create(self, path, size, *, created_file_callback=None):
                if path.stem == "slot3":
                    path.write_bytes(b"original")
                    path.rename(path.with_suffix(".original"))
                    path.write_bytes(b"foreign replacement")
                    raise VhdxProbeError("create failed before ownership receipt")
                super().create(path, size, created_file_callback=created_file_callback)

        runner = Runner()
        result = self.run_validation(runner)
        path = Path(result.members[2].vhdx_path)
        self.assertEqual(path.read_bytes(), b"foreign replacement")
        self.assertEqual(path.with_suffix(".original").read_bytes(), b"original")
        member = self.assert_unresolved(result, 3)
        self.assertIsNone(member.cleanup_identity)
        self.assertFalse(any(action == "detach" for action, _ in runner.events))

    def test_replacement_before_cleanup_preserves_both_objects_and_receipt(self):
        runner = fixtures.FakeTogetherRunner()
        inspect = runner.inspect_together

        def replace_before_cleanup(expected):
            result = inspect(expected)
            path = next(p for p in expected if p.stem == "slot2")
            path.rename(path.with_suffix(".original"))
            path.write_bytes(b"foreign replacement")
            return result

        runner.inspect_together = replace_before_cleanup
        result = self.run_validation(runner)
        member = self.assert_unresolved(result)
        path = Path(member.vhdx_path)
        self.assertEqual(path.read_bytes(), b"foreign replacement")
        self.assertTrue(path.with_suffix(".original").exists())
        self.assertNotIn(("detach", 2), runner.events)
        self.assertTrue(member.may_remain_attached)
        self.assertTrue(member.cleanup_identity["file_id"])
        self.assertTrue(member.cleanup_identity["volume"])
        self.assertEqual(member.disk.storage_unique_id, "VIRTUAL-2")
        self.assertTrue(all(m.leftover_path is None for m in result.members if m.slot != 2))

    def test_replacement_at_pathname_deletion_boundary_is_never_deleted(self):
        original_unlink = Path.unlink
        raced = []

        def replace_then_unlink(path, *args, **kwargs):
            if path.name == "slot2.vhdx":
                path.rename(path.with_suffix(".original"))
                path.write_bytes(b"foreign replacement")
                raced.append(path)
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", replace_then_unlink):
            result = self.run_validation(fixtures.FakeTogetherRunner())
        self.assertEqual(raced, [], "Cleanup must not use pathname deletion")
        self.assertEqual(result.status, "READY")
        self.fixture.assert_clean()

    def test_rename_after_detach_is_not_misreported_as_deleted(self):
        runner = fixtures.FakeTogetherRunner()
        detach = runner.detach_native

        def rename_after_detach(path):
            detach(path)
            if path.stem == "slot2":
                # Old code permits this during detach. The new guard may prevent
                # it; a second test moves the file after the guard is released.
                path.rename(path.with_suffix(".original"))

        runner.detach_native = rename_after_detach
        result = self.run_validation(runner)
        self.assert_unresolved(result)
        self.assertNotEqual(result.status, "READY")

    def test_move_between_detach_and_delete_preserves_owned_file(self):
        original_delete = OwnedTemporaryFile.delete

        def move_then_delete(owner):
            if owner.path.stem == "slot2":
                owner.path.rename(owner.path.with_suffix(".moved"))
            return original_delete(owner)

        with patch.object(OwnedTemporaryFile, "delete", move_then_delete):
            result = self.run_validation(fixtures.FakeTogetherRunner())
        member = self.assert_unresolved(result)
        self.assertFalse(Path(member.vhdx_path).exists())
        self.assertTrue(Path(member.vhdx_path).with_suffix(".moved").exists())
        self.assertFalse(member.may_remain_attached)
        self.assertTrue(member.cleanup_identity["file_id"])

    def test_success_is_exact_eight_gib_and_deletes_by_handle(self):
        runner = fixtures.FakeTogetherRunner()
        with patch.object(Path, "unlink", side_effect=AssertionError("No path deletion")):
            result = self.run_validation(runner)
        self.assertEqual(result.status, "READY")
        self.assertEqual(runner.peak, 4)
        self.assertTrue(all(m.cleanup_status == "Detached and temporary file deleted" for m in result.members))
        self.assertEqual(len({m.cleanup_identity["file_id"] for m in result.members}), 4)
        self.assertTrue(all(m.disk.size_bytes == 8192 * 1024**2 for m in result.members))
        self.fixture.assert_clean()

    def test_failed_creation_with_missing_path_is_still_unresolved(self):
        class Runner(fixtures.FakeTogetherRunner):
            def create(self, path, size, *, created_file_callback=None):
                if path.stem == "slot3":
                    path.write_bytes(b"unproven partial file")
                    path.rename(path.with_suffix(".moved"))
                    raise VhdxProbeError("creation failed without receipt")
                super().create(path, size, created_file_callback=created_file_callback)

        result = self.run_validation(Runner())
        member = self.assert_unresolved(result, 3)
        path = Path(member.vhdx_path)
        self.assertFalse(path.exists())
        self.assertEqual(path.with_suffix(".moved").read_bytes(), b"unproven partial file")
        self.assertIsNone(member.cleanup_identity)

    def test_receipt_capture_failure_preserves_file_and_prevents_all_attachments(self):
        def capture(path):
            if path.stem == "slot3":
                raise FileOwnershipError("identity lookup failed")
            return OwnedTemporaryFile(path)

        runner = fixtures.FakeTogetherRunner()
        with patch("usb_array_manager.services.vhdx_together.OwnedTemporaryFile", side_effect=capture):
            result = self.run_validation(runner)
        member = self.assert_unresolved(result, 3)
        self.assertTrue(Path(member.vhdx_path).exists())
        self.assertIsNone(member.cleanup_identity)
        self.assertFalse(any(action in {"attach", "detach"} for action, _ in runner.events))

    def test_attach_and_detach_cannot_rename_the_authorized_object(self):
        runner = fixtures.FakeTogetherRunner()
        attach, detach = runner.attach, runner.detach_native
        attempts = []

        def try_move(path, stage):
            with self.assertRaises(OSError) as blocked:
                path.rename(path.with_suffix(".moved"))
            self.assertEqual(blocked.exception.winerror, 32)
            attempts.append((stage, path.stem))

        def guarded_attach(path, **kwargs):
            try_move(path, "attach")
            return attach(path, **kwargs)

        def guarded_detach(path):
            try_move(path, "detach")
            return detach(path)

        runner.attach, runner.detach_native = guarded_attach, guarded_detach
        result = self.run_validation(runner)
        self.assertEqual(result.status, "READY", result.explanation)
        self.assertEqual(len(attempts), 8)
        self.fixture.assert_clean()

    def test_replacement_after_detach_is_not_deleted(self):
        delete = OwnedTemporaryFile.delete

        def replace_then_delete(owner):
            if owner.path.stem == "slot2":
                owner.path.rename(owner.path.with_suffix(".original"))
                owner.path.write_bytes(b"foreign replacement")
            return delete(owner)

        with patch.object(OwnedTemporaryFile, "delete", replace_then_delete):
            result = self.run_validation(fixtures.FakeTogetherRunner())
        member = self.assert_unresolved(result)
        path = Path(member.vhdx_path)
        self.assertEqual(path.read_bytes(), b"foreign replacement")
        self.assertTrue(path.with_suffix(".original").exists())
        self.assertFalse(member.may_remain_attached)

    def test_replacement_race_at_native_deletion_is_blocked_for_every_member(self):
        delete = OwnedTemporaryFile.delete
        attempts = []

        def race_delete(owner):
            disposition = owner.kernel.SetFileInformationByHandle

            def try_replace(*args):
                with self.assertRaises(OSError) as blocked:
                    owner.path.rename(owner.path.with_suffix(".moved"))
                attempts.append(blocked.exception.winerror)
                return disposition(*args)

            with patch.object(owner.kernel, "SetFileInformationByHandle", side_effect=try_replace):
                return delete(owner)

        with patch.object(OwnedTemporaryFile, "delete", race_delete):
            result = self.run_validation(fixtures.FakeTogetherRunner())
        self.assertEqual(result.status, "READY")
        self.assertEqual(attempts, [32] * 4)
        self.fixture.assert_clean()

    def test_replacement_before_attach_never_dispatches_attach_or_detach(self):
        class Runner(fixtures.FakeTogetherRunner):
            def create(self, path, size, *, created_file_callback=None):
                super().create(path, size, created_file_callback=created_file_callback)
                if path.stem == "slot1":
                    path.rename(path.with_suffix(".original"))
                    path.write_bytes(b"foreign replacement")

        runner = Runner()
        result = self.run_validation(runner)
        member = self.assert_unresolved(result, 1)
        self.assertEqual(Path(member.vhdx_path).read_bytes(), b"foreign replacement")
        self.assertFalse(any(action in {"attach", "detach"} for action, _ in runner.events))

    def test_successful_create_without_receipt_is_unresolved_and_never_attached(self):
        class Runner(fixtures.FakeTogetherRunner):
            def create(self, path, size, *, created_file_callback=None):
                super().create(path, size)  # Violates the creation callback contract.

        runner = Runner()
        result = self.run_validation(runner)
        member = self.assert_unresolved(result, 1)
        self.assertTrue(Path(member.vhdx_path).exists())
        self.assertEqual(runner.events, [("create", 1)])

    def test_wrong_path_receipt_does_not_adopt_either_file(self):
        class Runner(fixtures.FakeTogetherRunner):
            def create(self, path, size, *, created_file_callback=None):
                super().create(path, size)
                foreign = path.with_suffix(".foreign")
                foreign.write_bytes(b"foreign data")
                created_file_callback(foreign)

        runner = Runner()
        result = self.run_validation(runner)
        member = self.assert_unresolved(result, 1)
        path = Path(member.vhdx_path)
        self.assertTrue(path.exists())
        self.assertEqual(path.with_suffix(".foreign").read_bytes(), b"foreign data")
        self.assertIsNone(member.cleanup_identity)
        self.assertEqual(runner.events, [("create", 1)])

    def test_duplicate_receipt_cannot_replace_original_ownership(self):
        class Runner(fixtures.FakeTogetherRunner):
            def create(self, path, size, *, created_file_callback=None):
                super().create(path, size, created_file_callback=created_file_callback)
                path.rename(path.with_suffix(".original"))
                path.write_bytes(b"foreign replacement")
                created_file_callback(path)

        runner = Runner()
        result = self.run_validation(runner)
        member = self.assert_unresolved(result, 1)
        path = Path(member.vhdx_path)
        self.assertEqual(path.read_bytes(), b"foreign replacement")
        self.assertTrue(path.with_suffix(".original").exists())
        self.assertIsNotNone(member.cleanup_identity)
        self.assertEqual(runner.events, [("create", 1)])
