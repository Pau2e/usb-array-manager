import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from test_host_preparation import member
from test_host_health_diagnostics import packet
from test_vhdx_validation_state import successful_validation
from usb_array_manager.models.saved_raid10_plan import SavedRaid10Plan
from usb_array_manager.services.host_capacity import capacity_problem
from usb_array_manager.services.host_preparation import (
    HostPreparationService,
    PreparationConfirmation,
    PreparationError,
    PreparationStore,
    check_target,
    host_key,
)
from usb_array_manager.services.production_planning import (
    GIB,
    plan_production,
    with_preparation_readiness,
)
from usb_array_manager.services.slot_store import SlotStore


def current_host(slot=1):
    win32, storage, capacity, free = (
        30762547200,
        30765219840,
        30765199360,
        30695075840,
    )
    if slot == 3:
        win32, storage, capacity, free = (
            30778997760,
            30784094208,
            30784073728,
            30713933824,
        )
    target = member(slot, "NTFS", capacity=win32)
    raw = {
        "get_disk_size": storage,
        "get_disk_number": target.disk_number,
        "get_disk_match_count": 1,
        "get_disk_error": None,
        "get_disk": {
            "health_value": "Healthy",
            "health_cim_raw": 0,
            "operational_value": ["Online"],
            "operational_cim_raw": [53264],
        },
    }
    health = packet("Healthy", 0, False, "OK", 2)
    health["file_system"] = "NTFS"
    return replace(
        target,
        health_details_json=json.dumps(raw),
        host_volumes=(
            replace(
                target.host_volumes[0],
                capacity_bytes=capacity,
                free_bytes=free,
                health_details_json=json.dumps(health),
            ),
        ),
    )


class PostformatReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.slots = SlotStore(root / "slots.json")
        self.store = PreparationStore(root / "preparation.json")
        self.devices = [current_host(slot) for slot in range(1, 5)]
        for target in self.devices:
            self.slots.assign(
                member(target.slot, capacity=target.capacity_bytes), target.slot
            )
        self.formatter = Mock()
        self.service = HostPreparationService(
            self.slots,
            self.store,
            detector=lambda: self.devices,
            formatter=self.formatter,
            elevated=lambda: True,
            protected=(),
            sleep=lambda _: None,
        )
        self.plan = SavedRaid10Plan(((1, 2), (3, 4)), "2026-10-16")

    def planning(self, devices=None):
        selected = [(d.slot, "", d) for d in (devices or self.devices)]
        return plan_production(self.plan, selected, [], True)

    def test_observed_provider_mismatch_fits_storage_disk_not_win32(self):
        for target in self.devices:
            with self.subTest(slot=target.slot):
                self.assertGreater(
                    target.host_volumes[0].capacity_bytes, target.capacity_bytes
                )
                self.assertIsNone(capacity_problem(target))
                self.assertEqual(
                    self.service.inspect(target.slot, self.devices, ntfs=True), target
                )
        plan = self.planning()
        self.assertEqual(plan.smallest_bytes, 30765199360)
        for name in (
            "Host filesystem",
            "Host capacity / free-space evidence",
            "Free-space requirement",
            "Persistent volume identity",
        ):
            self.assertEqual(
                next(c.status for c in plan.checks if c.name == name), "READY"
            )

    def test_failed_postformat_records_recover_all_four_by_readonly_recheck(self):
        saved = self.slots.path.read_bytes()
        for slot in range(1, 5):
            self.service._record(
                slot,
                "NEEDS REVIEW",
                "Old post-format capacity bound rejected geometry-rounded Win32 size.",
            )
        with patch("subprocess.run") as commands:
            for slot in range(1, 5):
                self.assertEqual(
                    self.service.status(slot, self.devices)[0], "NEEDS REVIEW"
                )
                self.service.recheck(slot)
            commands.assert_not_called()
        self.assertTrue(
            all(
                self.service.status(slot, self.devices)[0] == "PREPARED"
                for slot in range(1, 5)
            )
        )
        self.assertEqual(self.slots.path.read_bytes(), saved)
        for target in self.devices:
            record = self.store.load()["members"][str(target.slot)]
            self.assertEqual(record["key"], host_key(target))
            self.assertEqual(
                record["observation"]["host_volumes"][0]["filesystem"], "NTFS"
            )
            self.assertEqual(len(record["events"]), 2)
        self.formatter.format.assert_not_called()
        self.service.record_validation(self.devices, successful_validation())
        self.assertIsNotNone(self.store.load()["validation"])

    def test_unknown_or_wrong_capacity_source_never_uses_an_arbitrary_tolerance(self):
        original = self.devices[0]
        for field, value in (
            ("get_disk_size", None),
            ("get_disk_size", "30765219840"),
            ("get_disk_number", 99),
            ("get_disk_match_count", 2),
            ("get_disk_match_count", 0),
            ("get_disk_error", "query failed"),
        ):
            raw = json.loads(original.health_details_json)
            raw[field] = value
            target = replace(original, health_details_json=json.dumps(raw))
            with self.subTest(field=field), self.assertRaises(PreparationError):
                check_target(
                    1,
                    self.slots.preparation_reference(1),
                    [target],
                    filesystems=("NTFS",),
                )
            self.assertIsNotNone(capacity_problem(target))
        self.assertIsNotNone(
            capacity_problem(replace(original, health_details_json=None))
        )

    def test_excessive_unknown_or_invalid_volume_and_free_values_block_both_views(self):
        original = self.devices[0]
        for field, value in (
            ("capacity_bytes", None),
            ("capacity_bytes", 0),
            ("capacity_bytes", 128 * GIB),
            ("free_bytes", None),
            ("free_bytes", -1),
            ("free_bytes", original.host_volumes[0].capacity_bytes + 1),
        ):
            target = replace(
                original,
                host_volumes=(replace(original.host_volumes[0], **{field: value}),),
            )
            with (
                self.subTest(field=field, value=value),
                self.assertRaises(PreparationError),
            ):
                check_target(
                    1,
                    self.slots.preparation_reference(1),
                    [target],
                    filesystems=("NTFS",),
                )
            plan = self.planning([target, *self.devices[1:]])
            self.assertEqual(
                next(
                    c.status
                    for c in plan.checks
                    if c.name == "Host capacity / free-space evidence"
                ),
                "BLOCKED",
            )

    def test_real_ntfs_metadata_and_existing_files_do_not_have_to_equal_disk_free(self):
        target = self.devices[0]
        self.assertLess(
            target.host_volumes[0].free_bytes, target.host_volumes[0].capacity_bytes
        )
        self.assertNotEqual(target.host_volumes[0].free_bytes, target.capacity_bytes)
        self.service.recheck(1)
        self.assertEqual(self.service.status(1, self.devices)[0], "PREPARED")
        low = replace(
            target, host_volumes=(replace(target.host_volumes[0], free_bytes=GIB),)
        )
        self.assertIsNone(capacity_problem(low))
        self.assertEqual(
            self.service.status(1, [low, *self.devices[1:]])[0], "PREPARED"
        )
        plan = self.planning([low, *self.devices[1:]])
        self.assertEqual(
            next(c.status for c in plan.checks if c.name == "Free-space requirement"),
            "BLOCKED",
        )
        self.assertEqual(plan.logical_bytes, self.planning().logical_bytes)

    def test_postformat_completion_checks_current_volume_not_old_filesystem_size(self):
        before = member(1, capacity=self.devices[0].capacity_bytes)
        after = self.devices[0]
        after = replace(
            after,
            host_volumes=(
                replace(
                    after.host_volumes[0],
                    capacity_bytes=after.capacity_bytes - GIB,
                    free_bytes=after.capacity_bytes - GIB - 70 * 1024**2,
                ),
            ),
        )
        self.service.detector = Mock(side_effect=[[before], [before], [after]])
        result = self.service.prepare(
            PreparationConfirmation(before, True, "FORMAT SLOT 1")
        )
        self.assertEqual(result, after)
        self.formatter.format.assert_called_once()  # A mock; no Windows command can run.
        self.assertEqual(self.store.load()["members"]["1"]["status"], "PREPARED")

    def test_physical_identity_health_and_exclusion_protection_still_block_recovery(
        self,
    ):
        original = self.devices[0]
        for change in (
            {"serial_number": "SWAPPED"},
            {"capacity_bytes": original.capacity_bytes + 4096},
            {"health_status": "Warning"},
            {"is_system_disk": True},
            {"is_boot_disk": None},
            {"is_read_only": True},
        ):
            target = replace(original, **change)
            self.service.detector = lambda: [target]
            with self.subTest(change=change), self.assertRaises(PreparationError):
                self.service.recheck(1)
        self.service.detector = lambda: self.devices
        self.service.protected = (original.drive_letters[0] + "\\app\\state.json",)
        with self.assertRaises(PreparationError):
            self.service.recheck(1)
        self.formatter.format.assert_not_called()

    def test_current_guid_must_be_valid_unique_and_recorded_anew(self):
        original = self.devices[0]
        for identity in ("", self.devices[1].host_volumes[0].identity):
            target = replace(
                original,
                host_volumes=(replace(original.host_volumes[0], identity=identity),),
            )
            with self.subTest(identity=identity), self.assertRaises(PreparationError):
                self.service.inspect(1, [target, *self.devices[1:]], ntfs=True)
        changed = replace(
            original,
            host_volumes=(
                replace(
                    original.host_volumes[0],
                    identity="\\\\?\\Volume{12345678-1234-1234-1234-123456789012}\\",
                ),
            ),
        )
        self.service.detector = lambda: [changed, *self.devices[1:]]
        self.service.recheck(1)
        self.assertEqual(
            self.store.load()["members"]["1"]["observation"]["host_volumes"][0][
                "identity"
            ],
            changed.host_volumes[0].identity,
        )

    def test_readiness_uses_exact_preparation_decisions_until_recheck_succeeds(self):
        statuses = {
            slot: self.service.status(slot, self.devices) for slot in range(1, 5)
        }
        unresolved = with_preparation_readiness(self.planning(), statuses)
        self.assertEqual(unresolved.status, "BLOCKED")
        self.assertIn("REVALIDATION REQUIRED", unresolved.preview)
        for slot in range(1, 5):
            self.service.recheck(slot)
        statuses = {
            slot: self.service.status(slot, self.devices) for slot in range(1, 5)
        }
        result = with_preparation_readiness(self.planning(), statuses)
        self.assertEqual(result.checks[-1].status, "READY")
        self.assertEqual(
            result.status, "WARNING"
        )  # Final mount point remains unconfigured.

    def test_ui_both_readiness_views_reconcile_to_four_prepared_without_format(self):
        from test_host_preparation import PreparationWindowTests

        fixture = PreparationWindowTests(
            "test_cancel_confirmation_leaves_member_and_evidence_untouched"
        )
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        window = fixture.window
        window._slot_store = self.slots
        window._preparation_service = self.service
        window._saved_raid10_plan = self.plan
        for slot in range(1, 5):
            self.service._record(
                slot, "NEEDS REVIEW", "Historical rediscovery capacity failure"
            )
        window._show_devices(self.devices)
        window._vhdx_backend.record_together(
            successful_validation(), self.devices, self.plan
        )
        window._refresh_backend_assessments(set())
        page = window._backend_tab.host_preparation
        details = window._backend_tab.production_readiness.details.toPlainText()
        self.assertIn("0/4 PREPARED", page.summary.text())
        self.assertIn("Host Preparation reconciliation", details)
        self.assertIn("NEEDS REVIEW", details)
        self.assertFalse(page.validate_button.isEnabled())
        for slot in range(1, 5):
            self.service.recheck(slot)
        window._show_devices(self.devices)
        window._refresh_backend_assessments(set())
        details = window._backend_tab.production_readiness.details.toPlainText()
        self.assertIn("4/4 PREPARED", page.summary.text())
        self.assertTrue(
            all(
                page.table.item(slot - 1, 6).text() == "PREPARED"
                for slot in range(1, 5)
            )
        )
        self.assertIn("4/4 PREPARED", details)
        self.assertNotIn("NEEDS REVIEW", details)
        self.assertTrue(page.validate_button.isEnabled())
        self.assertFalse(page.prepare_button.isEnabled())
        self.formatter.format.assert_not_called()
