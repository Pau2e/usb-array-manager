import time
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QDialog

import test_production_ui as production_ui
import test_deployment_revision as revision
from test_deployment_continuation import stop_after_verified_pool
from test_storage_deployment import FakeDeploymentRunner
from usb_array_manager.services.storage_deployment import DeploymentConfirmation, StorageDeploymentService
from usb_array_manager.services.raid10_plan_store import Raid10PlanStore
from usb_array_manager.ui.storage_deployment import DeploymentDialog
from usb_array_manager.ui.main_window import MainWindow


class DeploymentUiTests(unittest.TestCase):
    def setUp(self):
        self.fixture = production_ui.ProductionWindowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.domain = self.fixture.domain
        self.domain.create()
        Raid10PlanStore(self.domain.root / "raid10_plan.json").save(
            self.domain.plan.pairs, saved_at=self.domain.plan.saved_at,
        )
        self.window = self.fixture.window
        self.runner = FakeDeploymentRunner(self.domain.runner)
        self.service = StorageDeploymentService(self.domain.service, runner_factory=lambda: self.runner)
        self.window._deployment_service = self.service
        self.page = self.window._backend_tab.storage_deployment
        self.enterContext(patch("usb_array_manager.ui.operation_feedback.OperationFeedback._play_sound"))
        self.enterContext(patch("usb_array_manager.ui.operation_feedback.QMessageBox"))

    def finish(self):
        deadline = time.monotonic() + 25
        while self.window._storage_job_active() and time.monotonic() < deadline:
            self.fixture.app.processEvents()
            time.sleep(0.001)
        self.fixture.app.processEvents()
        self.assertFalse(self.window._storage_job_active())

    def prepare_failed_size_revision(self):
        fixture = revision.RevisedMirrorTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        domain = fixture.fixture.fixture.domain
        self.service, self.runner = fixture.service, fixture.runner
        self.window._slot_store = domain.slots
        self.window._preparation_service = domain.preparation
        self.window._production_service = domain.service
        self.window._vhdx_backend = domain.backend
        self.window._raid_backends[domain.backend.name] = domain.backend
        self.window._saved_raid10_plan = domain.plan
        self.window._deployment_service = self.service
        self.window._show_devices(domain.devices)
        return fixture

    def test_revised_size_dialog_requires_new_phrase_and_cancel_does_not_write(self):
        self.prepare_failed_size_revision()
        self.assertTrue(self.page.revision_button.isEnabled())
        review = self.service.review_revision()
        dialog = DeploymentDialog(review, self.window)
        self.addCleanup(dialog.close)
        self.assertIn("48 GiB", dialog.windowTitle())
        dialog.acknowledge.setChecked(True)
        dialog.phrase.setText("CONTINUE STORAGE MIRROR " + review.payload["deployment_id"][:8].upper())
        self.assertFalse(dialog.execute.isEnabled())
        dialog.phrase.setText(review.phrase)
        self.assertTrue(dialog.execute.isEnabled())
        calls = list(self.runner.mutations)
        with patch("usb_array_manager.ui.main_window.DeploymentDialog") as confirm:
            confirm.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.revision_button.click()
            self.finish()
        self.assertEqual(self.runner.mutations, calls)

    def test_revised_gui_uses_same_remaining_service_stages(self):
        self.prepare_failed_size_revision()
        calls = list(self.runner.mutations)
        with patch("usb_array_manager.ui.main_window.DeploymentDialog") as dialog:
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            def confirmation():
                review = dialog.call_args.args[0]
                return DeploymentConfirmation(review, review.phrase)
            dialog.return_value.confirmation.side_effect = confirmation
            self.page.revision_button.click()
            self.window._review_deployment_revision()
            self.finish()
        self.assertIn("COMPLETE", self.page.summary.text())
        self.assertEqual(self.runner.mutations[len(calls):], [
            "MIRROR_CREATED", "DISK_INITIALIZED", "PARTITION_CREATED", "FORMAT_COMPLETED", "IO_VERIFIED"])
        self.assertEqual(self.service.store.load()["deployment"]["authorized"]["size"], 48 * 1024**3)
        self.assertFalse(self.page.revision_button.isEnabled())

    def test_missing_pool_blocks_revision_across_record_only_refresh(self):
        self.prepare_failed_size_revision()
        record = self.service.store.load()["deployment"]
        calls = list(self.runner.mutations)
        self.window._deployment_completed("inspect", dict(
            status="RECOVERY REQUIRED", recorded=record, live=dict(pool_candidates=[]), blockers=["Pool not discovered"]))
        self.window._set_storage_controls_busy(False)
        self.assertFalse(self.page.revision_button.isEnabled())
        self.window._refresh_host_preparation()
        self.assertFalse(self.page.revision_button.isEnabled())
        self.assertTrue(self.page.inspect_button.isEnabled())
        self.assertIn("not discovered", self.page.revision_button.toolTip())
        self.assertEqual(self.runner.mutations, calls)

    def test_confirmation_requires_acknowledgement_and_plan_specific_phrase(self):
        review = self.service.review()
        dialog = DeploymentDialog(review, self.window)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.execute.isEnabled())
        dialog.phrase.setText(review.phrase)
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        self.assertTrue(dialog.execute.isEnabled())
        dialog.phrase.setText("DEPLOY STORAGE MIRROR")
        self.assertFalse(dialog.execute.isEnabled())
        self.assertEqual(self.runner.mutations, [])

    def test_review_cancel_and_duplicate_dispatch_are_safe(self):
        with (
            patch("usb_array_manager.ui.main_window.DeploymentDialog") as dialog,
            patch.object(self.service, "review", wraps=self.service.review) as review,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.review_button.click()
            self.assertFalse(self.page.review_button.isEnabled())
            self.window._review_storage_deployment()
            self.finish()
            review.assert_called_once()
        self.assertEqual(self.runner.mutations, [])
        self.assertFalse(self.service.store.path.exists())
        self.assertIn("cancelled", self.page.progress.text())

    def test_confirmed_flow_uses_service_worker_and_keeps_progress_until_finished(self):
        with patch("usb_array_manager.ui.main_window.DeploymentDialog") as dialog:
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            def confirmation():
                review = dialog.call_args.args[0]
                return DeploymentConfirmation(review, review.phrase)
            dialog.return_value.confirmation.side_effect = confirmation
            self.page.review_button.click()
            self.finish()
        self.assertIn("COMPLETE", self.page.summary.text())
        self.assertEqual(self.service.store.load()["deployment"]["stage"], "FINAL_VERIFIED")
        self.assertFalse(self.window._operation_feedback.active)
        self.assertEqual(self.window._operation_feedback.bar.value(), 100)
        self.assertFalse(self.page.review_button.isEnabled())
        self.assertFalse(self.window._backend_tab.host_preparation.prepare_button.isEnabled())
        self.assertFalse(self.window._backend_tab.production_vhdx.verify_button.isEnabled())
        self.assertEqual(len(self.runner.mutations), 10)

    def test_restart_page_uses_persisted_incomplete_state_without_dispatch(self):
        review = self.service.review()
        self.runner.fault = "POOL_CREATED"
        with self.assertRaises(RuntimeError):
            self.service.deploy(DeploymentConfirmation(review, review.phrase))
        calls = list(self.runner.mutations)
        self.window._deployment_failed("Interrupted deployment")
        self.window._set_storage_controls_busy(False)
        self.assertFalse(self.page.review_button.isEnabled())
        self.window._refresh_host_preparation()
        self.assertIn("RECOVERY REQUIRED", self.page.summary.text())
        self.assertFalse(self.page.review_button.isEnabled())
        self.assertEqual(self.runner.mutations, calls)

    def test_existing_deployment_allows_backend_selection_but_blocks_legacy_writes(self):
        stop_after_verified_pool(self.service)
        calls = list(self.runner.mutations)
        self.window._refresh_host_preparation()
        tab = self.window._backend_tab
        self.assertTrue(tab.backend_selector.isEnabled())
        tab.backend_selector.setCurrentText(self.window._vhdx_backend.name)
        self.assertEqual(self.window._selected_backend_name, self.window._vhdx_backend.name)
        self.assertFalse(tab.vhdx_panel.isHidden())
        for busy in (True, False):
            self.window._set_storage_controls_busy(busy)
            self.assertEqual(tab.backend_selector.isEnabled(), not busy)
            self.assertEqual(self.page.continue_button.isEnabled(), not busy)
            self.assertFalse(tab.probe_button.isEnabled())
            self.assertFalse(tab.probe_all_button.isEnabled())
            self.assertFalse(tab.together_button.isEnabled())
            self.assertFalse(tab.host_preparation.prepare_button.isEnabled())
            self.assertFalse(tab.production_vhdx.create_button.isEnabled())
            self.assertFalse(tab.production_vhdx.verify_button.isEnabled())
        self.window._refresh_backend_assessments(set())
        self.assertTrue(tab.backend_selector.isEnabled())
        self.assertFalse(tab.probe_button.isEnabled())
        self.assertEqual(self.runner.mutations, calls)

    def test_restart_defaults_to_vhdx_backend_for_existing_deployment(self):
        stop_after_verified_pool(self.service)
        calls = list(self.runner.mutations)
        with (
            patch("usb_array_manager.ui.main_window.SlotStore", return_value=self.domain.slots),
            patch("usb_array_manager.ui.main_window.HostPreparationService", return_value=self.domain.preparation),
            patch("usb_array_manager.ui.main_window.ProductionVhdxService", return_value=self.domain.service),
            patch("usb_array_manager.ui.main_window.QTimer.singleShot"),
        ):
            restarted = MainWindow()
        self.addCleanup(restarted.close)
        restarted._reconciliation_timer.stop()
        tab = restarted._backend_tab
        self.assertEqual(restarted._selected_backend_name, restarted._vhdx_backend.name)
        self.assertEqual(tab.backend_selector.currentText(), restarted._vhdx_backend.name)
        self.assertTrue(tab.backend_selector.isEnabled())
        self.assertFalse(tab.vhdx_panel.isHidden())
        self.assertTrue(tab.storage_deployment.continue_button.isEnabled())
        self.assertFalse(tab.probe_button.isEnabled())
        self.assertFalse(tab.host_preparation.prepare_button.isEnabled())
        self.assertEqual(self.runner.mutations, calls)

    def test_continuation_review_cancellation_and_distinct_phrase(self):
        stop_after_verified_pool(self.service)
        self.window._refresh_host_preparation()
        self.assertTrue(self.page.continue_button.isEnabled())
        review = self.service.review_continuation()
        dialog = DeploymentDialog(review, self.window)
        self.addCleanup(dialog.close)
        self.assertIn("continuation", dialog.windowTitle())
        dialog.acknowledge.setChecked(True)
        dialog.phrase.setText(review.phrase.replace("CONTINUE", "DEPLOY"))
        self.assertFalse(dialog.execute.isEnabled())
        dialog.phrase.setText(review.phrase)
        self.assertTrue(dialog.execute.isEnabled())
        calls = list(self.runner.mutations)
        with patch("usb_array_manager.ui.main_window.DeploymentDialog") as confirmation:
            confirmation.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.continue_button.click()
            self.finish()
        self.assertEqual(self.runner.mutations, calls)
        self.assertTrue(self.page.continue_button.isEnabled())

    def test_gui_continuation_uses_existing_pool_and_completion_receipt(self):
        stop_after_verified_pool(self.service)
        self.window._refresh_host_preparation()
        calls = list(self.runner.mutations)
        with patch("usb_array_manager.ui.main_window.DeploymentDialog") as dialog:
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            def confirmation():
                review = dialog.call_args.args[0]
                return DeploymentConfirmation(review, review.phrase)
            dialog.return_value.confirmation.side_effect = confirmation
            self.page.continue_button.click()
            self.window._review_deployment_continuation()
            self.finish()
        self.assertIn("COMPLETE", self.page.summary.text())
        self.assertFalse(self.page.continue_button.isEnabled())
        self.assertEqual(self.runner.mutations[len(calls):], [
            "MIRROR_CREATED", "DISK_INITIALIZED", "PARTITION_CREATED", "FORMAT_COMPLETED", "IO_VERIFIED",
        ])
        self.assertEqual(self.service.inspect()["status"], "COMPLETE")
