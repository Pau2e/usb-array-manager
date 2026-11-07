"""Approved USB connection changes use disposable JSON; no USB/VHDX operations."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from test_slot_store import make_device

from usb_array_manager.services.physical_identity import compare_physical
from usb_array_manager.services.slot_store import (
    SlotConflictError,
    SlotStore,
    SlotStoreError,
)


def connection_member(number=1, *, transport=1):
    return replace(
        make_device(
            serial=f"SERIAL-{number}",
            container_id=f"{{{transport}0000000-0000-4000-8000-{number:012d}}}",
            usb_device_id=rf"USB\VID_0781&PID_5581\FULL-PARENT-{number}",
            pnp_device_id=rf"USBSTOR\DISK&VEN_SANDISK\FULL-MEMBER-{number}",
            location=f"ROOT-{transport}/PORT-{number}",
        ),
        storage_unique_id=f"STORAGE-{number}",
        storage_unique_id_format="3",
        is_removable=True,
        is_boot_disk=False,
        is_system_disk=False,
        is_read_only=False,
        is_offline=False,
        disk_number=number + 3,
        filesystem_types=("NTFS",),
    )


class SlotConnectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = SlotStore(Path(temporary.name) / "slots.json")
        self.original = connection_member()
        self.current = connection_member(transport=2)
        self.store.assign(self.original, 1)

    def document(self):
        return json.loads(self.store.path.read_text(encoding="utf-8"))

    def record(self, slot=1):
        return self.document()["slots"][str(slot)]

    def approve(self, devices=None):
        devices = devices if devices is not None else [self.current]
        review = self.store.review_connections(devices)
        self.store.approve_connections(review, devices)
        return review

    def assert_review_rejected(self, devices):
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotStoreError):
            self.store.review_connections(devices)
        self.assertEqual(self.store.path.read_bytes(), before)

    def assert_approval_rejected(self, review, devices):
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotStoreError):
            self.store.approve_connections(review, devices)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_ordinary_port_swap_letter_change_and_disk_renumber_keep_slot(self):
        moved = replace(
            self.original,
            location_paths=("COMPLETELY-DIFFERENT-HUB/PORT-4",),
            drive_letters=("Z:",),
            disk_number=99,
            device_path=r"\\.\PHYSICALDRIVE99",
        )
        displayed = self.store.reconcile([moved])
        self.assertEqual([(d.slot, d.is_connected) for d in displayed], [(1, True)])
        self.assertNotIn("connection_profiles", self.record())

    def test_container_transition_is_not_automatically_learned(self):
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotConflictError):
            self.store.reconcile([self.current])
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertNotIn("connection_profiles", self.record())

    def test_review_without_confirmation_does_not_change_saved_bytes(self):
        before = self.store.path.read_bytes()
        review = self.store.review_connections([self.current])
        self.assertEqual([slot for slot, _ in review.candidates], [1])
        self.assertEqual(self.store.path.read_bytes(), before)
        with self.assertRaises(SlotConflictError):
            self.store.reconcile([self.current])

    def test_explicit_approval_preserves_original_identity_and_preparation_evidence(self):
        original = self.record()
        self.approve()
        updated = self.record()
        for field, value in original.items():
            self.assertEqual(updated[field], value, field)
        self.assertEqual(len(updated["connection_profiles"]), 1)
        self.assertEqual(
            updated["connection_profiles"][0]["reference"]["container_id"],
            self.current.container_id,
        )

    def test_restart_recognizes_both_original_and_approved_connection(self):
        self.approve()
        before = self.record()["identity"]
        for member in (self.current, self.original, self.current):
            with self.subTest(container=member.container_id):
                store = SlotStore(self.store.path)
                displayed = store.reconcile([member])
                self.assertEqual([(d.slot, d.is_connected) for d in displayed], [(1, True)])
                self.assertEqual(self.record()["identity"], before)

    def test_approved_connection_can_move_ports_without_a_new_approval(self):
        self.approve()
        moved = replace(
            self.current,
            location_paths=("HUB-B/PORT-2",),
            drive_letters=("Y:",),
            disk_number=88,
            device_path=r"\\.\PHYSICALDRIVE88",
        )
        self.assertEqual(SlotStore(self.store.path).reconcile([moved])[0].slot, 1)
        self.assertEqual(len(self.record()["connection_profiles"]), 1)

    def test_four_members_recover_together_and_keep_slots_after_reordering(self):
        for slot in range(2, 5):
            self.store.assign(connection_member(slot), slot)
        current = [connection_member(slot, transport=2) for slot in range(1, 5)]
        self.approve(current)
        moved = [
            replace(member, location_paths=(f"NEW-PORT-{5-index}",), disk_number=40+index)
            for index, member in enumerate(reversed(current), 1)
        ]
        displayed = SlotStore(self.store.path).reconcile(moved)
        self.assertEqual(
            [(d.serial_number, d.slot) for d in displayed],
            [(f"SERIAL-{slot}", slot) for slot in range(1, 5)],
        )

    def test_no_change_is_not_presented_as_a_recovery(self):
        self.assert_review_rejected([self.original])

    def test_other_conflicting_identity_fields_reject_connection_review(self):
        for field, value in (
            ("serial_number", "OTHER"),
            ("usb_device_id", "USB\\OTHER"),
            ("pnp_device_id", "USBSTOR\\OTHER"),
            ("storage_unique_id", "OTHER"),
            ("storage_unique_id_format", "OTHER"),
            ("model", "OTHER"),
            ("capacity_bytes", self.current.capacity_bytes + 512),
        ):
            with self.subTest(field=field):
                self.assert_review_rejected([replace(self.current, **{field: value})])

    def test_missing_required_or_saved_strong_evidence_rejects_review(self):
        for field in (
            "serial_number", "usb_device_id", "pnp_device_id", "container_id",
            "storage_unique_id", "storage_unique_id_format", "model", "capacity_bytes",
        ):
            with self.subTest(field=field):
                self.assert_review_rejected([replace(self.current, **{field: None})])

    def test_invalid_or_zero_container_is_not_a_connection_profile(self):
        for value in ("UNKNOWN", "{00000000-0000-0000-0000-000000000000}"):
            with self.subTest(value=value):
                self.assert_review_rejected([replace(self.current, container_id=value)])

    def test_disconnected_candidate_is_rejected(self):
        self.assert_review_rejected([replace(self.current, is_connected=False)])

    def test_duplicate_candidates_are_rejected(self):
        duplicate = replace(self.current, disk_number=90, location_paths=("OTHER",))
        self.assert_review_rejected([self.current, duplicate])

    def test_container_shared_with_another_current_device_is_rejected(self):
        other = replace(connection_member(2, transport=2), container_id=self.current.container_id)
        self.assert_review_rejected([self.current, other])

    def test_usb_identity_shared_with_conflicting_candidate_is_rejected(self):
        other = replace(connection_member(2, transport=2), usb_device_id=self.current.usb_device_id)
        self.assert_review_rejected([self.current, other])

    def test_new_container_reserved_by_disconnected_member_is_rejected(self):
        other = replace(connection_member(2), container_id=self.current.container_id)
        self.store.assign(other, 2)
        self.assert_review_rejected([self.current])

    def test_target_identity_change_after_confirmation_aborts_without_save(self):
        review = self.store.review_connections([self.current])
        for changed in (
            replace(self.current, container_id=connection_member(transport=3).container_id),
            replace(self.current, serial_number="OTHER"),
            replace(self.current, storage_unique_id="OTHER"),
            replace(self.current, is_connected=False),
        ):
            with self.subTest(changed=changed):
                self.assert_approval_rejected(review, [changed])

    def test_target_disappears_after_confirmation_aborts_without_save(self):
        review = self.store.review_connections([self.current])
        self.assert_approval_rejected(review, [])

    def test_duplicate_appears_after_confirmation_aborts_without_save(self):
        review = self.store.review_connections([self.current])
        self.assert_approval_rejected(review, [self.current, self.current])

    def test_only_volatile_location_changes_after_review_remain_allowed(self):
        review = self.store.review_connections([self.current])
        moved = replace(
            self.current, disk_number=99, device_path=r"\\.\PHYSICALDRIVE99",
            drive_letters=("Z:",), location_paths=("NEW-PORT",),
        )
        self.store.approve_connections(review, [moved])
        self.assertEqual(self.store.reconcile([moved])[0].slot, 1)

    def test_stale_review_cannot_overwrite_another_store_write(self):
        review = self.store.review_connections([self.current])
        newer = SlotStore(self.store.path)
        newer.assign(connection_member(2), 2)
        self.assert_approval_rejected(review, [self.current])
        self.assertEqual(self.store.reserved_slots(), {1, 2})

    def test_unknown_root_and_record_fields_survive_approval(self):
        document = self.document()
        document["future_field"] = {"keep": [1, 2, 3]}
        document["slots"]["1"]["future_member_field"] = {"keep": True}
        self.store.path.write_text(json.dumps(document), encoding="utf-8")
        self.approve()
        self.assertEqual(self.document()["future_field"], {"keep": [1, 2, 3]})
        self.assertEqual(self.record()["future_member_field"], {"keep": True})

    def test_profile_approval_does_not_upgrade_destructive_preparation_proof(self):
        reference = self.store.preparation_reference(1)
        self.assertFalse(compare_physical(reference, self.current).proven)
        self.approve()
        self.store.reconcile([self.current])
        self.assertEqual(self.store.preparation_reference(1), reference)
        self.assertFalse(compare_physical(self.store.preparation_reference(1), self.current).proven)
        with self.assertRaises(SlotStoreError):
            self.store.record_preparation_identity(1, [self.current])

    def test_usb_parent_container_chain_works_without_storage_unique_id(self):
        self.original = replace(self.original, storage_unique_id=None, storage_unique_id_format=None)
        self.current = replace(self.current, storage_unique_id=None, storage_unique_id_format=None)
        self.store = SlotStore(self.store.path.with_name("usb-only.json"))
        self.store.assign(self.original, 1)
        self.approve()
        self.assertEqual(SlotStore(self.store.path).reconcile([self.current])[0].slot, 1)
        self.assertFalse(compare_physical(self.store.preparation_reference(1), self.current).proven)

    def test_existing_preparation_identity_proof_is_preserved_by_connection_review(self):
        self.store.record_preparation_identity(1, [self.original])
        before = self.record()["preparation_identity"]
        self.approve()
        self.assertEqual(self.record()["preparation_identity"], before)
        self.assertFalse(compare_physical(self.store.preparation_reference(1), self.current).proven)

    def test_new_storage_identity_requires_separate_review_not_connection_approval(self):
        original = replace(self.original, storage_unique_id=None, storage_unique_id_format=None)
        self.store = SlotStore(self.store.path.with_name("new-storage-id.json"))
        self.store.assign(original, 1)
        for identifier, identifier_format in (
            ("NEW-IDENTITY", None), (None, "3"), ("NEW-IDENTITY", "3"),
        ):
            with self.subTest(identifier=identifier, identifier_format=identifier_format):
                current = replace(self.current, storage_unique_id=identifier,
                                  storage_unique_id_format=identifier_format)
                self.assert_review_rejected([current])

    def test_profile_cannot_introduce_unreviewed_storage_evidence(self):
        original = replace(self.original, storage_unique_id=None, storage_unique_id_format=None)
        self.store = SlotStore(self.store.path.with_name("injected-storage-id.json"))
        self.store.assign(original, 1)
        first = replace(self.current, storage_unique_id=None, storage_unique_id_format=None)
        self.approve([first])
        document = self.document()
        document["slots"]["1"]["connection_profiles"][0]["reference"]["storage_unique_id"] = "UNREVIEWED"
        self.store.path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(SlotStoreError):
            SlotStore(self.store.path).reconcile([first])

    def test_profile_conflicting_with_original_strong_evidence_fails_closed(self):
        self.approve()
        document = self.document()
        document["slots"]["1"]["connection_profiles"][0]["reference"]["storage_unique_id"] = "CONFLICTING"
        self.store.path.write_text(json.dumps(document), encoding="utf-8")
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotStoreError):
            SlotStore(self.store.path).reconcile([self.current])
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_approved_container_never_authorizes_an_unapproved_usb_identity(self):
        self.approve()
        for field in ("serial_number", "usb_device_id", "pnp_device_id", "storage_unique_id"):
            before = self.store.path.read_bytes()
            with self.subTest(field=field), self.assertRaises(SlotConflictError):
                self.store.reconcile([replace(self.current, **{field: "OTHER"})])
            self.assertEqual(self.store.path.read_bytes(), before)

    def test_profile_does_not_accept_missing_evidence_that_was_saved_at_approval(self):
        self.approve()
        for field in ("serial_number", "usb_device_id", "pnp_device_id", "storage_unique_id"):
            before = self.store.path.read_bytes()
            with self.subTest(field=field), self.assertRaises(SlotConflictError):
                self.store.reconcile([replace(self.current, **{field: None})])
            self.assertEqual(self.store.path.read_bytes(), before)

    def test_profile_cannot_choose_one_of_duplicate_devices(self):
        self.approve()
        before = self.store.path.read_bytes()
        try:
            displayed = self.store.reconcile([self.current, self.current])
        except SlotConflictError:
            pass
        else:
            self.assertTrue(all(d.slot is None for d in displayed if d.is_connected))
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_approved_profile_still_blocks_new_shared_identity_ambiguity(self):
        self.approve()
        for field in ("container_id", "usb_device_id", "pnp_device_id", "serial_number"):
            other = replace(connection_member(2, transport=2),
                            **{field: getattr(self.current, field)})
            before = self.store.path.read_bytes()
            with self.subTest(field=field):
                try:
                    displayed = self.store.reconcile([self.current, other])
                except SlotConflictError:
                    pass
                else:
                    self.assertTrue(all(d.slot is None for d in displayed if d.is_connected))
            self.assertEqual(self.store.path.read_bytes(), before)

    def test_original_and_approved_alias_present_together_keep_slot_ambiguous(self):
        self.approve()
        before = self.store.path.read_bytes()
        for members in ([self.original, self.current], [self.current, self.original]):
            with self.subTest(first_container=members[0].container_id):
                try:
                    displayed = self.store.reconcile(members)
                except SlotConflictError:
                    pass
                else:
                    self.assertTrue(all(d.slot is None for d in displayed if d.is_connected))
                self.assertIn(1, self.store.ambiguous_slots(members))
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_original_connection_cannot_bypass_shared_identity_block_after_approval(self):
        self.approve()
        before = self.store.path.read_bytes()
        for field in ("usb_device_id", "pnp_device_id", "serial_number", "storage_unique_id"):
            other = replace(connection_member(2), **{field: getattr(self.original, field)})
            for members in ([self.original, other], [other, self.original]):
                with self.subTest(field=field, first_container=members[0].container_id):
                    try:
                        displayed = self.store.reconcile(members)
                    except SlotConflictError:
                        pass
                    else:
                        self.assertTrue(all(d.slot is None for d in displayed if d.is_connected))
                    self.assertIn(1, self.store.ambiguous_slots(members))
                    self.assertEqual(self.store.path.read_bytes(), before)

    def test_duplicate_saved_profiles_fail_closed(self):
        self.approve()
        document = self.document()
        profiles = document["slots"]["1"]["connection_profiles"]
        profiles.append(dict(profiles[0]))
        self.store.path.write_text(json.dumps(document), encoding="utf-8")
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotStoreError):
            SlotStore(self.store.path).reconcile([self.current])
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_unknown_profile_version_fails_closed(self):
        self.approve()
        document = self.document()
        document["slots"]["1"]["connection_profiles"][0]["policy_version"] = 999
        self.store.path.write_text(json.dumps(document), encoding="utf-8")
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotStoreError):
            SlotStore(self.store.path).reconcile([self.current])
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_malformed_profile_reference_fails_closed(self):
        self.approve()
        document = self.document()
        document["slots"]["1"]["connection_profiles"][0]["reference"] = None
        self.store.path.write_text(json.dumps(document), encoding="utf-8")
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotStoreError):
            SlotStore(self.store.path).reconcile([self.current])
        self.assertEqual(self.store.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
