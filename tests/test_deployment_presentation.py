"""Recorded deployment presentation, using disposable state and fake storage."""

import json
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QPushButton

import test_storage_deployment_ui as deployment_ui
from test_deployment_continuation import stop_after_verified_pool
from usb_array_manager.ui.main_window import MainWindow


class DeploymentPresentationTests(unittest.TestCase):
    def setUp(self):
        # Keep imported TestCases behind a module alias so discovery runs each
        # original suite only once.
        self.fixture = deployment_ui.DeploymentUiTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.domain = self.fixture.domain
        self.window = self.fixture.window
        self.service = self.fixture.service
        self.runner = self.fixture.runner
        stop_after_verified_pool(self.service)
        self.window._backend_tab.backend_selector.setCurrentText(self.window._vhdx_backend.name)

    def render(self):
        self.window._show_devices(self.domain.devices)
        return self.window._backend_tab

    def assert_legacy_writes_locked(self, tab):
        for button in (
            tab.probe_button, tab.probe_all_button, tab.together_button,
            tab.performance_button, tab.performance_all_button,
            tab.host_preparation.prepare_button,
            tab.host_preparation.validate_button,
            tab.host_preparation.identity_button,
            tab.host_preparation.connection_button,
            tab.production_vhdx.create_button,
            tab.production_vhdx.resume_button,
            tab.production_vhdx.verify_button,
            tab.production_vhdx.new_set_button,
        ):
            self.assertFalse(button.isEnabled(), button.text())

    def assert_recorded_members(self, tab):
        production = tab.production_vhdx
        self.assertEqual(production.snapshot["state"], "DEPLOYMENT RECOVERY REQUIRED")
        self.assertEqual(production.snapshot["created"], 4)
        self.assertEqual(production.snapshot["verified"], 0)
        self.assertFalse(production.snapshot.get("inspection_complete", False))
        self.assertEqual(json.loads(production.raw_manifest.toPlainText()), self.domain.manifest.load())
        self.assertNotIn("NOT CREATED", production.summary.text())
        self.assertNotEqual(production.details.toPlainText().strip(), "")
        for slot in range(1, 5):
            self.assertIn(f"Slot {slot}", production.details.toPlainText())

    def test_idle_inventory_renders_recorded_members_without_new_storage_or_state_writes(self):
        # Inventory acceptance has its own existing slot metadata reconciliation.
        # The subsequent presentation pass must be read-only.
        tab = self.render()
        before = {path: path.read_bytes() for path in self.domain.root.glob("*.json")}
        storage_calls = list(self.domain.runner.calls)
        mutations = list(self.runner.mutations)
        with patch.object(self.domain.service, "runner_factory", side_effect=AssertionError("No legacy storage inspection during rendering")):
            self.window._refresh_host_preparation()
        self.assert_recorded_members(tab)
        hosts = tab.host_preparation
        self.assertFalse(hosts._busy)
        self.assertTrue(hosts._deployment_lock)
        self.assertNotIn("waiting for inventory", hosts.summary.text().lower())
        self.assertNotIn("Working", hosts.availability.text())
        for row in range(4):
            self.assertEqual(hosts.table.item(row, 6).text(), "DEPLOYMENT LOCKED")
            self.assertIn(self.domain.devices[row].serial_number, hosts.table.item(row, 1).text())
        self.assertIn("RECOVERY REQUIRED", tab.explanation.text())
        self.assertIn("POOL_CREATED", tab.explanation.text())
        self.assertNotIn("current readiness checks pending", tab.explanation.text())
        self.assert_legacy_writes_locked(tab)
        self.assertEqual({path: path.read_bytes() for path in self.domain.root.glob("*.json")}, before)
        self.assertEqual(self.domain.runner.calls, storage_calls)
        self.assertEqual(self.runner.mutations, mutations)

    def test_restart_shows_manifest_and_populates_host_observations_after_inventory(self):
        mutations = list(self.runner.mutations)
        with (
            patch("usb_array_manager.ui.main_window.SlotStore", return_value=self.domain.slots),
            patch("usb_array_manager.ui.main_window.HostPreparationService", return_value=self.domain.preparation),
            patch("usb_array_manager.ui.main_window.ProductionVhdxService", return_value=self.domain.service),
            patch("usb_array_manager.ui.main_window.QTimer.singleShot"),
        ):
            restarted = MainWindow()
        self.addCleanup(restarted.close)
        restarted._reconciliation_timer.stop()
        restarted.refresh_devices = Mock()
        restarted._show_devices(self.domain.devices)
        tab = restarted._backend_tab
        self.assertEqual(tab.backend_selector.currentText(), restarted._vhdx_backend.name)
        self.assert_recorded_members(tab)
        self.assertIn("RECOVERY REQUIRED", tab.explanation.text())
        self.assertFalse(tab.host_preparation._busy)
        self.assertNotIn("waiting for inventory", tab.host_preparation.summary.text().lower())
        self.assert_legacy_writes_locked(tab)
        self.assertEqual(self.runner.mutations, mutations)

    def test_busy_and_foreground_scan_completion_preserve_deployment_lock(self):
        tab = self.render()
        for busy in (True, False):
            self.window._set_storage_controls_busy(busy)
            self.assertEqual(tab.host_preparation._busy, busy)
            self.assertEqual(tab.production_vhdx._busy, busy)
            self.assertTrue(tab.host_preparation._deployment_lock)
            self.assertTrue(tab.production_vhdx._deployment_lock)
            self.assert_legacy_writes_locked(tab)
        self.window._scan_background = False
        self.window._scan_finished()
        self.assertFalse(tab.host_preparation._busy)
        self.assertFalse(tab.production_vhdx._busy)
        self.assertNotIn("Working", tab.host_preparation.availability.text())
        self.assert_legacy_writes_locked(tab)
        self.assertTrue(tab.backend_selector.isEnabled())

    def test_invalid_deployment_source_revokes_continuation_and_keeps_legacy_lock(self):
        tab = self.render()
        self.assertTrue(tab.storage_deployment.continue_button.isEnabled())
        self.service.store.path.write_text("{invalid deployment evidence", encoding="utf-8")
        mutations = list(self.runner.mutations)
        self.window._refresh_host_preparation()
        self.assertFalse(tab.storage_deployment.continue_button.isEnabled())
        self.assertIn("RECOVERY REQUIRED", tab.storage_deployment.summary.text())
        self.assertIn("RECOVERY REQUIRED", tab.explanation.text())
        self.assertNotIn("NOT CREATED", tab.production_vhdx.summary.text())
        self.assert_legacy_writes_locked(tab)
        self.assertEqual(self.runner.mutations, mutations)

    def test_invalid_manifest_reports_unavailable_evidence_without_claiming_absence(self):
        tab = self.render()
        self.domain.manifest.path.write_text("{invalid manifest evidence", encoding="utf-8")
        mutations = list(self.runner.mutations)
        self.window._refresh_host_preparation()
        self.assertNotIn("NOT CREATED", tab.production_vhdx.summary.text())
        self.assertIn("REVIEW", tab.production_vhdx.snapshot["state"])
        self.assertFalse(tab.production_vhdx.snapshot.get("inspection_complete", False))
        self.assertEqual(tab.production_vhdx.snapshot.get("verified", 0), 0)
        self.assertTrue(tab.production_vhdx._deployment_lock)
        self.assertFalse(tab.storage_deployment.continue_button.isEnabled())
        self.assert_legacy_writes_locked(tab)
        self.assertEqual(self.runner.mutations, mutations)

    def test_readonly_inspect_and_navigation_open_deployment_workflow(self):
        tab = self.render()
        navigation = [button for button in tab.findChildren(QPushButton)
                      if button.text() == "Open Storage Spaces deployment"]
        self.assertTrue(navigation)
        navigation[0].click()
        self.assertIs(tab.workflow_tabs.currentWidget(), tab.storage_deployment)
        tab.workflow_tabs.setCurrentWidget(tab.production_vhdx)
        with (
            patch.object(self.window, "_start_deployment_worker") as start,
            patch.object(self.domain.service, "inspect") as legacy_inspect,
        ):
            self.assertTrue(tab.production_vhdx.inspect_button.isEnabled())
            tab.production_vhdx.inspect_button.click()
            start.assert_called_once_with("inspect", self.service.inspect)
            legacy_inspect.assert_not_called()
        self.assertIs(tab.workflow_tabs.currentWidget(), tab.storage_deployment)
        self.assert_legacy_writes_locked(tab)

    def test_failed_operation_refreshes_persisted_stage_across_panels(self):
        tab = self.render()
        data = self.service.store.load()
        data["deployment"].update(stage="MIRROR_CREATED", pending_stage="DISK_INITIALIZED")
        self.service.store.save(data)
        mutations = list(self.runner.mutations)
        self.window._deployment_failed("Simulated interruption before GPT initialization")
        self.assertIn("MIRROR_CREATED", tab.explanation.text())
        self.assertIn("MIRROR_CREATED", tab.deployment_banner.text())
        self.assertIn("MIRROR_CREATED", tab.host_preparation.summary.text())
        self.assertIn("MIRROR_CREATED", tab.storage_deployment.details.toPlainText())
        self.assert_recorded_members(tab)
        self.assertFalse(tab.storage_deployment.continue_button.isEnabled())
        self.assert_legacy_writes_locked(tab)
        self.assertEqual(self.runner.mutations, mutations)

    def test_inspect_completion_cannot_restore_continuation_for_corrupt_manifest(self):
        tab = self.render()
        self.domain.manifest.path.write_text("{invalid manifest evidence", encoding="utf-8")
        mutations = list(self.runner.mutations)
        result = dict(status="RECOVERY REQUIRED", recorded=self.service.store.load()["deployment"], live=None)
        self.window._deployment_completed("inspect", result)
        self.window._set_storage_controls_busy(False)
        self.assertFalse(tab.storage_deployment.continue_button.isEnabled())
        self.assertIn("REVIEW", tab.production_vhdx.snapshot["state"])
        self.assertNotIn("NOT CREATED", tab.production_vhdx.summary.text())
        self.assert_legacy_writes_locked(tab)
        self.assertEqual(self.runner.mutations, mutations)

    def test_recorded_pool_populates_every_evaluation_subpane_without_live_readiness_claims(self):
        tab = self.render()
        data = self.service.store.load()["deployment"]
        pool_id = data["identities"]["pool_id"]
        before = {path: path.read_bytes() for path in self.domain.root.glob("*.json")}
        storage_calls = list(self.domain.runner.calls)
        mutations = list(self.runner.mutations)
        self.window._refresh_host_preparation()
        panes = (
            tab.production_readiness.details.toPlainText(),
            tab.production_readiness.commands.toPlainText(),
            tab.requirements.toPlainText(),
            tab.preview.toPlainText(),
        )
        self.assertIn("RECOVERY REQUIRED", tab.production_readiness.status.text())
        self.assertIn("POOL_CREATED", tab.production_readiness.status.text())
        for text in panes:
            self.assertTrue(text.strip())
            self.assertIn("POOL_CREATED", text)
            self.assertIn(pool_id, text)
            self.assertNotIn("PREVIEW ONLY", text)
            self.assertNotIn("FUTURE", text)
            self.assertNotIn("New-StoragePool", text)
        layout = panes[0]
        for word in ("Mirror", "Fixed", "Requested"):
            self.assertIn(word, layout)
        self.assertIn("not yet verified", layout.lower())
        self.assertEqual(tab.drive_table.rowCount(), 4)
        for row in range(4):
            self.assertTrue(any(
                tab.drive_table.item(row, column) is not None
                and tab.drive_table.item(row, column).text().strip()
                for column in range(tab.drive_table.columnCount())
            ))
        self.assert_legacy_writes_locked(tab)
        self.assertEqual({path: path.read_bytes() for path in self.domain.root.glob("*.json")}, before)
        self.assertEqual(self.domain.runner.calls, storage_calls)
        self.assertEqual(self.runner.mutations, mutations)

    def test_recorded_evaluation_survives_backend_switch_assessment_and_plan_refresh(self):
        tab = self.render()
        pool_id = self.service.store.load()["deployment"]["identities"]["pool_id"]
        calls = list(self.runner.mutations)
        for _ in range(2):
            tab.backend_selector.setCurrentText("Windows Storage Spaces")
            tab.backend_selector.setCurrentText(self.window._vhdx_backend.name)
            self.window._refresh_backend_assessments(set())
            tab._render_production_plan()
            self.assertIn("RECOVERY REQUIRED", tab.production_readiness.status.text())
            for text in (
                tab.production_readiness.details.toPlainText(),
                tab.production_readiness.commands.toPlainText(),
                tab.requirements.toPlainText(),
                tab.preview.toPlainText(),
            ):
                self.assertIn(pool_id, text)
                self.assertNotIn("PREVIEW ONLY", text)
                self.assertNotIn("New-StoragePool", text)
            self.assertEqual(tab.drive_table.rowCount(), 4)
            self.assert_legacy_writes_locked(tab)
        self.assertEqual(self.runner.mutations, calls)

    def test_untrusted_deployment_clears_old_evaluation_evidence_without_claiming_absence(self):
        tab = self.render()
        deployment = self.service.store.load()["deployment"]
        pool_id = deployment["identities"]["pool_id"]
        member_path = deployment["authorized"]["members"]["1"]["path"]
        self.service.store.path.write_text("{untrusted deployment", encoding="utf-8")
        before = {path: path.read_bytes() for path in self.domain.root.glob("*.json")}
        calls = list(self.runner.mutations)
        self.window._refresh_host_preparation()
        tab._render_production_plan()
        self.assertIn("RECOVERY REQUIRED", tab.production_readiness.status.text())
        for text in (
            tab.production_readiness.details.toPlainText(),
            tab.production_readiness.commands.toPlainText(),
            tab.requirements.toPlainText(),
            tab.preview.toPlainText(),
        ):
            self.assertTrue(text.strip())
            self.assertNotIn(pool_id, text)
            self.assertNotIn(member_path, text)
            self.assertNotIn("NOT CREATED", text)
            self.assertNotIn("NOT DEPLOYED", text)
        self.assertEqual(tab.drive_table.rowCount(), 0)
        self.assertFalse(tab.storage_deployment.continue_button.isEnabled())
        self.assert_legacy_writes_locked(tab)
        self.assertEqual({path: path.read_bytes() for path in self.domain.root.glob("*.json")}, before)
        self.assertEqual(self.runner.mutations, calls)
