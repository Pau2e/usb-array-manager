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

    def test_volume_access_requires_separate_confirmation_and_inspection_gate(self):
        review=RecoveryReview(json.dumps(dict(deployment_id='abcd1234',identities=dict(pool_id='p',mirror_id='m',volume_id='v'),
            slots={},completion=dict(pending_operation_ids=['old']),
            volume_access=dict(current_letter='',target_letter='M'))))
        dialog=RecoveryDialog(review);self.addCleanup(dialog.close)
        self.assertEqual(review.phrase,'RESTORE ARRAY ACCESS ABCD1234')
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertFalse(dialog.execute.isEnabled())
        self.assertTrue(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).isDefault())
        dialog.acknowledge.setChecked(True)
        for old in ('RECOVER EXISTING ARRAY ABCD1234','CONTINUE EXISTING ARRAY ABCD1234'):
            dialog.phrase.setText(old)
            self.assertFalse(dialog.execute.isEnabled())
        dialog.phrase.setText(review.phrase)
        self.assertTrue(dialog.execute.isEnabled())
        dialog.confirmation().check()
        page=RecoveryPage();self.addCleanup(page.close)
        self.assertFalse(page.access_button.isEnabled())
        result=dict(status='RECOVERY REQUIRED',slots={},blockers=['history retained'],
                    live=dict(volume=dict(filesystem='NTFS',health='Healthy',letter='')),
                    access_ready=True,volume_access=dict(target_letter='M'))
        page.set_result(result)
        self.assertTrue(page.access_button.isEnabled())
        self.assertFalse(page.review_button.isEnabled())
        self.assertFalse(page.continue_button.isEnabled())
        self.assertIn('no drive letter',page.summary.text())
        self.assertIn('M:',page.summary.text())
        page.set_busy(True)
        self.assertFalse(page.access_button.isEnabled())
        page.set_busy(False)
        self.assertTrue(page.access_button.isEnabled())
        page.set_result(dict(status='RECOVERY REQUIRED',slots={},blockers=['unproven'],live=None))
        self.assertFalse(page.access_button.isEnabled())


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

    def test_log_copy_preparation_and_confirmation_dispatch_only_log_service(self):
        from usb_array_manager.services.array_log_recovery import ArrayLogReview
        from usb_array_manager.services.deployment_log_recovery import LogRecoveryConfirmation
        page=self.window._backend_tab.array_recovery
        self.window._backend_tab.workflow_tabs.setCurrentWidget(page)
        review=ArrayLogReview(json.dumps(dict(backend_plan=dict(deployment_id='abcd1234'))))
        self.service.review_logs.return_value=review
        self.service.recover_logs.return_value=dict(status='LOGS RECOVERED')
        page.set_result(dict(status='BLOCKED',slots={},live=None,blockers=[],log_recovery_ready=True))
        self.assertTrue(page.log_button.isEnabled())
        page.set_busy(True);self.assertFalse(page.log_button.isEnabled());page.set_busy(False)
        with patch('usb_array_manager.ui.main_window.LogRecoveryDialog') as dialog:
            dialog.return_value.exec.return_value=QDialog.DialogCode.Rejected
            page.log_button.click();self.fixture.finish()
        self.service.recover_logs.assert_not_called()
        with patch('usb_array_manager.ui.main_window.LogRecoveryDialog') as dialog:
            dialog.return_value.exec.return_value=QDialog.DialogCode.Accepted
            dialog.return_value.confirmation.return_value=LogRecoveryConfirmation(review,review.phrase)
            page.log_button.click();self.window._start_array_recovery('log_review');self.fixture.finish()
        self.service.recover_logs.assert_called_once()
        self.service.recover.assert_not_called();self.service.continue_recovery.assert_not_called()
        self.service.restore_access.assert_not_called()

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

    def access_review(self):
        return RecoveryReview(json.dumps(dict(deployment_id='abcd1234',identities=dict(pool_id='p',mirror_id='m',volume_id='v'),
            slots={},completion=dict(pending_operation_ids=['old']),
            volume_access=dict(current_letter='',target_letter='M'))))

    def enable_access(self):
        page=self.window._backend_tab.array_recovery
        self.window._backend_tab.workflow_tabs.setCurrentWidget(page)
        page.set_result(dict(status='RECOVERY REQUIRED',slots={},live=None,blockers=['retained history'],
                             access_ready=True,volume_access=dict(target_letter='M')))
        return page

    def test_confirmed_volume_access_uses_specialized_worker_once_without_reattachment(self):
        from usb_array_manager.services.array_recovery import RecoveryConfirmation
        page=self.enable_access()
        review=self.access_review()
        confirmation=RecoveryConfirmation(review,review.phrase)
        self.service.review_access.return_value=review
        self.service.restore_access.return_value=dict(status='RECOVERED',result=dict(status='RECOVERED',slots={},blockers=[],live=None))
        with patch('usb_array_manager.ui.array_recovery.RecoveryDialog') as dialog:
            dialog.return_value.exec.return_value=QDialog.DialogCode.Accepted
            dialog.return_value.confirmation.return_value=confirmation
            page.access_button.click()
            self.window._start_array_recovery('access_review')
            self.fixture.finish()
        self.service.review_access.assert_called_once()
        self.service.restore_access.assert_called_once()
        self.assertEqual(self.service.restore_access.call_args.args[0],confirmation)
        self.service.recover.assert_not_called()
        self.service.continue_recovery.assert_not_called()
        self.service.attach.assert_not_called()

    def test_cancelled_volume_access_review_does_not_dispatch_mutation(self):
        page=self.enable_access()
        self.service.review_access.return_value=self.access_review()
        with patch('usb_array_manager.ui.array_recovery.RecoveryDialog') as dialog:
            dialog.return_value.exec.return_value=QDialog.DialogCode.Rejected
            page.access_button.click()
            self.fixture.finish()
            dialog.return_value.confirmation.assert_not_called()
        self.service.review_access.assert_called_once()
        self.service.restore_access.assert_not_called()
        self.service.recover.assert_not_called()
        self.service.continue_recovery.assert_not_called()
        self.service.attach.assert_not_called()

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
