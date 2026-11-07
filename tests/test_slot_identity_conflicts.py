"""Reservation regressions use disposable JSON metadata only; no storage I/O."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import test_batch_operations as gui_fixtures
from test_physical_identity_reconciliation import legacy_member
from test_slot_store import make_device

from usb_array_manager.services.slot_store import (
    SlotConflictError,
    SlotStore,
    SlotStoreError,
)


class ReservationConflictTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SlotStore(Path(self.temp.name) / "slots.json")
        self.original = replace(
            make_device(
                serial="ORIGINAL", container_id="{00112233-4455-6677-8899-000000000001}"
            ),
            storage_unique_id="STORAGE-1",
            storage_unique_id_format="3",
        )
        self.store.assign(self.original, 1)

    def record(self, slot=1):
        return json.loads(self.store.path.read_text(encoding="utf-8"))["slots"][
            str(slot)
        ]

    def assert_rejected(self, candidate, field=None):
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotConflictError) as failure:
            self.store.reconcile([candidate])
        if field:
            self.assertIn(field, str(failure.exception))
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store.ambiguous_slots([candidate]), {1})

    def test_exact_strong_identity_accepted_without_changing_reservation(self):
        before = self.record()
        displayed = self.store.reconcile([self.original])
        self.assertEqual([(d.slot, d.is_connected) for d in displayed], [(1, True)])
        self.assertEqual(self.record(), before)

    def test_same_model_capacity_different_serial_is_rejected(self):
        self.assert_rejected(
            replace(self.original, serial_number="REPLACEMENT"), "serial_number"
        )

    def test_same_model_capacity_different_container_is_rejected(self):
        self.assert_rejected(
            replace(
                self.original, container_id="{00112233-4455-6677-8899-000000000099}"
            ),
            "container_id",
        )

    def test_one_conflicting_strong_field_vetoes_all_other_matching_fields(self):
        for field in (
            "storage_unique_id",
            "storage_unique_id_format",
            "container_id",
            "usb_device_id",
            "pnp_device_id",
            "serial_number",
        ):
            with self.subTest(field=field):
                self.assert_rejected(
                    replace(self.original, **{field: "CONFLICT"}), field
                )

    def test_original_shared_port_reproduction_cannot_overwrite_any_identity(self):
        replacement = replace(
            self.original,
            serial_number="OTHER",
            storage_unique_id="OTHER",
            container_id="OTHER",
            usb_device_id="OTHER",
            pnp_device_id="OTHER",
        )
        self.assert_rejected(replacement, "conflicting strong evidence")

    def test_weak_candidate_cannot_overwrite_established_strong_reservation(self):
        candidate = replace(
            self.original,
            storage_unique_id=None,
            storage_unique_id_format=None,
            container_id=None,
            usb_device_id=None,
            pnp_device_id=None,
        )
        self.assert_rejected(candidate, "strong identity unavailable")

    def test_missing_optional_container_is_not_a_conflict_or_an_evidence_downgrade(
        self,
    ):
        before = self.record()
        candidate = replace(self.original, container_id=None, drive_letters=("Z:",))
        displayed = self.store.reconcile([candidate])
        self.assertEqual(displayed[0].slot, 1)
        self.assertEqual(displayed[0].drive_letters, ("Z:",))
        self.assertEqual(self.record()["identity"], before["identity"])
        self.assertEqual(
            self.record()["preparation_reference"], before["preparation_reference"]
        )
        # A later conflicting value must still be rejected after that refresh.
        self.assert_rejected(
            replace(candidate, container_id="CONFLICT"), "container_id"
        )

    def test_missing_optional_storage_format_does_not_conflict_with_same_raw_id(self):
        candidate = replace(self.original, storage_unique_id_format=None)
        self.assertEqual(self.store.reconcile([candidate])[0].slot, 1)
        self.assertEqual(self.record()["identity"]["storage_unique_id"], "3:STORAGE-1")
        self.assertEqual(self.store.reconcile([candidate])[0].slot, 1)

    def test_ambiguous_strong_candidates_cannot_be_disambiguated_by_weak_port(self):
        before = self.store.path.read_bytes()
        duplicate = replace(
            self.original,
            location_paths=("OTHER-PORT",),
            device_path=r"\\.\PHYSICALDRIVE99",
        )
        displayed = self.store.reconcile([self.original, duplicate])
        self.assertTrue(all(d.slot is None for d in displayed if d.is_connected))
        self.assertEqual(self.store.ambiguous_slots([self.original, duplicate]), {1})
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_ambiguous_same_model_legacy_candidates_remain_blocked(self):
        legacy = replace(
            self.original,
            storage_unique_id=None,
            storage_unique_id_format=None,
            container_id=None,
            usb_device_id=None,
            pnp_device_id=None,
            serial_number=None,
        )
        self.store = SlotStore(Path(self.temp.name) / "legacy.json")
        self.store.assign(legacy, 1)
        before = self.store.path.read_bytes()
        displayed = self.store.reconcile([legacy, replace(legacy, device_path="OTHER")])
        self.assertTrue(all(d.slot is None for d in displayed if d.is_connected))
        self.assertEqual(self.store.ambiguous_slots([legacy, legacy]), {1})
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_unique_legacy_location_display_does_not_promote_new_strong_evidence(self):
        legacy = replace(
            self.original,
            storage_unique_id=None,
            storage_unique_id_format=None,
            container_id=None,
            usb_device_id=None,
            pnp_device_id=None,
        )
        self.store = SlotStore(Path(self.temp.name) / "legacy.json")
        self.store.assign(legacy, 1)
        before = self.store.path.read_bytes()
        displayed = self.store.reconcile([self.original])
        self.assertEqual(displayed[0].slot, 1)
        self.assertEqual(self.store.path.read_bytes(), before)
        with self.assertRaises(SlotStoreError):
            self.store.record_preparation_identity(1, [self.original])
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_explicit_legacy_upgrade_requires_unique_existing_physical_proof(self):
        legacy = replace(legacy_member(), slot=None)
        self.store = SlotStore(Path(self.temp.name) / "legacy-proven.json")
        self.store.assign(legacy, 1)
        original = self.record()
        current = replace(
            legacy, storage_unique_id="NEWLY-AVAILABLE-ID", storage_unique_id_format="3"
        )
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotStoreError):
            self.store.record_preparation_identity(1, [current, current])
        self.assertEqual(self.store.path.read_bytes(), before)
        proof = self.store.record_preparation_identity(1, [current])
        self.assertEqual(
            proof["reference"]["storage_unique_id"], current.storage_unique_id
        )
        self.assertEqual(self.record()["identity"], original["identity"])
        self.assertEqual(self.store.reconcile([current])[0].slot, 1)
        self.assert_rejected(
            replace(current, storage_unique_id="CONFLICT"), "storage_unique_id"
        )

    def test_forged_slot_cannot_replace_move_or_release_saved_reservation(self):
        before = self.store.path.read_bytes()
        candidate = replace(self.original, slot=1, serial_number="OTHER")
        for target in (1, 2, None):
            with self.subTest(target=target), self.assertRaises(SlotConflictError):
                self.store.assign(candidate, target)
            self.assertEqual(self.store.path.read_bytes(), before)

    def test_weak_claimed_slot_cannot_replace_move_or_release_strong_reservation(self):
        before = self.store.path.read_bytes()
        candidate = replace(
            self.original,
            slot=1,
            storage_unique_id=None,
            storage_unique_id_format=None,
            container_id=None,
            usb_device_id=None,
            pnp_device_id=None,
        )
        for target in (1, 2, None):
            with self.subTest(target=target), self.assertRaises(SlotConflictError):
                self.store.assign(candidate, target)
            self.assertEqual(self.store.path.read_bytes(), before)

    def test_explicit_move_of_correct_member_preserves_reservation_evidence(self):
        original = self.record()
        candidate = replace(self.original, slot=1, container_id=None)
        self.store.assign(candidate, 2)
        self.assertEqual(self.store.reserved_slots(), {2})
        self.assertEqual(self.record(2), original)

    def test_reconciliation_failure_does_not_save_other_successful_refreshes(self):
        second = replace(
            make_device(
                serial="SECOND",
                container_id="SECOND",
                usb_device_id="SECOND",
                pnp_device_id="SECOND",
                location="OTHER-PORT",
            ),
            storage_unique_id="SECOND",
        )
        self.store.assign(second, 2)
        before = self.store.path.read_bytes()
        with self.assertRaises(SlotConflictError):
            self.store.reconcile(
                [
                    replace(self.original, drive_letters=("Z:",)),
                    replace(second, serial_number="CONFLICT"),
                ]
            )
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_correct_unique_members_reconcile_after_reordering_and_renumbering(self):
        second = replace(
            make_device(
                serial="SECOND",
                container_id="SECOND",
                usb_device_id="SECOND",
                pnp_device_id="SECOND",
                location="OTHER-PORT",
            ),
            storage_unique_id="SECOND",
        )
        self.store.assign(second, 2)
        moved = replace(
            self.original,
            disk_number=99,
            device_path=r"\\.\PHYSICALDRIVE99",
            drive_letters=("Z:",),
        )
        displayed = self.store.reconcile([second, moved])
        self.assertEqual(
            [(d.serial_number, d.slot) for d in displayed],
            [("ORIGINAL", 1), ("SECOND", 2)],
        )

    def test_old_identity_without_serial_key_still_checks_saved_snapshot_serial(self):
        data = json.loads(self.store.path.read_text())
        data["slots"]["1"]["identity"].pop("serial_number")
        self.store.path.write_text(json.dumps(data), encoding="utf-8")
        self.assert_rejected(
            replace(self.original, serial_number="OTHER"), "serial_number"
        )

    def test_storage_id_with_colon_keeps_exact_raw_identity(self):
        original = replace(self.original, storage_unique_id="3:STORAGE-1")
        self.store = SlotStore(Path(self.temp.name) / "colon.json")
        self.store.assign(original, 1)
        self.assertEqual(self.store.reconcile([original])[0].slot, 1)
        self.assertEqual(
            self.record()["identity"]["storage_unique_id"], "3:3:STORAGE-1"
        )

    def test_legacy_storage_encoding_cannot_hide_conflicting_saved_identity(self):
        original = replace(self.original, storage_unique_id="3:STORAGE-1")
        self.store = SlotStore(Path(self.temp.name) / "conflicting-encoded.json")
        self.store.assign(original, 1)
        data = json.loads(self.store.path.read_text())
        # Saved format 3 makes this identity raw STORAGE-1, conflicting with
        # the immutable reference's raw 3:STORAGE-1.
        data["slots"]["1"]["identity"]["storage_unique_id"] = "3:STORAGE-1"
        self.store.path.write_text(json.dumps(data), encoding="utf-8")
        self.assert_rejected(original, "storage_unique_id")

    def test_old_collapsed_serial_fingerprint_cannot_hide_internal_whitespace_conflict(
        self,
    ):
        original = replace(self.original, serial_number="AB  C")
        self.store = SlotStore(Path(self.temp.name) / "whitespace.json")
        self.store.assign(original, 1)
        data = json.loads(self.store.path.read_text())
        data["slots"]["1"]["identity"].pop("serial_number")
        self.store.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.store.reconcile([original])[0].slot, 1)
        self.assert_rejected(replace(original, serial_number="AB C"), "serial_number")

    def test_conflicting_existing_ordinary_and_preparation_evidence_is_not_repaired_by_polling(
        self,
    ):
        data = json.loads(self.store.path.read_text())
        data["slots"]["1"]["last_known_device"]["serial_number"] = "POLLUTED"
        self.store.path.write_text(json.dumps(data), encoding="utf-8")
        self.assert_rejected(
            replace(self.original, serial_number="POLLUTED"), "serial_number"
        )


class ReservationConflictUiTests(unittest.TestCase):
    setUp = gui_fixtures.BatchOperationTests.setUp
    tearDown = gui_fixtures.BatchOperationTests.tearDown
    wait_until = gui_fixtures.BatchOperationTests.wait_until

    def test_identical_background_poll_keeps_slot_conflict_visible(self):
        devices = [replace(self.devices[0], serial_number="REPLACEMENT"), *self.devices[1:]]
        self.window._show_devices(devices)
        message = self.window._status.text()
        details = self.window._status.toolTip()
        before = self.window._slot_store.path.read_bytes()
        self.window._show_devices(devices, background=True)
        self.assertEqual(self.window._status.text(), message)
        self.assertEqual(self.window._status.toolTip(), details)
        self.assertEqual(self.window._slot_store.path.read_bytes(), before)

    def test_conflicting_container_history_explained_instead_of_empty_picker(self):
        store = self.window._slot_store
        data = json.loads(store.path.read_text(encoding="utf-8"))
        for number, record in data["slots"].items():
            record["identity"]["container_id"] = "OTHER-HISTORICAL-CONTAINER"
            record["last_known_device"]["container_id"] = "OTHER-HISTORICAL-CONTAINER"
            record["preparation_reference"]["container_id"] = f"ORIGINAL-{number}"
        store.path.write_text(json.dumps(data), encoding="utf-8")
        before = store.path.read_bytes()
        self.window._show_devices([replace(d, container_id=f"ORIGINAL-{d.slot}") for d in self.devices])
        self.assertTrue(all(d.slot is None for d in self.window._model.devices()))
        self.window._table.selectRow(0)
        with (
            patch("usb_array_manager.ui.main_window.QInputDialog.getItem", return_value=("Unassigned", False)) as picker,
            patch("usb_array_manager.ui.main_window.QMessageBox.warning") as warning,
            patch.object(store, "assign") as assign,
        ):
            self.window._assign_selected_slot()
        picker.assert_not_called()
        assign.assert_not_called()
        warning.assert_called_once()
        self.assertIn("container_id", warning.call_args.args[2])
        self.assertIn("reserved", warning.call_args.args[2].lower())
        self.assertEqual(store.path.read_bytes(), before)

    def test_all_reserved_for_disconnected_members_explains_unavailable_numbers(self):
        newcomer = replace(
            self.devices[0], slot=None, serial_number="NEW", pnp_device_id="NEW",
            usb_device_id="NEW", container_id="NEW", storage_unique_id="NEW",
            location_paths=("NEW-PORT",),
        )
        self.window._show_devices([newcomer])
        rows = self.window._model.devices()
        self.window._table.selectRow(next(i for i, d in enumerate(rows) if d.slot is None))
        before = self.window._slot_store.path.read_bytes()
        with (
            patch("usb_array_manager.ui.main_window.QInputDialog.getItem", return_value=("Unassigned", False)) as picker,
            patch("usb_array_manager.ui.main_window.QMessageBox.information") as explanation,
        ):
            self.window._assign_selected_slot()
        picker.assert_not_called()
        explanation.assert_called_once()
        self.assertIn("reserved", explanation.call_args.args[2].lower())
        self.assertEqual(self.window._slot_store.path.read_bytes(), before)

    def test_successful_reconciliation_clears_error_and_restores_normal_picker(self):
        self.window._show_devices([replace(self.devices[0], serial_number="REPLACEMENT"), *self.devices[1:]])
        self.window._show_devices(self.devices)
        self.assertEqual(self.window._status.toolTip(), "")
        self.assertEqual(self.window._status.styleSheet(), "")
        self.window._table.selectRow(0)
        with patch("usb_array_manager.ui.main_window.QInputDialog.getItem", return_value=("Slot 1", False)) as picker:
            self.window._assign_selected_slot()
        self.assertIn("Slot 1", picker.call_args.args[3])

    def test_background_scan_failure_does_not_hide_slot_conflict(self):
        devices = [replace(self.devices[0], serial_number="REPLACEMENT"), *self.devices[1:]]
        self.window._show_devices(devices)
        message = self.window._status.text()
        self.window._inventory_scan_failed("provider unavailable", self.window._inventory_epoch, True)
        self.assertEqual(self.window._status.text(), message)
        self.assertIn("serial_number", self.window._status.toolTip())
        self.assertIn("provider unavailable", self.window._status.toolTip())

    def test_inventory_conflict_is_visible_and_saved_reservations_remain_unchanged(
        self,
    ):
        before = self.window._slot_store.path.read_bytes()
        original = self.devices[0]
        conflicting = replace(original, serial_number="REPLACEMENT")
        with patch("subprocess.run") as operations:
            self.window._show_devices([conflicting, *self.devices[1:]])
            operations.assert_not_called()
        self.assertEqual(self.window._slot_store.path.read_bytes(), before)
        self.assertIn("serial_number", self.window._status.toolTip())
        self.assertIn(
            "conflicting strong evidence", self.window._logs_tab.output.toPlainText()
        )
        self.assertTrue(all(d.slot is None for d in self.window._model.devices()))
        self.assertEqual(self.window._benchmark_buttons, [])


if __name__ == "__main__":
    unittest.main()
