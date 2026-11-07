import threading
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QLabel, QPushButton
from usb_array_manager.services.production_vhdx import PHRASE, ProductionConfirmation
from usb_array_manager.ui.production_vhdx import (
    ProductionConfirmationDialog,
    ProductionVhdxPage,
)
from usb_array_manager.ui.device_tabs import BackendDeploymentTab


class ProductionPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_dialog_requires_exact_typed_phrase_and_cancel_is_default(self):
        from test_production_vhdx import ProductionVhdxTests

        domain = ProductionVhdxTests(
            "test_typed_confirmation_no_single_click_execution"
        )
        domain.setUp()
        self.addCleanup(domain.doCleanups)
        review = domain.service.review()
        dialog = ProductionConfirmationDialog(review)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.execute_button.isEnabled())
        for text in ("", PHRASE.lower(), PHRASE + " "):
            dialog.phrase.setText(text)
            self.assertFalse(dialog.execute_button.isEnabled())
        dialog.phrase.setText(PHRASE)
        self.assertTrue(dialog.execute_button.isEnabled())
        dialog.confirmation().check()
        self.assertFalse(domain.runner.files)

    def test_existing_files_block_creation_and_restart_verification_requires_host_proof(
        self,
    ):
        page = ProductionVhdxPage()
        self.addCleanup(page.close)
        page.set_prerequisites(True, "All current prerequisites proven")
        self.assertTrue(page.create_button.isEnabled())
        page.set_snapshot(
            dict(state="STALE", created=4, verified=0, detached=4, generation="known")
        )
        self.assertFalse(page.create_button.isEnabled())
        self.assertTrue(page.verify_button.isEnabled())
        page.set_prerequisites(False, "Host identity changed", hosts_ready=False)
        self.assertFalse(page.verify_button.isEnabled())
        page.set_prerequisites(
            False, "Temporary proof absent on restart", hosts_ready=True
        )
        self.assertTrue(page.verify_button.isEnabled())
        page.set_busy(False, scanning=True)
        self.assertFalse(page.verify_button.isEnabled())
        self.assertFalse(page.inspect_button.isEnabled())
        page.set_busy(False)
        page.set_snapshot(
            dict(
                state="READY",
                created=4,
                verified=0,
                detached=0,
                verification_available=False,
            )
        )
        self.assertFalse(
            page.verify_button.isEnabled()
        )  # A saved READY label cannot bypass current file proof.

    def test_completed_preview_does_not_repeat_creation_commands_and_future_is_preview_only(
        self,
    ):
        page = ProductionVhdxPage()
        self.addCleanup(page.close)
        page.set_snapshot(dict(state="READY", created=4, verified=4, detached=4))
        base = "PREVIEW ONLY\ncreate vdisk file=old\nStorage Spaces creation — FUTURE STORAGE MODIFICATION\n$pool = New-StoragePool <FUTURE>"
        preview = page.render_preview(base)
        self.assertNotIn("create vdisk", preview)
        self.assertIn("COMPLETED THIS SESSION", preview)
        self.assertIn("PREVIEW ONLY", preview)
        self.assertIn("4/4", preview)
        self.assertIn("DO NOT RECREATE", preview)
        labels = [button.text() for button in page.findChildren(QPushButton)]
        self.assertFalse(
            any(
                "pool" in label.lower() or "format" in label.lower() for label in labels
            )
        )

    def test_backend_top_level_wording_never_claims_full_deployment_ready(self):
        from test_backend_presentation import BackendPresentationTests

        fixture = BackendPresentationTests()
        fixture.setUp()
        tab = BackendDeploymentTab()
        self.addCleanup(tab.close)
        tab.set_assessment(fixture.assess())
        labels = "\n".join(label.text() for label in tab.findChildren(QLabel))
        self.assertNotIn("Production deployment: READY", labels)
        self.assertIn("Production prerequisites: BLOCKED", labels)
        self.assertNotIn("Production prerequisites: READY", labels)
        self.assertIn("Production deployment: PREVIEW ONLY", labels)

    def test_stale_member_state_and_older_progress_cannot_hide_created_slot_three(self):
        import copy
        from test_production_resume import ProductionResumeTests

        fixture = ProductionResumeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        page = ProductionVhdxPage()
        self.addCleanup(page.close)
        page.set_prerequisites(True, "Current evidence proven")
        current = fixture.service.inspect()
        page.set_snapshot(current)
        self.assertIn("Slot 3: CREATED — OWNERSHIP PROVEN", page.details.toPlainText())
        self.assertTrue(page.resume_button.isEnabled())
        self.assertFalse(page.verify_button.isEnabled())
        stale = copy.deepcopy(current["manifest"])
        stale["events"] = stale["events"][:-2]
        stale["members"]["3"].update(ownership=None, created_at=None)
        page.set_snapshot(fixture.service.snapshot(stale))
        self.assertEqual(page.snapshot["created"], 3)
        self.assertIn("Slot 3: CREATED — OWNERSHIP PROVEN", page.details.toPlainText())
        page.set_busy(True)
        self.assertFalse(page.resume_button.isEnabled())

    def test_resume_dialog_requires_own_phrase_and_lists_preserved_and_missing_slots(
        self,
    ):
        from test_production_resume import ProductionResumeTests
        from usb_array_manager.services.production_vhdx import RESUME_PHRASE

        fixture = ProductionResumeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        review = fixture.service.review_resume()
        dialog = ProductionConfirmationDialog(review)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.execute_button.isEnabled())
        dialog.phrase.setText(PHRASE)
        self.assertFalse(dialog.execute_button.isEnabled())
        dialog.phrase.setText(RESUME_PHRASE)
        self.assertTrue(dialog.execute_button.isEnabled())
        dialog.confirmation().check()
        self.assertIn("1, 2, 3", review.describe())
        self.assertIn("Create ONLY absent slots: 4", review.describe())


