import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QInputDialog

from test_host_preparation import member
from test_vhdx_validation_state import successful_validation
from usb_array_manager.models.raid_backend import SUPPORTED
from usb_array_manager.models.storage_device import StorageDevice
from usb_array_manager.models.vhdx_probe import VhdxProbeResult
from usb_array_manager.services.application_logging import start_logging
from usb_array_manager.services.benchmark_store import BenchmarkStore
from usb_array_manager.services.host_preparation import HostPreparationService, PreparationStore
from usb_array_manager.services.raid10_plan_store import Raid10PlanStore
from usb_array_manager.services.slot_store import SlotStore
from usb_array_manager.ui.main_window import MainWindow


class MainWindowSlotTests(unittest.TestCase):
    def test_reserved_host_is_missing_only_after_a_completed_empty_inventory(self):
        self.app = QApplication.instance() or QApplication([])
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        slots = SlotStore(root / "slots.json")
        devices = [member(slot, "NTFS") for slot in range(1, 5)]
        preparation = HostPreparationService(
            slots, PreparationStore(root / "host_preparation.json"),
            detector=lambda: devices, protected=(),
        )
        for device in devices:
            slots.assign(device, device.slot)
            preparation.recheck(device.slot)
        preparation.record_validation(devices, successful_validation())
        self.assertIsNotNone(preparation.store.load()["validation"])
        (root / "production_vhdx.json").write_text("{}", encoding="utf-8")
        session = start_logging(root / "logs", install_hooks=False)
        self.addCleanup(session.close)
        self.enterContext(patch("usb_array_manager.ui.main_window.QTimer.singleShot"))
        for name, store in (
            ("SlotStore", slots),
            ("BenchmarkStore", BenchmarkStore(root / "benchmarks.json")),
            ("Raid10PlanStore", Raid10PlanStore(root / "plan.json")),
        ):
            self.enterContext(patch(f"usb_array_manager.ui.main_window.{name}", return_value=store))

        def missing_events():
            events = map(json.loads, session.events_path.read_text(encoding="utf-8").splitlines())
            return [event for event in events if event["slot"] == 1 and event["result"] == "NO MATCH"]

        window = MainWindow()
        self.addCleanup(window.close)
        window._reconciliation_timer.stop()
        hosts = window._backend_tab.host_preparation
        production = window._backend_tab.production_vhdx
        epoch = window._inventory_epoch
        window._inventory_scan_completed([], epoch - 1, background=True)
        window._inventory_scan_failed("scan unavailable", epoch, background=True)
        self.assertEqual(missing_events(), [])
        self.assertIn("waiting for inventory", hosts.summary.text().lower())
        self.assertIsNone(window._production_service.invalidated_temporary_proof)
        self.assertEqual(production.snapshot["state"], "NEEDS REVIEW")
        self.assertFalse(hosts.prepare_button.isEnabled())
        self.assertFalse(production.create_button.isEnabled())

        window._inventory_scan_completed([], epoch, background=False)
        self.assertTrue(missing_events())
        self.assertNotIn("waiting for inventory", hosts.summary.text().lower())
        self.assertEqual(hosts.table.item(0, 6).text(), "BLOCKED")
        self.assertIsNotNone(window._production_service.invalidated_temporary_proof)
        self.assertFalse(hosts.prepare_button.isEnabled())
        self.assertFalse(production.create_button.isEnabled())

    def test_assign_button_saves_selected_device(self) -> None:
        application = QApplication.instance() or QApplication([])
        device = StorageDevice(
            model="Example USB Disk",
            serial_number="SERIAL",
            capacity_bytes=32 * 1024**3,
            drive_letters=("I:",),
            device_path=r"\\.\PHYSICALDRIVE4",
            pnp_device_id=r"USBSTOR\DISK&VEN_EXAMPLE\DEVICE-1",
            usb_vid="1234",
            usb_pid="ABCD",
            is_connected=True,
            usb_device_id=r"USB\VID_1234&PID_ABCD\DEVICE-1",
            container_id="{CONTAINER-1}",
            location_paths=("PCIROOT(0)#USB(1)",),
        )

        with tempfile.TemporaryDirectory() as directory:
            # Configure stores before construction: the cleanup gate captures
            # its state path then, so later replacement would read user state.
            with (
                patch("usb_array_manager.ui.main_window.QTimer.singleShot"),
                patch("usb_array_manager.ui.main_window.SlotStore", return_value=SlotStore(Path(directory) / "slots.json")),
                patch("usb_array_manager.ui.main_window.BenchmarkStore", return_value=BenchmarkStore(Path(directory) / "benchmark_results.json")),
                patch("usb_array_manager.ui.main_window.Raid10PlanStore", return_value=Raid10PlanStore(Path(directory) / "raid10_plan.json")),
            ):
                window = MainWindow()
            # Keep these metadata-only tests from polling real devices later.
            window._reconciliation_timer.stop()
            window._slot_store = SlotStore(Path(directory) / "slots.json")
            window._benchmark_store = BenchmarkStore(
                Path(directory) / "benchmark_results.json"
            )
            window._benchmark_results = {}
            window._connected_devices = [device]
            window._model.set_devices([device])
            window._table.selectRow(0)
            application.processEvents()

            with patch.object(
                QInputDialog,
                "getItem",
                return_value=("Slot 1", True),
            ):
                window._assign_selected_slot()

            displayed = window._slot_store.reconcile([device])
            self.assertEqual(len(window._benchmark_buttons), 1)
            self.assertTrue(window._benchmark_buttons[0].isEnabled())
            window.close()

        self.assertEqual(displayed[0].slot, 1)
        self.assertTrue(displayed[0].is_connected)

    def test_tabbed_workspace_shares_planner_and_failure_state(self) -> None:
        application = QApplication.instance() or QApplication([])
        devices = [
            StorageDevice(
                model=f"USB Drive {slot}",
                serial_number=f"SERIAL-{slot}",
                capacity_bytes=32 * 1024**3,
                drive_letters=(f"{chr(71 + slot)}:",),
                device_path=rf"\\.\PHYSICALDRIVE{slot}",
                pnp_device_id=f"USBSTOR\\DEVICE-{slot}",
                usb_vid="1234",
                usb_pid="5678",
                is_connected=True,
                health_status="Healthy",
            )
            for slot in range(1, 5)
        ]

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch("usb_array_manager.ui.main_window.QTimer.singleShot"),
                patch("usb_array_manager.ui.main_window.SlotStore", return_value=SlotStore(Path(directory) / "slots.json")),
                patch("usb_array_manager.ui.main_window.BenchmarkStore", return_value=BenchmarkStore(Path(directory) / "benchmark_results.json")),
                patch("usb_array_manager.ui.main_window.Raid10PlanStore", return_value=Raid10PlanStore(Path(directory) / "raid10_plan.json")),
            ):
                window = MainWindow()
            window._reconciliation_timer.stop()
            window._slot_store = SlotStore(Path(directory) / "slots.json")
            window._benchmark_store = BenchmarkStore(
                Path(directory) / "benchmark_results.json"
            )
            window._raid10_plan_store = Raid10PlanStore(
                Path(directory) / "raid10_plan.json"
            )
            window._saved_raid10_plan = None
            window._benchmark_results = {}
            for slot, item in enumerate(devices, start=1):
                window._slot_store.assign(item, slot)

            window._show_devices(devices)
            application.processEvents()

            self.assertEqual(
                [window._tabs.tabText(index) for index in range(window._tabs.count())],
                [
                    "Overview",
                    "Benchmarks",
                    "RAID10 Planner",
                    "Failure Simulator",
                    "Backend / Deployment",
                    "Logs / Details",
                ],
            )
            workspace = window._raid10_workspace
            self.assertIsNotNone(workspace)
            self.assertIs(window._tabs.widget(2), workspace.planner_page)
            self.assertIs(window._tabs.widget(3), workspace.failure_page)
            workspace._failure_checkboxes[1].setChecked(True)
            application.processEvents()
            self.assertIn("DEGRADED", workspace._array_health.text())

            window._rebuild_raid_workspace()
            application.processEvents()
            self.assertIn("DEGRADED", window._raid10_workspace._array_health.text())
            self.assertIn("Inventory:", window._logs_tab.output.toPlainText())
            self.assertEqual(
                window._backend_tab.backend_name.text(),
                "Backend: Windows Storage Spaces",
            )
            self.assertEqual(window._backend_tab.backend_selector.count(), 2)
            window._backend_tab.backend_selector.setCurrentText(
                "VHDX-backed Storage Spaces"
            )
            application.processEvents()
            self.assertFalse(window._backend_tab.vhdx_panel.isHidden())
            self.assertIn("8 GiB", window._backend_tab.probe_button.text())
            self.assertEqual(window._backend_tab.vhdx_slot.count(), 4)
            self.assertFalse(window._backend_tab.performance_button.isEnabled())
            selected_slot = window._backend_tab.vhdx_slot.currentData()
            selected_device = next(item for item in window._model.devices() if item.slot == selected_slot)
            window._backend_tab.set_probe_result(
                VhdxProbeResult(
                    slot=selected_slot,
                    status=SUPPORTED,
                    vhdx_path="temporary.vhdx",
                    attach_status="Attached and detached",
                    virtual_disk=None,
                    cleanup_status="Detached and temporary file deleted",
                    filesystem="exFAT",
                    explanation="Capability probe succeeded.",
                    source_identity=(
                        selected_device.storage_unique_id
                        or selected_device.container_id
                        or selected_device.pnp_device_id
                        or selected_device.device_path
                    ),
                )
            )
            self.assertTrue(window._backend_tab.performance_button.isEnabled())
            window._backend_tab.vhdx_slot.setCurrentIndex(1)
            self.assertFalse(window._backend_tab.performance_button.isEnabled())
            window._backend_tab.backend_selector.setCurrentText(
                "Windows Storage Spaces"
            )
            self.assertIn(
                "PREVIEW ONLY — NOT EXECUTED",
                window._backend_tab.preview.toPlainText(),
            )
            saved_plan = window._raid10_plan_store.save(
                ((1, 2), (3, 4)),
                saved_at="2026-10-10T10:00:00+00:00",
            )
            window._raid_plan_saved(saved_plan)
            self.assertIn(
                "Pair A, Slot 1 ->",
                window._backend_tab.preview.toPlainText(),
            )
            self.assertIn(
                "Backend capability:",
                window._logs_tab.output.toPlainText(),
            )
            window.close()


if __name__ == "__main__":
    unittest.main()
