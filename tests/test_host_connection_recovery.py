"""Explicit moved-host recovery uses fake inventory and disposable PC metadata only."""

import copy
import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, patch

from test_host_preparation import member

from usb_array_manager.services.host_preparation import (
    HostPreparationService,
    PreparationError,
    PreparationStore,
)
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
from usb_array_manager.services.slot_store import SlotStore, SlotStoreError


ERRORS = (PreparationError, SlotStoreError, ValueError, OSError)


def connected_host(*, transport=1, filesystem="NTFS", guid=None):
    return replace(
        member(1, filesystem, guid=guid),
        storage_unique_id=None,
        container_id=f"{{{transport}0000000-0000-4000-8000-000000000001}}",
        usb_device_id=r"USB\VID_0781&PID_5581\COMPLETE-USB-SERIAL-1",
        pnp_device_id=r"USBSTOR\DISK&VEN_SANDISK\COMPLETE-PNP-SERIAL-1",
        location_paths=(f"ROOT/CONNECTION-{transport}/PORT-1",),
    )


class HostConnectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.slots = SlotStore(self.root / "slots.json")
        self.store = PreparationStore(self.root / "host_preparation.json")
        self.original = connected_host()
        self.moved = connected_host(transport=2)
        self.slots.assign(self.original, 1)
        self.formatter = Mock()
        self.detector = Mock(return_value=[self.moved])
        self.service = self.make_service()
        self.service._record(
            1, "PREPARED", "Previously proven NTFS host", self.original,
            invalidate=True,
        )
        review = self.slots.review_connections([self.moved])
        self.slots.approve_connections(review, [self.moved])
        link_patch = patch(
            "usb_array_manager.services.host_connection._assert_volume_link"
        )
        self.link = link_patch.start()
        self.addCleanup(link_patch.stop)
        self.addCleanup(self.formatter.format.assert_not_called)

    def make_service(self):
        return HostPreparationService(
            self.slots, self.store, detector=self.detector,
            formatter=self.formatter, elevated=lambda: True,
            protected=(), sleep=lambda _: None,
        )

    def review(self):
        return self.service.review_connection(1, [self.moved])

    def approve(self, review=None):
        return self.service.approve_connection(
            review or self.review(), "RECHECK SLOT 1"
        )

    def assert_approval_rejected(self, review):
        before = self.store.path.read_bytes()
        with self.assertRaises(ERRORS):
            self.approve(review)
        self.assertEqual(self.store.path.read_bytes(), before)

    def remove_profiles(self):
        assignments = self.slots._read_assignments(self.slots.path)
        assignments[1].pop("connection_profiles")
        self.slots._save_assignments(assignments)

    def test_explicit_recovery_revalidates_current_host_and_accepts_ntfs(self):
        review = self.review()
        self.detector.reset_mock()
        result = self.approve(review)
        self.detector.assert_called()
        self.link.assert_called()
        self.assertEqual(
            self.link.call_args.args[1].casefold(),
            self.moved.host_volumes[0].identity.casefold(),
        )
        self.assertEqual(result.container_id, self.moved.container_id)
        self.assertEqual(result.slot, 1)
        self.assertEqual(self.service.status(1, [self.moved])[0], "PREPARED")
        self.assertEqual(
            self.service.inspect(1, [self.moved], ntfs=True).container_id,
            self.moved.container_id,
        )

    def test_polling_and_review_alone_do_not_authorize_or_modify_saved_state(self):
        before = self.store.path.read_bytes()
        slots_before = self.slots.path.read_bytes()
        for _ in range(3):
            self.assertEqual(self.service.status(1, [self.moved])[0], "BLOCKED")
            with self.assertRaises(ERRORS):
                self.service.inspect(1, [self.moved], ntfs=True)
        self.review()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.slots.path.read_bytes(), slots_before)

    def test_original_slot_evidence_and_connection_profile_remain_unchanged(self):
        slots_before = self.slots.path.read_bytes()
        original_reference = self.slots.preparation_reference(1)
        self.approve()
        self.assertEqual(self.slots.path.read_bytes(), slots_before)
        self.assertEqual(self.slots.preparation_reference(1), original_reference)
        self.assertIn("connection_authorization", self.store.load()["members"]["1"])

    def test_confirmation_requires_exact_slot_phrase(self):
        review = self.review()
        for phrase in ("", "RECHECK SLOT 2", "FORMAT SLOT 1", "recheck slot 1"):
            with self.subTest(phrase=phrase):
                before = self.store.path.read_bytes()
                with self.assertRaises(ERRORS):
                    self.service.approve_connection(review, phrase)
                self.assertEqual(self.store.path.read_bytes(), before)
        self.link.assert_not_called()

    def test_changed_container_after_confirmation_aborts(self):
        review = self.review()
        self.detector.return_value = [connected_host(transport=3)]
        self.assert_approval_rejected(review)

    def test_changed_serial_after_confirmation_aborts(self):
        review = self.review()
        self.detector.return_value = [replace(self.moved, serial_number="FOREIGN")]
        self.assert_approval_rejected(review)

    def test_changed_volume_after_confirmation_aborts(self):
        review = self.review()
        volume = replace(
            self.moved.host_volumes[0],
            identity="\\\\?\\Volume{99999999-9999-4999-8999-999999999999}\\",
        )
        self.detector.return_value = [replace(self.moved, host_volumes=(volume,))]
        self.assert_approval_rejected(review)

    def test_missing_strong_evidence_after_confirmation_aborts(self):
        review = self.review()
        self.detector.return_value = [replace(self.moved, pnp_device_id=None)]
        self.assert_approval_rejected(review)

    def test_duplicate_physical_candidates_after_confirmation_abort(self):
        review = self.review()
        self.detector.return_value = [
            self.moved, replace(self.moved, disk_number=99, device_path=r"\\.\PHYSICALDRIVE99")
        ]
        self.assert_approval_rejected(review)

    def test_physical_volume_association_failure_aborts_without_metadata_commit(self):
        review = self.review()
        self.link.side_effect = ValueError("Volume belongs to another physical USB")
        self.assert_approval_rejected(review)

    def test_unapproved_connection_cannot_be_reviewed(self):
        self.remove_profiles()
        before = self.store.path.read_bytes()
        with self.assertRaises(ERRORS):
            self.review()
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_removed_profile_invalidates_persisted_host_authorization(self):
        self.approve()
        self.remove_profiles()
        with self.assertRaises(ERRORS):
            self.service.inspect(1, [self.moved], ntfs=True)
        self.assertEqual(self.service.status(1, [self.moved])[0], "BLOCKED")

    def test_duplicate_serial_after_approval_revokes_current_use(self):
        self.approve()
        other = replace(member(2, "NTFS"), serial_number=self.moved.serial_number)
        with self.assertRaises(ERRORS):
            self.service.inspect(1, [self.moved, other], ntfs=True)
        self.assertEqual(self.service.status(1, [self.moved, other])[0], "BLOCKED")

    def test_legacy_key_braced_container_and_missing_redundant_serial_are_supported(self):
        state = self.store.load()
        physical = state["members"]["1"]["key"]["physical"]
        physical["container_id"] = self.original.container_id
        physical.pop("serial_number", None)
        self.store.save(state)
        self.approve()
        self.assertEqual(self.service.status(1, [self.moved])[0], "PREPARED")

    def test_original_connection_stays_strict_and_requires_fresh_recheck(self):
        self.approve()
        self.assertEqual(self.service.status(1, [self.original])[0], "REVALIDATION REQUIRED")
        self.detector.return_value = [self.original]
        self.service.recheck(1)
        self.assertEqual(self.service.status(1, [self.original])[0], "PREPARED")

    def test_volume_change_after_approval_blocks_current_use(self):
        self.approve()
        changed = replace(self.moved, host_volumes=(replace(self.moved.host_volumes[0],
            identity="\\\\?\\Volume{99999999-9999-4999-8999-999999999999}\\"),))
        with self.assertRaises(ERRORS):
            self.service.inspect(1, [changed], ntfs=True)

    def test_slot_revision_change_after_review_rejects_commit(self):
        review = self.review()
        assignments = self.slots._read_assignments(self.slots.path)
        assignments[1]["future_identity_evidence"] = "written after review"
        self.slots._save_assignments(assignments)
        self.assert_approval_rejected(review)

    def test_stale_preparation_snapshot_cannot_erase_new_running_cleanup(self):
        review = self.review()
        token = ProbeCleanupGate(self.store).begin(self.original)
        newest = self.store.path.read_bytes()
        with self.assertRaises(ERRORS):
            self.approve(review)
        self.assertEqual(self.store.path.read_bytes(), newest)
        record = self.store.load()["probe_cleanup"]["records"][0]
        self.assertEqual((record["id"], record["state"]), (token, "RUNNING"))
        self.assertTrue(ProbeCleanupGate(self.store).block_reason())

    def test_concurrent_preparation_commit_during_final_link_proof_is_not_overwritten(self):
        review = self.review()
        newest = []

        def external_commit(*_):
            state = self.store.load()
            state["new_safety_evidence"] = {"must_remain": True}
            self.store.save(state)
            newest.append(self.store.path.read_bytes())

        self.link.side_effect = external_commit
        with self.assertRaises(ERRORS):
            self.approve(review)
        self.assertEqual(self.store.path.read_bytes(), newest[0])
        self.assertNotIn("connection_authorization", self.store.load()["members"]["1"])

    def test_slot_change_during_final_volume_proof_aborts(self):
        review = self.review()
        before = self.store.path.read_bytes()
        self.link.side_effect = lambda *_: self.remove_profiles()
        with self.assertRaises(ERRORS):
            self.approve(review)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_success_preserves_unknown_fields_cleanup_history_and_invalidates_validation(self):
        state = self.store.load()
        state["future_application_state"] = {"must": ["survive"]}
        state["members"]["1"]["future_member_evidence"] = {"keep": True}
        state["probe_cleanup"] = {
            "version": 1,
            "records": [{
                "id": "resolved-before-recovery", "state": "RESOLVED",
                "source": asdict(self.original), "result": {},
                "resolution": "No artifact created",
            }],
        }
        state["validation"] = {"previous_validation": "must expire"}
        previous_generation = state["generation"]
        self.store.save(state)
        journal = copy.deepcopy(self.store.load()["probe_cleanup"])
        self.approve()
        updated = self.store.load()
        self.assertEqual(updated["generation"], previous_generation + 1)
        self.assertIsNone(updated["validation"])
        self.assertEqual(updated["probe_cleanup"], journal)
        self.assertEqual(updated["future_application_state"], {"must": ["survive"]})
        self.assertEqual(updated["members"]["1"]["future_member_evidence"], {"keep": True})

    def test_restart_retains_explicit_authorization_but_never_infers_it(self):
        reloaded = self.make_service()
        with self.assertRaises(ERRORS):
            reloaded.inspect(1, [self.moved], ntfs=True)
        self.approve()
        reloaded = self.make_service()
        self.assertEqual(reloaded.status(1, [self.moved])[0], "PREPARED")

    def test_authorization_never_approves_fat32_or_formatting(self):
        self.approve()
        fat = replace(
            self.moved, filesystem_types=("FAT32",),
            host_volumes=(replace(self.moved.host_volumes[0], filesystem="FAT32"),),
        )
        for target, ntfs in ((fat, False), (fat, True), (self.moved, False)):
            with self.subTest(ntfs=ntfs, filesystem=target.filesystem_types):
                with self.assertRaises(ERRORS):
                    self.service.inspect(1, [target], ntfs=ntfs)

    def test_missing_previously_validated_ntfs_observation_cannot_authorize(self):
        state = self.store.load()
        state["members"]["1"].pop("observation")
        self.store.save(state)
        with self.assertRaises(ERRORS):
            self.review()

    def test_conflicting_saved_preparation_key_and_observation_cannot_authorize(self):
        state = self.store.load()
        state["members"]["1"]["key"]["serial"] = "CONFLICTING-SERIAL"
        self.store.save(state)
        with self.assertRaises(ERRORS):
            self.review()

    def test_previously_saved_volume_identity_must_match(self):
        state = self.store.load()
        state["members"]["1"]["observation"]["host_volumes"][0]["identity"] = (
            "\\\\?\\Volume{12345678-1234-4234-8234-123456789012}\\"
        )
        self.store.save(state)
        with self.assertRaises(ERRORS):
            self.review()

    def test_in_progress_preparation_cannot_be_reauthorized(self):
        state = self.store.load()
        state["members"]["1"]["status"] = "FORMATTING"
        self.store.save(state)
        with self.assertRaises(ERRORS):
            self.review()

    def test_different_current_letter_and_disk_number_do_not_define_identity(self):
        volume = replace(self.moved.host_volumes[0], drive_letter="Z:")
        self.moved = replace(
            self.moved, drive_letters=("Z:",), host_volumes=(volume,),
            disk_number=77, device_path=r"\\.\PHYSICALDRIVE77",
        )
        self.detector.return_value = [self.moved]
        self.assertEqual(self.approve().host_volumes[0].identity, volume.identity)

    def test_unknown_authorization_policy_fails_closed_after_restart(self):
        self.approve()
        state = self.store.load()
        state["members"]["1"]["connection_authorization"]["policy_version"] = 999
        self.store.save(state)
        with self.assertRaises(ERRORS):
            self.make_service().inspect(1, [self.moved], ntfs=True)

    def test_postformat_saved_ntfs_guid_is_used_instead_of_old_fat32_assignment(self):
        old_guid = "\\\\?\\Volume{22222222-2222-4222-8222-222222222222}\\"
        slots = SlotStore(self.root / "preformat_slots.json")
        before_format = connected_host(filesystem="FAT32", guid=old_guid)
        slots.assign(before_format, 1)
        slots.approve_connections(slots.review_connections([self.moved]), [self.moved])
        self.service.slots = slots
        result = self.approve()
        self.assertEqual(result.host_volumes[0].identity, self.original.host_volumes[0].identity)
        self.assertNotEqual(result.host_volumes[0].identity, old_guid)
        saved = json.loads(slots.path.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["slots"]["1"]["last_known_device"]["host_volumes"][0]["identity"],
            old_guid,
        )
