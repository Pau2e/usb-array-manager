"""The backend header must reflect host preparation, not capability alone."""

import unittest
from dataclasses import replace

from PySide6.QtWidgets import QApplication

from usb_array_manager.models.raid_backend import BackendAssessment, SUPPORTED
from usb_array_manager.services.production_planning import (
    ProductionPlan, ReadinessCheck, with_preparation_readiness,
)
from usb_array_manager.ui.device_tabs import BackendDeploymentTab


class BackendReadinessHeaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tab = BackendDeploymentTab()
        self.addCleanup(self.tab.close)
        self.assessment = BackendAssessment(
            "VHDX-backed Storage Spaces", SUPPORTED, "Production deployment: READY",
            (), (), (), "PREVIEW ONLY",
        )
        self.plan = ProductionPlan(
            "WARNING", (ReadinessCheck("Four-member VHDX validation", "READY", "Passed"),),
            (), 0, 0, 0, 0, 0, 0, 0, "PREVIEW ONLY",
        )
        self.ready = with_preparation_readiness(
            self.plan, {slot: ("PREPARED", "Current proof") for slot in range(1, 5)},
        )
        self.blocked = with_preparation_readiness(
            self.plan, {slot: (("PREPARED", "Current proof") if slot == 3 else
                              ("BLOCKED", "NO MATCH: saved physical proof chain"))
                        for slot in range(1, 5)},
        )

    def assert_blocked(self):
        self.assertIn("Production prerequisites: BLOCKED", self.tab.explanation.text())
        self.assertNotIn("Production prerequisites: READY", self.tab.explanation.text())
        self.assertIn("Production deployment: PREVIEW ONLY", self.tab.explanation.text())

    def test_capability_success_without_current_plan_cannot_report_ready(self):
        self.tab.set_assessment(self.assessment)
        self.assert_blocked()
        self.assertEqual(self.tab.status.text(), SUPPORTED)

    def test_one_prepared_member_blocks_header_and_nested_readiness(self):
        self.tab.set_assessment(self.assessment)
        self.tab.set_production_plan(self.blocked)
        self.assert_blocked()
        self.assertIn("BLOCKED", self.tab.production_readiness.status.text())
        self.assertIn("Host Preparation reconciliation", self.tab.explanation.toolTip())
        self.assertIn("NO MATCH", self.tab.explanation.toolTip())
        self.assertEqual(self.tab.status.text(), SUPPORTED)

    def test_assessment_refresh_cannot_overwrite_preparation_block(self):
        self.tab.set_production_plan(self.blocked)
        for _ in range(3):
            self.tab.set_assessments({self.assessment.backend_name: self.assessment},
                                     self.assessment.backend_name)
            self.assert_blocked()

    def test_plan_before_assessment_uses_same_preparation_decision(self):
        self.tab.set_production_plan(self.blocked)
        self.assert_blocked()
        self.tab.set_assessment(self.assessment)
        self.assert_blocked()

    def test_clearing_cleanup_does_not_clear_host_preparation_block(self):
        self.tab.set_assessment(self.assessment)
        self.tab.set_production_plan(self.blocked)
        self.tab.set_cleanup_blocker("UNRESOLVED: temporary member")
        self.assertIn("temporary VHDX cleanup unresolved", self.tab.explanation.text())
        self.assertIn("UNRESOLVED", self.tab.explanation.toolTip())
        self.tab.set_cleanup_blocker("")
        self.assert_blocked()
        self.assertIn("Host Preparation reconciliation", self.tab.explanation.toolTip())

    def test_all_prepared_and_validated_members_restore_matching_ready_views(self):
        self.tab.set_assessment(self.assessment)
        self.tab.set_production_plan(self.blocked)
        self.tab.set_production_plan(self.ready)
        self.assertIn("Production prerequisites: READY", self.tab.explanation.text())
        self.assertIn("Production prerequisites: READY", self.tab.production_readiness.status.text())
        self.assertEqual(self.tab.explanation.toolTip(), "")
        self.assertEqual(self.tab.explanation.styleSheet(), "")

    def test_new_backend_blocker_cannot_be_hidden_by_older_ready_plan(self):
        self.tab.set_production_plan(self.ready)
        self.tab.set_assessment(replace(self.assessment, blockers=("Member disconnected",)))
        self.assert_blocked()
        self.assertIn("Member disconnected", self.tab.explanation.toolTip())

    def test_other_backend_cannot_borrow_vhdx_readiness(self):
        self.tab.set_production_plan(self.ready)
        direct = replace(self.assessment, backend_name="Windows Storage Spaces",
                         status="UNSUPPORTED", explanation="Physical removable disks cannot be pooled.",
                         blockers=("Removable disks",))
        self.tab.set_assessment(direct)
        self.assertNotIn("Production prerequisites: READY", self.tab.explanation.text())
        self.assertIn("Physical removable disks cannot be pooled", self.tab.explanation.text())
        self.tab.set_assessment(self.assessment)
        self.assertIn("Production prerequisites: READY", self.tab.explanation.text())


if __name__ == "__main__":
    unittest.main()
