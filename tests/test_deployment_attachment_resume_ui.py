"""Manual partial-attachment UI binding with fake review and execution results."""
import json
import threading
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel, QPlainTextEdit

import test_storage_deployment_ui as deployment_ui
from usb_array_manager.services.deployment_attachment_resume import AttachmentResumeConfirmation, AttachmentResumeReview
from usb_array_manager.services.deployment_attachments import AttachmentConfirmation
from usb_array_manager.ui.storage_deployment import AttachmentResumeDialog, DeploymentPage


class UiAttachmentResumeReview(AttachmentResumeReview):
    """Typed review evidence independent of native storage operations."""
    @property
    def phrase(self):
        return "CONTINUE OWNED ATTACHMENTS ABCD1234"

    def describe(self):
        return (
            "Old failed attachment attempt: failed-attachment-operation.\n"
            "Preserve verified attached prefix: slot 1, original X:\\owned-1.vhdx.\n"
            "Attach only remaining slots: 2, 3, 4.\n"
            "No pool/mirror creation, format, detach or delete. Review the 48 GiB plan separately."
        )


def ui_review():
    return UiAttachmentResumeReview(json.dumps(dict(
        kind="UI_TEST_ATTACHMENT_RESUME", verified_prefix=[1], remaining_slots=[2, 3, 4],
        backend_plan=dict(deployment_id="abcd1234-ui-test"),
    )))


class AttachmentResumeDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_distinct_confirmation_requires_unchecked_acknowledgement_and_exact_phrase(self):
        review = ui_review()
        dialog = AttachmentResumeDialog(review)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertFalse(dialog.execute.isEnabled())
        with self.assertRaises(ValueError):
            dialog.confirmation()
        self.assertIn("remaining", dialog.acknowledge.text())
        self.assertIn("preserve", dialog.acknowledge.text())
        details = dialog.findChild(QPlainTextEdit)
        self.assertTrue(details.isReadOnly())
        self.assertEqual(details.toPlainText(), review.describe())
        scope = " ".join(label.text() for label in dialog.findChildren(QLabel))
        for text in ("Preserve", "remaining", "pool", "mirror", "formatting", "detachment", "deletion"):
            self.assertIn(text, scope)
        buttons = dialog.findChild(QDialogButtonBox)
        self.assertTrue(buttons.button(QDialogButtonBox.StandardButton.Cancel).isDefault())
        self.assertFalse(dialog.execute.autoDefault())
        dialog.phrase.setText(review.phrase)
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        self.assertTrue(dialog.execute.isEnabled())
        confirmation = dialog.confirmation()
        self.assertIsInstance(confirmation, AttachmentResumeConfirmation)
        self.assertNotIsInstance(confirmation, AttachmentConfirmation)
        self.assertIs(confirmation.review, review)
        self.assertEqual(confirmation.phrase, review.phrase)
        for phrase in (review.phrase.lower(), review.phrase + " ", "REATTACH OWNED MEMBERS ABCD1234"):
            dialog.phrase.setText(phrase)
            self.assertFalse(dialog.execute.isEnabled())
            with self.assertRaises(ValueError):
                dialog.confirmation()
        dialog.reject()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)

    def test_resume_gate_requires_recorded_revisable_idle_and_trusted_evidence_but_not_missing_pool(self):
        page = DeploymentPage()
        self.addCleanup(page.close)
        record = dict(status="RECOVERY REQUIRED", stage="POOL_CREATED", pending_stage="MIRROR_CREATED",
                      continued_from={"operation_id": "original"}, identities={"pool_id": "pool"},
                      authorized={"geometry": dict(resiliency="Mirror", copies=2, columns=2, provisioning="Fixed")})
        page.set_result(dict(status="RECOVERY REQUIRED", recorded=record, live={"pool_candidates": []}))
        self.assertTrue(page.attachment_resume_button.isEnabled())
        self.assertTrue(page.pool_missing)
        page.set_result(dict(status="RECOVERY REQUIRED", recorded=record,
                             live={"pool_candidates": [{"id": "pool"}]}))
        self.assertFalse(page.pool_missing)
        self.assertTrue(page.attachment_resume_button.isEnabled())
        page.set_busy(True)
        self.assertFalse(page.attachment_resume_button.isEnabled())
        page.set_busy(False)
        self.assertTrue(page.attachment_resume_button.isEnabled())
        page.continuation_blocker = "Untrusted source evidence"
        page.set_busy(False)
        self.assertFalse(page.attachment_resume_button.isEnabled())
        page.continuation_blocker = ""
        page.revisionable = False
        page.set_busy(False)
        self.assertFalse(page.attachment_resume_button.isEnabled())
        page.set_result(dict(status="NOT DEPLOYED", recorded=None, live=None))
        self.assertFalse(page.attachment_resume_button.isEnabled())


