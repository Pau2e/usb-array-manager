"""Four-member cleanup presentation; fake inventory and no storage operations."""

import unittest
from dataclasses import replace

from PySide6.QtWidgets import QApplication

from test_vhdx_probe import device
from test_vhdx_validation_state import successful_validation
from usb_array_manager.models.raid_backend import BackendAssessment, SUPPORTED
from usb_array_manager.models.vhdx_probe import VhdxProbeResult
from usb_array_manager.services.production_planning import ProductionPlan, ReadinessCheck
from usb_array_manager.ui.device_tabs import BackendDeploymentTab


class TogetherStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tab = BackendDeploymentTab()
        self.addCleanup(self.tab.deleteLater)
        self.devices = tuple(device(slot, "NTFS") for slot in range(1, 5))
        self.assessment = BackendAssessment(
            "VHDX-backed Storage Spaces", SUPPORTED, "Production deployment: READY",
            (), (), (), "PREVIEW ONLY",
        )
        self.plan = ProductionPlan(
            "WARNING", (ReadinessCheck("Four-member VHDX validation", "READY", "Passed"),),
            (), 0, 0, 0, 0, 0, 0, 0, "PREVIEW ONLY",
        )
        self.ready = successful_validation()
        self.failed_member = replace(
            self.ready.members[0], status="CLEANUP FAILED",
            cleanup_status="FAILED: UNPROVEN / INCOMPLETE: detach failed",
            leftover_path=self.ready.members[0].vhdx_path,
            may_remain_attached=True,
        )
        self.failed = replace(
            self.ready, status="FAILED", explanation="Cleanup failed",
            members=(self.failed_member, *self.ready.members[1:]),
        )
        self.refresh()

    def refresh(self):
        self.tab.set_devices(self.devices)
        self.tab.set_assessments(
            {self.assessment.backend_name: self.assessment}, self.assessment.backend_name,
        )
        self.tab.set_production_plan(self.plan)
        self.tab.set_probe_running(False)

    def assert_cleanup_blocked(self):
        self.assertIn("Production prerequisites: BLOCKED", self.tab.explanation.text())
        self.assertNotIn("Production prerequisites: READY", self.tab.explanation.text())
        self.assertIn("BLOCKED", self.tab.production_readiness.status.text())
        self.assertIn("cleanup", self.tab.requirements.toPlainText().lower())
        for button in (
            self.tab.probe_button, self.tab.probe_all_button,
            self.tab.together_button, self.tab.performance_button,
            self.tab.performance_all_button,
        ):
            self.assertFalse(button.isEnabled(), button.text())

    def test_cleanup_failure_overrides_ready_header_and_all_readiness_views(self):
        self.tab.set_together_result(self.failed)
        self.assert_cleanup_blocked()
        self.assertIn(self.failed_member.vhdx_path, self.tab.explanation.toolTip())
        self.assertIn("Temporary VHDX cleanup", self.tab.production_readiness.details.toPlainText())
        self.assertTrue(self.tab.production_readiness.commands.toPlainText().startswith("PREVIEW ONLY — BLOCKED"))
        self.assertEqual(self.tab.together_table.item(0, 6).text(), "CLEANUP FAILED")
        self.assertEqual(self.tab.status.text(), SUPPORTED)  # Capability is distinct from readiness.
        self.assertEqual(self.assessment.explanation, "Production deployment: READY")
        self.assertEqual(len(self.plan.checks), 1)  # Rendered block cannot mutate authoritative plan.

    def test_ordinary_refresh_and_busy_reset_do_not_clear_cleanup_failure(self):
        self.tab.set_together_result(self.failed)
        for _ in range(3):
            self.tab.set_probe_running(True)
            self.refresh()
            self.assert_cleanup_blocked()

    def test_later_ready_result_cannot_clear_prior_unresolved_artifact(self):
        self.tab.set_together_result(self.failed)
        self.tab.show_together_started()
        self.tab.set_together_result(self.ready)
        self.refresh()
        self.assert_cleanup_blocked()

    def test_cleanup_status_alone_blocks_even_without_leftover_path(self):
        member = replace(self.failed_member, leftover_path=None,
                         may_remain_attached=False, status="FAILED")
        self.tab.set_together_result(replace(self.failed, members=(member,)))
        self.assert_cleanup_blocked()

    def test_controller_restores_durable_block_before_and_after_inventory(self):
        other = BackendDeploymentTab()
        self.addCleanup(other.deleteLater)
        other.set_cleanup_blocker("RUNNING cleanup record for Slot 3")
        self.assertIn("BLOCKED", other.explanation.text())
        self.assertFalse(other.probe_button.isEnabled())
        other.set_assessment(self.assessment)
        self.assertIn("BLOCKED", other.explanation.text())
        self.assertIn("Slot 3", other.requirements.toPlainText())

    def test_explicit_controller_clear_restores_original_presentation(self):
        self.tab.set_together_result(self.failed)
        self.tab.set_cleanup_blocker("")
        self.assertIn("Production prerequisites: READY", self.tab.explanation.text())
        self.assertIn("Production prerequisites: READY", self.tab.production_readiness.status.text())
        self.assertNotIn("Temporary VHDX cleanup", self.tab.production_readiness.details.toPlainText())
        self.assertTrue(self.tab.probe_button.isEnabled())
        self.assertTrue(self.tab.together_button.isEnabled())

    def test_single_probe_success_is_labeled_separately_and_cannot_clear_block(self):
        self.tab.set_together_result(self.failed)
        probe = VhdxProbeResult(
            1, SUPPORTED, "single-probe.vhdx", "Attached; detached",
            self.ready.members[0].disk, "Detached and temporary file deleted",
            "NTFS", "Single probe completed", source_identity="USB-1",
        )
        self.tab.set_probe_result(probe)
        self.assert_cleanup_blocked()
        self.assertEqual(self.tab.single_probe_result_label.text(), "Last single-probe result — Slot 1")
        self.assertEqual(self.tab.vhdx_cleanup.text(), probe.cleanup_status)
        self.assertEqual(self.tab.together_table.item(0, 6).text(), "CLEANUP FAILED")

    def test_controller_clear_does_not_reenable_controls_while_worker_runs(self):
        self.tab.set_together_result(self.failed)
        self.tab.set_probe_running(True)
        self.tab.set_cleanup_blocker("")
        self.assertFalse(self.tab.probe_button.isEnabled())
        self.assertFalse(self.tab.probe_all_button.isEnabled())
        self.assertFalse(self.tab.together_button.isEnabled())
        self.assertFalse(self.tab.performance_button.isEnabled())
        self.assertFalse(self.tab.performance_all_button.isEnabled())

    def test_successful_four_member_cleanup_keeps_normal_readiness(self):
        self.tab.set_together_result(self.ready)
        self.refresh()
        self.assertIn("Production prerequisites: READY", self.tab.explanation.text())
        self.assertTrue(self.tab.together_button.isEnabled())
        self.assertEqual(self.tab.together_table.item(0, 6).text(), "READY")


if __name__ == "__main__":
    unittest.main()