class ProductionWindowTests(unittest.TestCase):
    def setUp(self):
        from test_production_vhdx import ProductionVhdxTests
        from test_inventory_benchmark_tabs import InventoryBenchmarkTabTests

        self.domain = ProductionVhdxTests(
            "test_typed_confirmation_no_single_click_execution"
        )
        self.domain.setUp()
        self.addCleanup(self.domain.doCleanups)
        self.fixture = InventoryBenchmarkTabTests(
            "test_separate_pages_own_original_panels_and_models"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.window = self.fixture.window
        self.app = self.fixture.app
        self.window.refresh_devices = Mock()
        self.window._slot_store = self.domain.slots
        self.window._preparation_service = self.domain.preparation
        self.window._production_service = self.domain.service
        self.window._vhdx_backend = self.domain.backend
        self.window._raid_backends[self.domain.backend.name] = self.domain.backend
        self.window._saved_raid10_plan = self.domain.plan
        self.window._show_devices(self.domain.devices)
        # Replacing the fixture's old hosts correctly invalidates session proof.
        self.domain.temporary_proof()
        self.window._refresh_host_preparation()
        self.page = self.window._backend_tab.production_vhdx
        self.window._backend_tab.host_preparation.table.selectRow(0)

    def finish(self):
        deadline = time.monotonic() + 10
        while self.window._storage_job_active() and time.monotonic() < deadline:
            self.app.processEvents()
            threading.Event().wait(0.001)
        self.app.processEvents()
        self.assertFalse(self.window._storage_job_active())

    def test_review_cancel_does_not_create_files_or_manifest(self):
        self.assertTrue(self.page.create_button.isEnabled())
        with patch(
            "usb_array_manager.ui.main_window.ProductionConfirmationDialog"
        ) as dialog:
            dialog.return_value.exec.return_value = 0
            self.page.create_button.click()
            self.assertFalse(self.page.create_button.isEnabled())
            self.finish()
        self.assertFalse(self.domain.runner.files)
        self.assertFalse(self.domain.manifest.path.exists())
        self.assertIn("cancelled", self.page.progress.text())
        self.assertTrue(self.page.create_button.isEnabled())

    def test_typed_confirmed_action_creates_once_and_updates_counts_and_busy_state(
        self,
    ):
        review = self.domain.service.review()
        with patch(
            "usb_array_manager.ui.main_window.ProductionConfirmationDialog"
        ) as dialog:
            dialog.return_value.exec.return_value = 1
            dialog.return_value.confirmation.return_value = ProductionConfirmation(
                review, PHRASE
            )
            self.page.create_button.click()
            self.window._review_production_creation()  # Explicit duplicate must not start another worker.
            self.assertIn("rejected", self.page.progress.text())
            self.assertFalse(
                self.window._backend_tab.host_preparation.recheck_button.isEnabled()
            )
            self.finish()
        self.assertEqual(
            len([c for c in self.domain.runner.calls if c[0] == "create"]), 4
        )
        self.assertEqual(self.page.snapshot["verified"], 4, self.page.snapshot)
        self.assertEqual(self.page.snapshot["detached"], 4)
        self.assertFalse(self.page.create_button.isEnabled())
        self.assertTrue(self.page.verify_button.isEnabled())
        self.assertIn(
            "COMPLETED THIS SESSION",
            self.window._backend_tab.production_readiness.commands.toPlainText(),
        )
        self.assertNotIn(
            "create vdisk",
            self.window._backend_tab.production_readiness.commands.toPlainText(),
        )
        self.assertTrue(
            self.window._backend_tab.host_preparation.recheck_button.isEnabled()
        )
        self.domain.preparation.formatter.format.assert_not_called()

    def test_startup_only_inspects_owned_manifest_never_auto_attaches(self):
        self.domain.create()
        self.domain.runner.calls.clear()
        self.domain.service = self.domain.make_service()
        self.window._production_service = self.domain.service
        self.domain.backend.record_together(None)
        self.window._show_devices(self.domain.devices)
        self.window._scan_thread = Mock()
        self.window._rescan_requested = False
        self.window._scan_finished()
        self.finish()
        self.assertEqual(self.page.snapshot["state"], "STALE")
        self.assertEqual(self.page.snapshot["created"], 4)
        self.assertEqual(self.page.snapshot["verified"], 0)
        self.assertTrue(self.page.verify_button.isEnabled())
        self.assertFalse(self.page.create_button.isEnabled())
        self.assertFalse(
            any(
                c[0] in {"create", "attach", "detach"} for c in self.domain.runner.calls
            )
        )

    def test_review_query_worker_keeps_gui_responsive_and_snapshot_does_not_execute(
        self,
    ):
        release = threading.Event()
        self.addCleanup(release.set)
        original = self.domain.runner.validate_hosts

        def validate(*args):
            if not release.wait(2):
                raise RuntimeError("Test timed out")
            return original(*args)

        with (
            patch.object(self.domain.runner, "validate_hosts", side_effect=validate),
            patch(
                "usb_array_manager.ui.main_window.ProductionConfirmationDialog"
            ) as dialog,
        ):
            dialog.return_value.exec.return_value = 0
            self.page.create_button.click()
            tick = []
            QTimer.singleShot(0, lambda: tick.append(True))
            self.app.processEvents()
            self.assertEqual(tick, [True])
            self.assertIsNotNone(self.window._production_thread)
            self.assertIn("Rechecking", self.page.progress.text())
            release.set()
            self.finish()
        self.assertFalse(self.domain.runner.files)

    def test_partial_failure_stays_incomplete_and_ui_cannot_retry_creation(self):
        review = self.domain.service.review()
        self.domain.runner.fail_create = review.paths[2]
        with patch(
            "usb_array_manager.ui.main_window.ProductionConfirmationDialog"
        ) as dialog:
            dialog.return_value.exec.return_value = 1
            dialog.return_value.confirmation.return_value = ProductionConfirmation(
                review, PHRASE
            )
            self.page.create_button.click()
            self.finish()
        self.assertEqual(self.page.snapshot["created"], 2)
        self.assertEqual(self.page.snapshot["verified"], 0)
        self.assertFalse(self.page.create_button.isEnabled())
        self.assertFalse(self.page.verify_button.isEnabled())
        self.assertEqual(len(self.domain.runner.files), 2)

    def test_resume_button_runs_single_review_and_creates_only_missing_member(self):
        from usb_array_manager.services.production_vhdx import (
            ProductionResumeConfirmation,
            RESUME_PHRASE,
        )

        review = self.domain.service.review()
        self.domain.runner.fail_create = review.paths[3]
        with self.assertRaises(Exception):
            self.domain.create()
        self.domain.runner.fail_create = None
        self.domain.runner.calls.clear()
        self.page.set_snapshot(self.domain.service.inspect())
        self.assertTrue(self.page.resume_button.isEnabled())
        confirmation = ProductionResumeConfirmation(
            self.domain.service.review_resume(), RESUME_PHRASE
        )
        with patch(
            "usb_array_manager.ui.main_window.ProductionConfirmationDialog"
        ) as dialog:
            dialog.return_value.exec.return_value = 1
            dialog.return_value.confirmation.return_value = confirmation
            self.page.resume_button.click()
            self.window._review_production_resume()
            self.assertIn("rejected", self.page.progress.text())
            self.finish()
        self.assertEqual(
            [c[1] for c in self.domain.runner.calls if c[0] == "create"],
            [review.paths[3]],
        )
        self.assertEqual(self.page.snapshot["created"], 4)
        self.assertEqual(self.page.snapshot["verified"], 4)
        self.assertFalse(self.page.resume_button.isEnabled())
        self.assertFalse(self.page.create_button.isEnabled())

    def test_cancel_resume_preserves_all_files_without_mutation(self):
        review = self.domain.service.review()
        self.domain.runner.fail_create = review.paths[3]
        with self.assertRaises(Exception):
            self.domain.create()
        self.domain.runner.fail_create = None
        self.domain.runner.calls.clear()
        self.page.set_snapshot(self.domain.service.inspect())
        with patch(
            "usb_array_manager.ui.main_window.ProductionConfirmationDialog"
        ) as dialog:
            dialog.return_value.exec.return_value = 0
            self.page.resume_button.click()
            self.finish()
        self.assertEqual(len(self.domain.runner.files), 3)
        self.assertFalse(
            any(
                c[0] in {"create", "attach", "detach"} for c in self.domain.runner.calls
            )
        )
