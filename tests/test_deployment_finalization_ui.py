"""Manual review of finishing an existing mirror, using disposable fake state."""

import copy
import json
import threading
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QPlainTextEdit

import test_storage_deployment_ui as deployment_ui
from usb_array_manager.services.storage_deployment import DeploymentConfirmation, DeploymentError, DeploymentReview
from usb_array_manager.ui.storage_deployment import DeploymentDialog, DeploymentPage


class UiFinalizationReview(DeploymentReview):
    @property
    def phrase(self):
        return "FINISH STORAGE MIRROR ABCD1234"

    def describe(self):
        return (
            "Finish the exact existing verified 48 GiB mirror.\n"
            "Remaining stages: GPT initialization, new partition, NTFS format and read/write verification."
        )


def ui_review():
    # Deliberate overlap proves finishing takes precedence over generic continuation/revision.
    return UiFinalizationReview(json.dumps(dict(
        deployment_id="abcd1234-ui-test", finalization={"operation_id": "verified-mirror"},
        continuation={"operation_id": "old"}, revision={"operation_id": "old"},
    )))


def mirror_record():
    return dict(
        status="RECOVERY REQUIRED", stage="MIRROR_CREATED", pending_stage=None,
        revised_from={"operation_id": "previous"}, identities={"pool_id": "exact-pool"},
    )


class FinalizationDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_existing_mirror_scope_cancel_default_and_exact_phrase(self):
        review = ui_review()
        dialog = DeploymentDialog(review)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.windowTitle(), "Authorize finishing verified mirror setup")
        self.assertEqual(dialog.execute.text(), "Finish setup and format NTFS")
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertFalse(dialog.execute.isEnabled())
        with self.assertRaises(ValueError):
            dialog.confirmation()
        self.assertIn("GPT initialization", dialog.acknowledge.text())
        self.assertIn("new partition", dialog.acknowledge.text())
        self.assertIn("NTFS format", dialog.acknowledge.text())
        self.assertIn("exact existing mirror", dialog.acknowledge.text())
        self.assertNotIn("new mirror", dialog.acknowledge.text())
        self.assertNotIn("new pool", dialog.acknowledge.text())
        description = dialog.findChild(QPlainTextEdit)
        self.assertTrue(description.isReadOnly())
        self.assertEqual(description.toPlainText(), review.describe())
        buttons = dialog.findChild(QDialogButtonBox)
        self.assertTrue(buttons.button(QDialogButtonBox.StandardButton.Cancel).isDefault())
        self.assertFalse(dialog.execute.autoDefault())
        dialog.phrase.setText(review.phrase)
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        self.assertTrue(dialog.execute.isEnabled())
        confirmation = dialog.confirmation()
        self.assertIsInstance(confirmation, DeploymentConfirmation)
        self.assertIs(confirmation.review, review)
        self.assertEqual(confirmation.phrase, review.phrase)
        confirmation.check()
        for phrase in (review.phrase.lower(), review.phrase + " ", "CONTINUE STORAGE MIRROR ABCD1234"):
            dialog.phrase.setText(phrase)
            self.assertFalse(dialog.execute.isEnabled())
            with self.assertRaises(DeploymentError):
                dialog.confirmation().check()
        dialog.reject()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)

    def test_button_requires_idle_trusted_revised_verified_mirror_without_pending_step(self):
        page = DeploymentPage()
        self.addCleanup(page.close)
        self.assertFalse(page.finalization_button.isEnabled())
        record = mirror_record()
        record["authorized"] = {"geometry": dict(resiliency="Mirror", copies=2, columns=2, provisioning="Fixed")}
        page.set_result(dict(status="RECOVERY REQUIRED", recorded=record, live=None))
        self.assertTrue(page.finalization_button.isEnabled())
        self.assertEqual(page.finalization_button.text(), "Review finishing verified mirror setup…")
        for stage in ("GPT initialization", "new partition", "NTFS format", "read/write verification"):
            self.assertIn(stage, page.summary.text())
        page.set_busy(True)
        self.assertFalse(page.finalization_button.isEnabled())
        page.set_busy(False)
        self.assertTrue(page.finalization_button.isEnabled())
        page.continuation_blocker = "Untrusted source receipt"
        page.set_busy(False)
        self.assertFalse(page.finalization_button.isEnabled())
        self.assertIn("Untrusted", page.finalization_button.toolTip())
        page.continuation_blocker = ""
        for change in (
            dict(status="COMPLETE"), dict(status="DEPLOYMENT INCOMPLETE"),
            dict(stage="POOL_CREATED"), dict(stage="DISK_INITIALIZED"),
            dict(stage="FINAL_VERIFIED"), dict(pending_stage="DISK_INITIALIZED"),
            dict(revised_from=None), dict(finalized_from={"operation_id": "old-finalization"}),
        ):
            with self.subTest(change=change):
                page.set_result(dict(status="RECOVERY REQUIRED", recorded=dict(record, **change), live=None))
                self.assertFalse(page.finalization_button.isEnabled())
        page.set_result(dict(status="NOT DEPLOYED", recorded=None, live=None))
        self.assertFalse(page.finalization_button.isEnabled())


