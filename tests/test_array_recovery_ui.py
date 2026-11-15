import json
import unittest
import threading
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QDialogButtonBox
from usb_array_manager.services.array_recovery import RecoveryReview
from usb_array_manager.ui.array_recovery import RecoveryPage, RecoveryDialog
import test_storage_deployment_ui as deployment_ui
from PySide6.QtWidgets import QDialog


class RecoveryUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_no_hidden_confirmation_and_cancel_is_default(self):
        review=RecoveryReview(json.dumps(dict(deployment_id='abcd1234',identities=dict(pool_id='p',mirror_id='m',volume_id='v'),slots={})))
        dialog=RecoveryDialog(review)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertFalse(dialog.execute.isEnabled())
        self.assertTrue(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).isDefault())
        dialog.phrase.setText(review.phrase)
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        self.assertTrue(dialog.execute.isEnabled())
        dialog.confirmation().check()
        dialog.phrase.setText('YES')
        self.assertFalse(dialog.execute.isEnabled())

    def test_recovery_gates_and_status_are_clear(self):
        page=RecoveryPage(); self.addCleanup(page.close)
        self.assertFalse(page.review_button.isEnabled())
        page.set_result(dict(status='READY TO REATTACH',slots={},blockers=[],live=None))
        self.assertTrue(page.review_button.isEnabled())
        page.set_busy(True)
        self.assertFalse(page.review_button.isEnabled())
        self.assertFalse(page.inspect_button.isEnabled())
        self.assertFalse(page.disconnect_button.isEnabled())
        page.set_result(dict(status='RECOVERED',slots={},blockers=[],live=dict(
            pool=dict(health='Healthy'),mirror=dict(health='Healthy'),volume=dict(filesystem='NTFS',health='Healthy',letter='Q'))))
        self.assertIn('Q:',page.summary.text())
        self.assertFalse(page.review_button.isEnabled())
        page.set_result(dict(status='RECOVERED',slots={},blockers=[],live=None,disconnect=dict(executable=False)))
        self.assertIn('keep all USB members connected',page.summary.text())

    def test_continuation_has_separate_phrase_and_busy_gate(self):
        review=RecoveryReview(json.dumps(dict(deployment_id='abcd1234',identities=dict(pool_id='p',mirror_id='m',volume_id='v'),
            slots={},continuation=dict(preserved={'1':{},'2':{},'3':{}},remaining=['4']))))
        dialog=RecoveryDialog(review);self.addCleanup(dialog.close)
        self.assertIn('CONTINUE EXISTING ARRAY',review.phrase)
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertIn('Windows may resume',dialog.acknowledge.text())
        dialog.acknowledge.setChecked(True);dialog.phrase.setText('RECOVER EXISTING ARRAY ABCD1234')
        self.assertFalse(dialog.execute.isEnabled())
        page=RecoveryPage();self.addCleanup(page.close)
        page.set_result(dict(status='RECOVERY REQUIRED',slots={},live=None,blockers=['history retained'],
                             continuation_ready=True,continuation_remaining=['4']))
        self.assertTrue(page.continue_button.isEnabled())
        page.set_busy(True);self.assertFalse(page.continue_button.isEnabled())


class RecoveryWorkerUiTests(unittest.TestCase):
    def setUp(self):
        self.fixture=deployment_ui.DeploymentUiTests(); self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.window=self.fixture.window
        self.service=Mock()
        self.service.inspect.return_value=dict(status='READY TO REATTACH',slots={},blockers=[],live=None)
        self.review=RecoveryReview(json.dumps(dict(deployment_id='abcd1234',identities=dict(pool_id='p',mirror_id='m',volume_id='v'),slots={})))
        self.service.review.return_value=self.review
        self.window._array_recovery_service=self.service

    def test_explicit_inspection_and_cancel_or_duplicate_never_mutates(self):
        page=self.window._backend_tab.array_recovery
        self.window._backend_tab.workflow_tabs.setCurrentWidget(page)
        self.service.inspect.assert_not_called()
        page.inspect_button.click()
        self.window._start_array_recovery('inspect')
        self.fixture.finish()
        self.service.inspect.assert_called_once()
        with patch('usb_array_manager.ui.array_recovery.RecoveryDialog') as dialog:
            dialog.return_value.exec.return_value=QDialog.DialogCode.Rejected
            page.review_button.click()
            self.fixture.finish()
        self.service.review.assert_called_once()
        self.service.recover.assert_not_called()

    def test_confirmed_continuation_dispatches_only_specialized_service(self):
        page=self.window._backend_tab.array_recovery
        self.window._backend_tab.workflow_tabs.setCurrentWidget(page)
        review=RecoveryReview(json.dumps(dict(deployment_id='abcd1234',identities=dict(pool_id='p',mirror_id='m',volume_id='v'),
            slots={},continuation=dict(preserved={'1':{},'2':{},'3':{}},remaining=['4']))))
        self.service.review_continuation.return_value=review
        self.service.continue_recovery.return_value=dict(status='RECOVERED',result=dict(status='RECOVERED',slots={},blockers=[],live=None))
        page.set_result(dict(status='RECOVERY REQUIRED',slots={},live=None,blockers=[],continuation_ready=True,continuation_remaining=['4']))
        from usb_array_manager.services.array_recovery import RecoveryConfirmation
        with patch('usb_array_manager.ui.array_recovery.RecoveryDialog') as dialog:
            dialog.return_value.exec.return_value=QDialog.DialogCode.Accepted
            dialog.return_value.confirmation.return_value=RecoveryConfirmation(review,review.phrase)
            page.continue_button.click()
            self.fixture.finish()
        self.service.review_continuation.assert_called_once()
        self.service.continue_recovery.assert_called_once()
        self.service.recover.assert_not_called()

    def switch_tabs_rapidly(self, count=20):
        tabs=self.window._backend_tab.workflow_tabs
        page=self.window._backend_tab.array_recovery
        for _ in range(count):
            self.window._tabs.setCurrentIndex(0)
            self.window._tabs.setCurrentWidget(self.window._backend_tab)
            tabs.setCurrentIndex(0)
            tabs.setCurrentWidget(page)
            self.fixture.fixture.app.processEvents()

    def test_rapid_tab_switches_do_not_dispatch_jobs_before_or_after_a_result(self):
        self.switch_tabs_rapidly()
        self.service.inspect.assert_not_called()
        self.window._backend_tab.array_recovery.inspect_button.click()
        self.fixture.finish()
        self.service.inspect.assert_called_once()
        self.assertIn('Last inspection:',self.window._backend_tab.array_recovery.summary.text())
        self.switch_tabs_rapidly()
        self.service.inspect.assert_called_once()
        self.assertFalse(self.window._storage_job_active())
        self.service.recover.assert_not_called()

    def test_navigation_while_inspecting_does_not_queue_a_followup_inspection(self):
        release=threading.Event()
        result=self.service.inspect.return_value
        def inspect(log):
            if not release.wait(10):raise AssertionError('Test did not release inspection')
            return result
        self.service.inspect.side_effect=inspect
        page=self.window._backend_tab.array_recovery
        self.window._backend_tab.workflow_tabs.setCurrentWidget(page)
        try:
            page.inspect_button.click()
            self.switch_tabs_rapidly()
            self.window._start_array_recovery('inspect')
        finally:
            release.set()
        self.fixture.finish()
        self.service.inspect.assert_called_once()
        self.switch_tabs_rapidly()
        self.service.inspect.assert_called_once()
        self.service.recover.assert_not_called()
