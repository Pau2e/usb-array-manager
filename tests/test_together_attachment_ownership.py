"""Four-member attachment ownership: fake storage, tiny disposable PC files."""

import os
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import test_vhdx_together as fixtures

from usb_array_manager.services.temporary_file_owner import OwnedTemporaryFile
from usb_array_manager.services.vhdx_probe import ELIGIBILITY_PROBE_BYTES


@unittest.skipUnless(os.name == "nt", "Windows-native file ownership")
class TogetherAttachmentOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.TogetherWorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)

    def run_validation(self, runner):
        return self.fixture.run_validation(runner)

    @staticmethod
    def native(runner, slot):
        return next(native for path, native in runner.attachment_natives.items()
                    if path.stem == f"slot{slot}")

    @staticmethod
    def receipt(runner, slot):
        return next(receipt for path, receipt in runner.attachment_receipts.items()
                    if path.stem == f"slot{slot}")

    def after_inspection(self, runner, action):
        inspect = runner.inspect_together

        def inspect_then_change(expected):
            result = inspect(expected)
            action()
            return result

        runner.inspect_together = inspect_then_change

    def assert_unresolved(self, result, runner, slot=2, *, attempted=False):
        member = result.members[slot - 1]
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(member.status, "CLEANUP FAILED")
        self.assertIn("UNPROVEN / INCOMPLETE", member.cleanup_status)
        self.assertTrue(member.may_remain_attached)
        self.assertEqual(member.leftover_path, member.vhdx_path)
        self.assertTrue(Path(member.leftover_path).exists())
        native = self.native(runner, slot)
        self.assertEqual(native.detaches, [native.handle] if attempted else [])
        self.assertTrue(member.cleanup_identity["file_id"])
        self.assertIsNotNone(member.cleanup_attachment_identity)
        return member

    def test_legacy_pathname_detach_is_never_dispatched(self):
        # Before the fix this reproduces the cleanup failure, even though all
        # four capability checks passed. Legacy DiskPart detach must be unused.
        runner = fixtures.FakeTogetherRunner()
        runner.detach = Mock(side_effect=OSError("legacy DiskPart detach rejected"))
        result = self.run_validation(runner)
        self.assertEqual(result.status, "READY", result.diagnostic_details)
        runner.detach.assert_not_called()
        self.fixture.assert_clean()

    def test_four_original_handles_detach_close_then_delete_exact_eight_gib_members(self):
        runner = fixtures.FakeTogetherRunner()
        delete = OwnedTemporaryFile.delete
        deleted = []

        def checked_delete(owner):
            native = runner.attachment_natives[owner.path]
            self.assertEqual(native.detaches, [native.handle])
            self.assertEqual(native.closed, [native.handle])
            self.assertFalse(native.attached)
            self.assertEqual(native.logical_bytes, 8192 * 1024**2)
            deleted.append(owner.path)
            return delete(owner)

        with patch.object(OwnedTemporaryFile, "delete", checked_delete):
            result = self.run_validation(runner)
        self.assertEqual(result.status, "READY", result.diagnostic_details)
        self.assertEqual(len(deleted), 4)
        natives = tuple(runner.attachment_natives.values())
        self.assertEqual(len({id(n.handle) for n in natives}), 4)
        self.assertEqual(len({n.image_id for n in natives}), 4)
        self.assertTrue(all(m.cleanup_attachment_identity["attachment_verified"]
                            for m in result.members))
        self.assertTrue(all(m.disk.size_bytes == ELIGIBILITY_PROBE_BYTES for m in result.members))
        self.fixture.assert_clean()

    def test_disk_renumbering_preserves_exact_original_attachment_ownership(self):
        runner = fixtures.FakeTogetherRunner()
        self.after_inspection(runner, lambda: setattr(self.native(runner, 2), "number", 123))
        result = self.run_validation(runner)
        self.assertEqual(result.status, "READY", result.diagnostic_details)
        self.assertEqual(self.native(runner, 2).detaches, [self.native(runner, 2).handle])
        self.fixture.assert_clean()

    def test_wrong_virtual_identity_blocks_only_its_detach_and_delete(self):
        runner = fixtures.FakeTogetherRunner()
        self.after_inspection(runner, lambda: setattr(self.native(runner, 2), "unique_id", "FOREIGN"))
        result = self.run_validation(runner)
        member = self.assert_unresolved(result, runner)
        self.assertEqual(member.cleanup_attachment_identity["disk_unique_id"], "VIRTUAL-2")
        self.assertTrue(member.cleanup_attachment_identity["attachment_verified"])
        for slot in (1, 3, 4):
            self.assertEqual(self.native(runner, slot).detaches, [self.native(runner, slot).handle])
            self.assertEqual(list(self.fixture.roots[slot].iterdir()), [])

    def test_native_identity_change_after_provider_query_aborts_at_detach_boundary(self):
        for mutation in ("image_id", "disk_number", "detached"):
            with self.subTest(mutation=mutation):
                runner = fixtures.FakeTogetherRunner()

                def install_race():
                    native = self.native(runner, 2)

                    def change():
                        if mutation == "image_id":
                            native.image_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
                        elif mutation == "disk_number":
                            native.number += 1
                        else:
                            native.attached = False

                    native.after_query = change

                self.after_inspection(runner, install_race)
                result = self.run_validation(runner)
                self.assert_unresolved(result, runner)
                self._discard_test_artifacts(result)

    def test_missing_ambiguous_or_unavailable_mapping_never_authorizes_detach(self):
        for response in (None, [], {"disk_number": 9}, OSError("provider unavailable")):
            with self.subTest(response=response):
                runner = fixtures.FakeTogetherRunner()

                def lose_mapping():
                    self.receipt(runner, 2).query = Mock(
                        side_effect=response if isinstance(response, Exception) else None,
                        return_value=response,
                    )

                self.after_inspection(runner, lose_mapping)
                result = self.run_validation(runner)
                self.assert_unresolved(result, runner)
                self._discard_test_artifacts(result)

    def test_foreign_replacement_after_confirmation_gets_no_detach_or_deletion(self):
        runner = fixtures.FakeTogetherRunner()

        def replace_owned():
            path = self.receipt(runner, 2).owner.path
            path.rename(path.with_suffix(".original"))
            path.write_bytes(b"foreign replacement")

        self.after_inspection(runner, replace_owned)
        result = self.run_validation(runner)
        member = self.assert_unresolved(result, runner)
        self.assertEqual(Path(member.vhdx_path).read_bytes(), b"foreign replacement")
        self.assertTrue(Path(member.vhdx_path).with_suffix(".original").exists())

    def test_rename_remains_unresolved_when_the_old_path_is_absent(self):
        runner = fixtures.FakeTogetherRunner()

        def move_owned():
            path = self.receipt(runner, 2).owner.path
            path.rename(path.with_suffix(".moved"))

        self.after_inspection(runner, move_owned)
        result = self.run_validation(runner)
        member = result.members[1]
        self.assertEqual(member.status, "CLEANUP FAILED")
        self.assertEqual(result.status, "FAILED")
        self.assertFalse(Path(member.vhdx_path).exists())
        self.assertTrue(Path(member.vhdx_path).with_suffix(".moved").exists())
        self.assertEqual(self.native(runner, 2).detaches, [])
        self.assertTrue(member.cleanup_attachment_identity["attachment_verified"])

    def test_replacement_is_pinned_out_through_native_dispatch(self):
        runner = fixtures.FakeTogetherRunner()
        attempts = []

        def install_race():
            native = self.native(runner, 2)
            detach = native.virtual.DetachVirtualDisk

            def race(handle, flags, provider):
                path = self.receipt(runner, 2).owner.path
                with self.assertRaises(PermissionError):
                    path.rename(path.with_suffix(".raced"))
                attempts.append(True)
                return detach(handle, flags, provider)

            native.virtual.DetachVirtualDisk = race

        self.after_inspection(runner, install_race)
        result = self.run_validation(runner)
        self.assertEqual(result.status, "READY", result.diagnostic_details)
        self.assertEqual(attempts, [True])
        self.fixture.assert_clean()

    def test_native_success_while_still_attached_never_authorizes_delete_or_ready(self):
        runner = fixtures.FakeTogetherRunner()
        self.after_inspection(runner, lambda: setattr(self.native(runner, 2), "keep_attached", True))
        result = self.run_validation(runner)
        self.assert_unresolved(result, runner, attempted=True)
        self.assertTrue(self.native(runner, 2).attached)

    def test_native_detach_error_retains_receipt_and_continues_other_members(self):
        runner = fixtures.FakeTogetherRunner(detach_failure=2)
        result = self.run_validation(runner)
        self.assert_unresolved(result, runner, attempted=True)
        self.assertEqual([slot for action, slot in runner.events if action == "detach"], [4, 3, 2, 1])
        self.assertTrue(all(m.leftover_path is None for m in result.members if m.slot != 2))

    def test_native_handle_close_failure_keeps_the_file_and_cleanup_incomplete(self):
        runner = fixtures.FakeTogetherRunner()
        self.after_inspection(runner, lambda: setattr(
            self.native(runner, 2).kernel, "CloseHandle", Mock(return_value=False)
        ))
        result = self.run_validation(runner)
        member = self.assert_unresolved(result, runner, attempted=True)
        self.assertIn("handle release", member.cleanup_status)

    def test_later_attach_failure_cleans_only_previous_confirmed_attachments(self):
        runner = fixtures.FakeTogetherRunner(attach_failure=3)
        result = self.run_validation(runner)
        member = result.members[2]
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(member.status, "CLEANUP FAILED")
        self.assertTrue(member.may_remain_attached)
        self.assertTrue(Path(member.leftover_path).exists())
        self.assertTrue(member.cleanup_identity["file_id"])
        self.assertIsNone(member.cleanup_attachment_identity)
        self.assertNotIn(Path(member.vhdx_path), runner.attachment_natives)
        self.assertEqual([slot for action, slot in runner.events if action == "detach"], [2, 1])
        self.assertEqual(set(path.stem for path in runner.attached), {"slot3"})
        for slot in (1, 2, 4):
            self.assertEqual(list(self.fixture.roots[slot].iterdir()), [])

    def test_wrong_attachment_before_confirm_cannot_gain_cleanup_authority(self):
        runner = fixtures.FakeTogetherRunner()
        attach = runner.attach

        def wrong_attach(path, **kwargs):
            disk = attach(path, **kwargs)
            if path.stem == "slot2":
                return replace(disk, identity="FOREIGN", storage_unique_id="FOREIGN")
            return disk

        runner.attach = wrong_attach
        result = self.run_validation(runner)
        member = self.assert_unresolved(result, runner)
        self.assertFalse(member.cleanup_attachment_identity["attachment_verified"])
        self.assertEqual([slot for action, slot in runner.events if action == "detach"], [1])

    def test_missing_capture_support_fails_before_any_attach(self):
        runner = fixtures.FakeTogetherRunner()
        runner.capture_probe_attachment = None
        result = self.run_validation(runner)
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(runner.events, [])
        self.assertFalse(result.simultaneous_verified)

    def test_capture_follows_attach_while_continuous_file_guard_prevents_replacement(self):
        runner = fixtures.FakeTogetherRunner()
        capture = runner.capture_probe_attachment
        captures = []

        def checked_capture(path, owner):
            self.assertIn(path, runner.attached)
            with self.assertRaises(PermissionError):
                path.rename(path.with_suffix(".replaced"))
            captures.append(path)
            return capture(path, owner)

        runner.capture_probe_attachment = checked_capture
        result = self.run_validation(runner)
        self.assertEqual(result.status, "READY", result.diagnostic_details)
        self.assertEqual(len(captures), 4)
        self.fixture.assert_clean()

    def test_capture_failure_after_attach_preserves_unconfirmed_member(self):
        runner = fixtures.FakeTogetherRunner()
        capture = runner.capture_probe_attachment

        def failed_capture(path, owner):
            if path.stem == "slot3":
                raise OSError("native image identity unavailable")
            return capture(path, owner)

        runner.capture_probe_attachment = failed_capture
        result = self.run_validation(runner)
        member = result.members[2]
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(member.status, "CLEANUP FAILED")
        self.assertTrue(member.may_remain_attached)
        self.assertTrue(Path(member.leftover_path).exists())
        self.assertIsNone(member.cleanup_attachment_identity)
        self.assertNotIn(Path(member.vhdx_path), runner.attachment_natives)
        self.assertEqual([slot for action, slot in runner.events if action == "detach"], [2, 1])
        for slot in (1, 2, 4):
            self.assertEqual(list(self.fixture.roots[slot].iterdir()), [])

    def _discard_test_artifacts(self, result):
        # Subtest isolation only. These are tiny PC-local fixtures, not VHDXs.
        for member in result.members:
            path = Path(member.vhdx_path)
            self.assertTrue(path.resolve().is_relative_to(self.fixture.root.resolve()))
            if path.exists():
                path.unlink()
            if path.parent.exists():
                path.parent.rmdir()
            if path.parent.parent.exists():
                path.parent.parent.rmdir()


if __name__ == "__main__":
    unittest.main()