class FinalizationWorkerUiTests(unittest.TestCase):
    def setUp(self):
        self.ui = deployment_ui.DeploymentUiTests()
        self.ui.setUp()
        self.addCleanup(self.ui.doCleanups)
        self.ui.prepare_failed_size_revision()
        self.window, self.page = self.ui.window, self.ui.page
        self.service, self.runner = self.ui.service, self.ui.runner
        self.review = ui_review()
        data = self.service.store.load()
        data["deployment"].update(mirror_record())
        self.service.store.save(data)
        self.record = data["deployment"]
        self.source = self.enterContext(patch.object(
            self.service, "_finalization_source", return_value=self.record, create=True,
        ))
        self.window._refresh_recorded_deployment()
        self.window._set_storage_controls_busy(False)
        self.assertTrue(self.page.finalization_button.isEnabled())

    def test_cancel_reviews_once_without_execution_storage_or_state_writes(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        with (
            patch.object(self.service, "review_finalization", return_value=self.review, create=True) as review,
            patch.object(self.service, "finalize_deployment", create=True) as finalize,
            patch("usb_array_manager.ui.main_window.DeploymentDialog") as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.finalization_button.click()
            self.assertFalse(self.page.finalization_button.isEnabled())
            self.window._review_storage_finalization()
            self.ui.finish()
            review.assert_called_once()
            finalize.assert_not_called()
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertTrue(self.page.finalization_button.isEnabled())
        self.assertIn("cancelled", self.page.progress.text())

    def test_confirmation_dispatches_only_finalization_once_on_worker(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        ui_thread, worker_threads = threading.get_ident(), []

        def review(log):
            worker_threads.append(threading.get_ident())
            log("Existing verified mirror: four remaining stages await human confirmation.")
            return self.review

        def finalize(confirmation, log):
            worker_threads.append(threading.get_ident())
            self.assertIsInstance(confirmation, DeploymentConfirmation)
            self.assertIs(confirmation.review, self.review)
            self.assertEqual(confirmation.phrase, self.review.phrase)
            complete = copy.deepcopy(self.record)
            complete.update(
                status="COMPLETE", stage="FINAL_VERIFIED", io_verified=True,
                finalized_from={"operation_id": "verified-mirror"},
                observed={"pool": {"id": "exact-pool"}},
            )
            return complete

        with (
            patch.object(self.service, "review_finalization", side_effect=review, create=True) as reviewed,
            patch.object(self.service, "finalize_deployment", side_effect=finalize, create=True) as finalized,
            patch.object(self.service, "review_revision") as revision_review,
            patch.object(self.service, "reattach_members") as reattach,
            patch.object(self.service, "resume_attachments") as resume,
            patch.object(self.service, "recover_logs") as recover,
            patch.object(self.service, "revise_deployment") as revise,
            patch.object(self.service, "continue_deployment") as continuing,
            patch.object(self.service, "deploy") as deploy,
            patch.object(self.runner, "mutate", side_effect=AssertionError("No native dispatch from UI")) as mutation,
            patch("usb_array_manager.ui.main_window.DeploymentDialog") as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            dialog.return_value.confirmation.side_effect = lambda: DeploymentConfirmation(
                dialog.call_args.args[0], dialog.call_args.args[0].phrase)
            self.page.finalization_button.click()
            self.window._review_storage_finalization()
            self.ui.finish()
            reviewed.assert_called_once()
            finalized.assert_called_once()
            for other in (revision_review, reattach, resume, recover, revise, continuing, deploy, mutation):
                other.assert_not_called()
        self.assertEqual(len(worker_threads), 2)
        self.assertTrue(all(thread != ui_thread for thread in worker_threads))
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertIn("COMPLETE", self.page.summary.text())
        self.assertIn("FINAL_VERIFIED", self.page.summary.text())
        self.assertFalse(self.page.finalization_button.isEnabled())
        self.assertTrue(self.window._operation_feedback.outcome[0])
        self.assertFalse(self.window._operation_feedback.active)

    def test_other_global_worker_blocks_review_dispatch(self):
        with (
            patch.object(self.service, "review_finalization", create=True) as review,
            patch.object(self.service, "finalize_deployment", create=True) as finalize,
            patch.object(self.window, "_host_thread", object()),
            patch("usb_array_manager.ui.main_window.ProductionWorker") as worker,
        ):
            self.window._review_storage_finalization()
            worker.assert_not_called()
            review.assert_not_called()
            finalize.assert_not_called()

    def test_record_refresh_does_not_dispatch_and_untrusted_source_revokes_button(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        with (
            patch.object(self.service, "review_finalization", create=True) as review,
            patch.object(self.service, "finalize_deployment", create=True) as finalize,
        ):
            self.window._refresh_recorded_deployment()
            self.assertTrue(self.page.finalization_button.isEnabled())
            for stage in ("GPT initialization", "new partition", "NTFS format", "read/write verification"):
                self.assertIn(stage, self.page.progress.text())
            self.source.side_effect = ValueError("Untrusted mirror source receipt")
            self.window._refresh_recorded_deployment()
            self.assertFalse(self.page.finalization_button.isEnabled())
            self.assertIn("Untrusted mirror source", self.page.finalization_button.toolTip())
            review.assert_not_called()
            finalize.assert_not_called()
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)
