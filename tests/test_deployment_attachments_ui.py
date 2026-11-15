import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QDialog

import test_deployment_attachments as recovery
import test_storage_deployment_ui as deployment_ui
from usb_array_manager.services.deployment_attachments import AttachmentConfirmation
from usb_array_manager.ui.storage_deployment import AttachmentDialog


class AttachmentRecoveryUiTests(unittest.TestCase):
    def setUp(self):
        self.ui = deployment_ui.DeploymentUiTests()
        self.ui.setUp()
        self.addCleanup(self.ui.doCleanups)
        self.fixture = recovery.AttachmentRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service, self.runner = self.fixture.service, self.fixture.runner
        domain = self.fixture.fixture.fixture.fixture.domain
        self.window = self.ui.window
        self.window._slot_store = domain.slots
        self.window._preparation_service = domain.preparation
        self.window._production_service = domain.service
        self.window._vhdx_backend = domain.backend
        self.window._raid_backends[domain.backend.name] = domain.backend
        self.window._saved_raid10_plan = domain.plan
        self.window._deployment_service = self.service
        self.window._show_devices(domain.devices)
        self.page = self.window._backend_tab.storage_deployment
        self.window._deployment_completed("inspect", dict(status="RECOVERY REQUIRED",
            recorded=self.service.store.load()["deployment"], live=dict(pool_candidates=[]), blockers=[]))
        self.window._set_storage_controls_busy(False)

    def test_attachment_dialog_scope_phrase_and_cancel_are_separate_from_deployment(self):
        self.assertTrue(self.page.reattach_button.isEnabled())
        self.assertFalse(self.page.revision_button.isEnabled())
        review = self.service.review_reattachment()
        dialog = AttachmentDialog(review, self.window)
        self.addCleanup(dialog.close)
        dialog.phrase.setText(review.phrase)
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        self.assertTrue(dialog.execute.isEnabled())
        dialog.phrase.setText("REVISE STORAGE MIRROR")
        self.assertFalse(dialog.execute.isEnabled())
        calls = list(self.runner.mutations)
        with patch("usb_array_manager.ui.main_window.AttachmentDialog") as confirm:
            confirm.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.reattach_button.click()
            self.ui.finish()
        self.assertEqual(self.runner.mutations, calls)

    def test_gui_reattaches_once_without_automatically_creating_or_formatting(self):
        calls = list(self.runner.mutations)
        state = self.service.store.path.read_bytes()
        with patch("usb_array_manager.ui.main_window.AttachmentDialog") as dialog:
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            def confirmation():
                review = dialog.call_args.args[0]
                return AttachmentConfirmation(review, review.phrase)
            dialog.return_value.confirmation.side_effect = confirmation
            self.page.reattach_button.click()
            self.window._review_deployment_reattachment()
            self.ui.finish()
        self.assertEqual(self.runner.mutations[len(calls):], [f"ATTACH_SLOT_{i}" for i in range(1, 5)])
        self.assertEqual(self.service.store.path.read_bytes(), state)
        self.assertFalse(self.page.pool_missing)
        self.assertFalse(self.page.reattach_button.isEnabled())
        self.assertTrue(self.page.revision_button.isEnabled())
        self.assertIn("Review the 48 GiB plan separately", self.page.progress.text())
