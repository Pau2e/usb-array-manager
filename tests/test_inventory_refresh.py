import copy
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QPushButton
from usb_array_manager.ui.main_window import MainWindow, DeviceScanThread
from usb_array_manager.ui.inventory_refresh import (
    InventorySnapshot,
    observe_production_files,
)


class QuietInventoryTests(unittest.TestCase):
    def setUp(self):
        from test_production_ui import ProductionWindowTests

        self.fixture = ProductionWindowTests(
            "test_review_cancel_does_not_create_files_or_manifest"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.window = self.fixture.window
        self.domain = self.fixture.domain
        self.window._production_scan_pending = False
        self.domain.create()
        self.stamps = {path: (1024, 1) for path in self.domain.runner.files}
        self.stat_patch = patch(
            "usb_array_manager.ui.inventory_refresh.file_stamp",
            side_effect=lambda path: self.stamps[path],
        )
        self.stat_patch.start()
        self.addCleanup(self.stat_patch.stop)
        self.page = self.fixture.page
        self.page.set_snapshot(self.domain.service.inspect())
        self.domain.runner.calls.clear()

    def result(self, devices=None):
        return InventorySnapshot(
            tuple(self.domain.devices if devices is None else devices),
            observe_production_files(self.domain.manifest, lambda: self.domain.runner),
        )

    def poll(self, devices=None):
        self.window._inventory_scan_completed(
            self.result(devices), self.window._inventory_epoch, True
        )

    def buttons(self):
        return [
            (id(b), b.isEnabled(), b.text())
            for b in self.window.findChildren(QPushButton)
        ]

    def test_identical_and_reordered_poll_preserve_every_proof_and_button(self):
        generation = self.domain.service.verified_generation
        snapshot = copy.deepcopy(self.page.snapshot)
        state = self.domain.preparation.store.path.read_bytes()
        manifest = self.domain.manifest.path.read_bytes()
        controls = self.buttons()
        with (
            patch.object(
                self.domain.backend,
                "record_together",
                wraps=self.domain.backend.record_together,
            ) as clear,
            patch.object(self.window, "_rebuild_raid_workspace") as rebuild,
            patch.object(self.window._model, "set_devices") as reset,
        ):
            for devices in (
                self.domain.devices,
                list(reversed(self.domain.devices)),
                self.domain.devices,
            ):
                self.poll(devices)
            clear.assert_not_called()
            rebuild.assert_not_called()
            reset.assert_not_called()
        self.assertEqual(self.domain.service.verified_generation, generation)
        self.assertEqual(self.page.snapshot, snapshot)
        self.assertEqual(self.buttons(), controls)
        self.assertEqual(state, self.domain.preparation.store.path.read_bytes())
        self.assertEqual(manifest, self.domain.manifest.path.read_bytes())
        self.assertFalse(self.window._production_scan_pending)
        self.assertIn("Last inventory check:", self.window._status.text())

    def test_background_scan_start_does_not_disable_actions_or_show_refreshing(self):
        controls = self.buttons()
        status = self.window._backend_tab.host_preparation.availability.text()
        with patch("usb_array_manager.ui.main_window.DeviceScanThread") as scan:
            MainWindow.refresh_devices(self.window, background=True)
            self.assertFalse(self.window._backend_tab.host_preparation._scanning)
            self.assertFalse(self.page._scanning)
            self.assertEqual(self.buttons(), controls)
            self.assertEqual(
                self.window._backend_tab.host_preparation.availability.text(), status
            )
            self.assertFalse(self.window._inventory_blocks_actions())
            self.window._scan_finished()
            scan.return_value.start.assert_called_once()

    def test_tabs_slot_selection_scroll_and_widgets_survive_free_space_update(self):
        window = self.window
        window._tabs.setCurrentWidget(window._backend_tab)
        window._backend_tab.workflow_tabs.setCurrentIndex(2)
        window._backend_tab.production_vhdx.detail_tabs.setCurrentIndex(1)
        window.show()
        self.fixture.app.processEvents()
        scrollbar = self.page.raw_manifest.verticalScrollBar()
        scrollbar.setValue(min(50, scrollbar.maximum()))
        scroll = scrollbar.value()
        window._table.selectRow(2)
        window._backend_tab.host_preparation.table.selectRow(2)
        window._backend_tab.vhdx_slot.setCurrentIndex(2)
        tab = window._tabs.currentWidget()
        page = window._backend_tab.host_preparation
        widgets = list(window._benchmark_buttons)
        reset = []
        window._model.modelReset.connect(lambda: reset.append(True))
        member = self.domain.devices[0]
        changed = [
            replace(
                member,
                host_volumes=(
                    replace(
                        member.host_volumes[0],
                        free_bytes=member.host_volumes[0].free_bytes - 1024,
                    ),
                ),
            ),
            *self.domain.devices[1:],
        ]
        generation = self.domain.service.verified_generation
        with patch.object(window, "_rebuild_raid_workspace") as rebuild:
            self.poll(changed)
            rebuild.assert_not_called()
        self.assertEqual(window._tabs.currentWidget(), tab)
        self.assertEqual(window._backend_tab.workflow_tabs.currentIndex(), 2)
        self.assertEqual(
            window._backend_tab.production_vhdx.detail_tabs.currentIndex(), 1
        )
        self.assertEqual(scrollbar.value(), scroll)
        self.assertEqual(
            window._model.device_at(
                window._table.selectionModel().selectedRows()[0].row()
            ).slot,
            3,
        )
        self.assertEqual(page.selected_slot(), 3)
        self.assertEqual(window._backend_tab.vhdx_slot.currentData(), 3)
        self.assertEqual(widgets, window._benchmark_buttons)
        self.assertEqual(reset, [])
        self.assertEqual(generation, self.domain.service.verified_generation)

    def test_usb_removal_invalidates_dependent_proof_once(self):
        with patch.object(
            self.domain.backend,
            "record_together",
            wraps=self.domain.backend.record_together,
        ) as clear:
            self.poll(self.domain.devices[:3])
            self.assertIsNone(self.domain.service.verified_generation)
            self.assertEqual(self.page.snapshot["verified"], 0)
            self.assertEqual(clear.call_count, 1)
            self.poll(self.domain.devices[:3])
            self.assertEqual(clear.call_count, 1)
            self.assertIsNone(
                self.window._benchmark_table.indexWidget(
                    self.window._benchmark_model.index(
                        3, self.window._benchmark_model.benchmark_action_column()
                    )
                )
            )

    def test_volume_guid_and_physical_identity_changes_invalidate_proof(self):
        member = self.domain.devices[0]
        changed = replace(
            member,
            host_volumes=(
                replace(
                    member.host_volumes[0],
                    identity="\\\\?\\Volume{ffffffff-0000-1111-2222-333333333333}\\",
                ),
            ),
        )
        self.poll([changed, *self.domain.devices[1:]])
        self.assertIsNone(self.domain.service.verified_generation)
        self.assertEqual(self.page.snapshot["verified"], 0)
        self.assertFalse(self.page.verify_button.isEnabled())

    def test_foreign_serial_is_not_accepted_from_cached_inventory(self):
        member = self.domain.devices[0]
        self.poll(
            [
                replace(member, serial_number="OTHER", pnp_device_id="OTHER"),
                *self.domain.devices[1:],
            ]
        )
        self.assertIsNone(self.domain.service.verified_generation)
        self.assertEqual(
            self.window._preparation_service.status(1, self.window._connected_devices)[
                0
            ],
            "BLOCKED",
        )

    def test_file_removed_invalidates_only_production_proof_without_any_mutation(self):
        with patch.object(self.domain.backend, "record_together") as clear:
            del self.domain.runner.files[
                self.domain.manifest.load()["members"]["3"]["path"]
            ]
            self.poll()
            self.assertIsNone(self.domain.service.verified_generation)
            self.assertEqual(self.page.snapshot["state"], "NEEDS REVIEW")
            self.assertEqual(self.page.snapshot["created"], 3)
            clear.assert_not_called()
        self.assertFalse(
            any(
                c[0] in {"create", "attach", "detach"} for c in self.domain.runner.calls
            )
        )

    def test_poll_result_during_operation_is_deferred_without_mutating_working_state(
        self,
    ):
        snapshot = copy.deepcopy(self.page.snapshot)
        current = self.window._connected_devices
        self.window._host_review_active = True
        try:
            self.window._inventory_scan_completed(
                self.result([]), self.window._inventory_epoch, True
            )
            self.assertEqual(self.page.snapshot, snapshot)
            self.assertIs(self.window._connected_devices, current)
            self.assertTrue(self.window._rescan_requested)
            with patch("usb_array_manager.ui.main_window.DeviceScanThread") as scan:
                MainWindow.refresh_devices(self.window, background=True)
                scan.assert_not_called()
        finally:
            self.window._host_review_active = False

    def test_scan_straddling_completed_operation_is_discarded_by_epoch(self):
        old = self.window._inventory_epoch
        current = self.window._connected_devices
        self.window._set_storage_controls_busy(True)
        self.window._set_storage_controls_busy(False)
        with patch.object(QTimer, "singleShot"):
            self.window._inventory_scan_completed(self.result([]), old, True)
        self.assertIs(self.window._connected_devices, current)

    def test_recheck_starts_with_one_click_during_poll_and_collects_own_fresh_devices(
        self,
    ):
        self.window._scan_thread = Mock()
        self.window._scan_background = True
        try:
            with patch.object(
                self.domain.preparation, "detector", return_value=self.domain.devices
            ) as detector:
                self.window._recheck_host(1)
                self.fixture.finish()
                self.assertGreater(detector.call_count, 0)
        finally:
            self.window._scan_thread = None
            self.window._scan_background = False

    def test_worker_emits_only_complete_inventory_and_file_observation(self):
        worker = DeviceScanThread()
        worker.production_observer = Mock(
            return_value={"manifest": None, "observations": {}}
        )
        received = []
        worker.scan_succeeded.connect(received.append)
        with patch(
            "usb_array_manager.ui.main_window.detect_usb_storage_devices",
            return_value=self.domain.devices,
        ):
            worker.run()
        self.assertEqual(len(received), 1)
        self.assertIsInstance(received[0], InventorySnapshot)
        self.assertEqual(received[0].devices, tuple(self.domain.devices))
        worker.production_observer.assert_called_once()

    def test_external_attachment_invalidates_production_but_not_temporary_proof(self):
        path = self.domain.manifest.load()["members"]["1"]["path"]
        self.domain.runner.attached.add(path)
        with patch.object(self.domain.backend, "record_together") as clear:
            self.poll()
            clear.assert_not_called()
        self.assertIsNone(self.domain.service.verified_generation)
        self.assertIn("attachment", self.page.progress.text())
        self.assertFalse(any(c[0] == "detach" for c in self.domain.runner.calls))

    def test_destructive_execution_does_own_final_recheck_despite_cached_poll(self):
        from test_host_preparation import HostPreparationTests
        from usb_array_manager.services.host_preparation import PreparationError

        fixture = HostPreparationTests(
            "test_changed_mapping_after_confirmation_never_dispatches"
        )
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        changed = replace(fixture.before, storage_unique_id="REPLACEMENT")
        with patch.object(fixture.service, "detector", return_value=[changed]) as fresh:
            with self.assertRaises(PreparationError):
                fixture.service.prepare(fixture.confirmation)
        fresh.assert_called()
        fixture.formatter.format.assert_not_called()

    def test_real_background_worker_reconciles_on_gui_thread(self):
        import time
        from PySide6.QtCore import QThread

        threads = []
        original = self.window._inventory_scan_completed

        def completed(*args):
            threads.append(QThread.currentThread())
            original(*args)

        with (
            patch.object(
                self.window, "_inventory_scan_completed", side_effect=completed
            ),
            patch(
                "usb_array_manager.ui.main_window.detect_usb_storage_devices",
                return_value=self.domain.devices,
            ),
        ):
            MainWindow.refresh_devices(self.window, background=True)
            deadline = time.monotonic() + 5
            while self.window._scan_thread is not None and time.monotonic() < deadline:
                self.fixture.app.processEvents()
                time.sleep(0.001)
            self.assertIsNone(self.window._scan_thread)
        self.assertEqual(threads, [self.fixture.app.thread()])

    def test_file_write_invalidates_only_production_even_when_native_identity_still_matches(
        self,
    ):
        self.poll()
        path = self.domain.manifest.load()["members"]["2"]["path"]
        self.stamps[path] = (1024, 2)
        with patch.object(self.domain.backend, "record_together") as clear:
            self.poll()
            clear.assert_not_called()
        self.assertIsNone(self.domain.service.verified_generation)
        self.assertEqual(self.page.snapshot["state"], "NEEDS REVIEW")
        self.assertIn("timestamp changed", self.page.progress.text())


if __name__ == "__main__":
    unittest.main()