class AttachmentResumeWorkerUiTests(unittest.TestCase):
    def setUp(self):
        self.ui = deployment_ui.DeploymentUiTests()
        self.ui.setUp()
        self.addCleanup(self.ui.doCleanups)
        self.ui.prepare_failed_size_revision()
        self.window, self.page = self.ui.window, self.ui.page
        self.service, self.runner = self.ui.service, self.ui.runner
        self.review = ui_review()
        self.record = self.service.store.load()["deployment"]
        self.window._deployment_completed("inspect", dict(
            status="RECOVERY REQUIRED", recorded=self.record,
            live={"pool_candidates": []}, blockers=["Recorded pool not discovered"]))
        self.window._set_storage_controls_busy(False)

    def test_cancel_runs_only_manual_review_and_preserves_storage_and_state(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        with (
            patch.object(self.service, "review_attachment_resume", return_value=self.review) as review,
            patch.object(self.service, "resume_attachments") as resume,
            patch("usb_array_manager.ui.main_window.AttachmentResumeDialog") as dialog,
            patch("usb_array_manager.ui.main_window.AttachmentDialog") as first_attachment_dialog,
            patch("usb_array_manager.ui.main_window.DeploymentDialog") as deployment_dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.attachment_resume_button.click()
            self.ui.finish()
            review.assert_called_once()
            resume.assert_not_called()
            first_attachment_dialog.assert_not_called()
            deployment_dialog.assert_not_called()
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertTrue(self.page.pool_missing)
        self.assertIn("cancelled", self.page.progress.text())

    def test_confirmed_resume_runs_once_on_worker_and_requires_separate_mirror_review(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        ui_thread = threading.get_ident()
        worker_threads = []

        def review(log):
            worker_threads.append(threading.get_ident())
            log("Verified attached slot 1; detached remaining slots 2, 3, 4.")
            return self.review

        def resume(confirmation, log):
            worker_threads.append(threading.get_ident())
            self.assertIsInstance(confirmation, AttachmentResumeConfirmation)
            self.assertIs(confirmation.review, self.review)
            self.assertEqual(confirmation.phrase, self.review.phrase)
            return dict(status="ATTACHMENTS VERIFIED", observed=dict(pool=dict(
                id=self.record["identities"]["pool_id"], health="Healthy", operational=["OK"],
                virtual_ids=[], member_ids=[proof["physical_unique_id"]
                                           for proof in self.record["member_proof"].values()],
            )))

        with (
            patch.object(self.service, "review_attachment_resume", side_effect=review) as reviewed,
            patch.object(self.service, "resume_attachments", side_effect=resume) as resumed,
            patch.object(self.service, "reattach_members") as reattach,
            patch.object(self.service, "recover_logs") as recover,
            patch.object(self.service, "revise_deployment") as revise,
            patch.object(self.service, "continue_deployment") as continuing,
            patch.object(self.service, "deploy") as deploy,
            patch("usb_array_manager.ui.main_window.AttachmentResumeDialog") as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            dialog.return_value.confirmation.side_effect = lambda: AttachmentResumeConfirmation(
                dialog.call_args.args[0], dialog.call_args.args[0].phrase)
            self.page.attachment_resume_button.click()
            self.assertFalse(self.page.attachment_resume_button.isEnabled())
            self.window._review_deployment_attachment_resume()
            self.ui.finish()
            reviewed.assert_called_once()
            resumed.assert_called_once()
            for action in (reattach, recover, revise, continuing, deploy):
                action.assert_not_called()
        self.assertEqual(len(worker_threads), 2)
        self.assertTrue(all(thread != ui_thread for thread in worker_threads))
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertEqual(self.service.store.load()["deployment"]["status"], "RECOVERY REQUIRED")
        self.assertFalse(self.page.pool_missing)
        self.assertTrue(self.page.revision_button.isEnabled())
        self.assertIn("Review the 48 GiB plan separately", self.page.progress.text())
        self.assertIn('"attachment_recovery"', self.page.details.toPlainText())
        self.assertTrue(self.window._operation_feedback.outcome[0])
        self.assertFalse(self.window._operation_feedback.active)

    def test_record_only_refresh_does_not_review_or_resume_attachments(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        with (
            patch.object(self.service, "review_attachment_resume") as review,
            patch.object(self.service, "resume_attachments") as resume,
        ):
            self.window._refresh_recorded_deployment()
            review.assert_not_called()
            resume.assert_not_called()
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)

    def test_review_failure_preserves_missing_pool_and_requires_fresh_manual_review(self):
        state, calls = self.service.store.path.read_bytes(), list(self.runner.mutations)
        with (
            patch.object(self.service, "review_attachment_resume", side_effect=RuntimeError("No proven partial prefix")),
            patch.object(self.service, "resume_attachments") as resume,
            patch("usb_array_manager.ui.main_window.AttachmentResumeDialog") as dialog,
        ):
            self.page.attachment_resume_button.click()
            self.ui.finish()
            resume.assert_not_called()
            dialog.assert_not_called()
        self.assertEqual(self.runner.mutations, calls)
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertTrue(self.page.pool_missing)
        self.assertFalse(self.page.revision_button.isEnabled())
        self.assertIn("RECOVERY REQUIRED", self.page.summary.text())
        self.assertFalse(self.window._operation_feedback.outcome[0])
