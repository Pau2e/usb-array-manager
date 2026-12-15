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
        page.set_result(dict(status='RECOVERY REQUIRED',slots={},blockers=['volume needs review'],
            live=dict(pool=dict(health='Healthy'),mirror=dict(health='Healthy'),
                      volume=dict(filesystem='NTFS',health='Warning',operational=['Scan Needed'],letter=''))))
        self.assertIn('Scan Needed',page.summary.text())
        self.assertIn('Drive-letter restoration is blocked until volume health is verified',page.summary.text())
        self.assertFalse(page.access_button.isEnabled())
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

    def test_restart_reattachment_requires_its_own_review_and_phrase(self):
        review = RecoveryReview(json.dumps(dict(deployment_id='abcd1234', slots={},
            identities=dict(pool_id='p', mirror_id='m', volume_id='v'), continuation=dict(after_reboot=True),
            backend_plan=dict(geometry=dict(resiliency='Simple')))))
        dialog = RecoveryDialog(review)
        self.addCleanup(dialog.close)
        dialog.phrase.setText(review.phrase)
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        self.assertTrue(dialog.execute.isEnabled())
        dialog.phrase.setText('CONTINUE EXISTING ARRAY ABCD1234')
        self.assertFalse(dialog.execute.isEnabled())
        page = RecoveryPage()
        self.addCleanup(page.close)
        page.set_result(dict(status='RECOVERY REQUIRED', continuation_ready=True, reattach_after_reboot=True))
        self.assertIn('after reboot', page.continue_button.text())
        self.assertTrue(page.continue_button.isEnabled())
        page.set_busy(True)
        self.assertFalse(page.continue_button.isEnabled())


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

    def test_pc_reconciliation_has_separate_confirmation_then_one_access_inspection(self):
        page = self.window._backend_tab.array_recovery
        review = RecoveryReview(json.dumps(dict(
            deployment_id='abcd1234', identities=dict(pool_id='p', mirror_id='d', volume_id='v'),
            slots={}, attachment_reconciliation=dict(operation_id='stopped-attach'), live=dict(volume=dict(letter='')),
            backend_plan=dict(size=96 * 1024**3, geometry=dict(
                provisioning='Fixed', resiliency='Simple', columns=4, copies=1)))))
        page.set_result(dict(status='RECOVERY REQUIRED', attachment_reconciliation_ready=True))
        self.assertTrue(page.reconciliation_button.isEnabled())
        self.assertFalse(page.access_button.isEnabled())
        self.service.review_attachment_reconciliation.return_value = review
        self.service.reconcile_attachments.return_value = dict(status='RECONCILED')
        self.service.inspect.return_value = dict(status='ACCESS REQUIRED', access_ready=True,
                                                volume_access=dict(target_letter='M'))

        def approve(dialog):
            self.assertFalse(dialog.acknowledge.isChecked())
            dialog.phrase.setText(review.phrase)
            self.assertFalse(dialog.execute.isEnabled())
            dialog.acknowledge.setChecked(True)
            self.assertTrue(dialog.execute.isEnabled())
            return QDialog.DialogCode.Accepted

        with patch.object(RecoveryDialog, 'exec', approve):
            page.reconciliation_button.click()
            self.fixture.finish()
        self.service.review_attachment_reconciliation.assert_called_once()
        self.service.reconcile_attachments.assert_called_once()
        self.service.inspect.assert_called_once()
        self.assertFalse(page.reconciliation_button.isEnabled())
        self.assertTrue(page.access_button.isEnabled())
        self.assertIn('RECONCILED', page.outcome.text())
        self.service.restore_access.assert_not_called()
        self.service.recover.assert_not_called()
        self.switch_tabs_rapidly()
        self.service.inspect.assert_called_once()

    def test_completed_log_replay_rechecks_once_and_enables_attachment_without_manual_inspect(self):
        page=self.window._backend_tab.array_recovery
        self.service.recover_logs.return_value=dict(status='LOGS RECOVERED')
        notifications=[];feedback=self.window._operation_feedback;finish=feedback.finish
        def capture():
            if feedback.active and feedback.notify:notifications.append(feedback.outcome)
            return finish()
        with patch.object(feedback,'finish',side_effect=capture):
            self.window._start_deployment_worker('recovery_execute',self.service.recover_logs)
            self.fixture.finish()
        self.service.recover_logs.assert_called_once()
        self.service.inspect.assert_called_once()
        self.assertTrue(page.review_button.isEnabled())
        self.assertIn('LOGS RECOVERED',page.outcome.text())
        self.assertEqual(len(notifications),1)
        self.assertIn('Review reattaching',notifications[0][1])
        self.service.recover.assert_not_called();self.service.review.assert_not_called()
        self.switch_tabs_rapidly();self.service.inspect.assert_called_once()

    def test_stopped_attachment_rechecks_once_preserves_error_and_enables_only_continuation(self):
        page=self.window._backend_tab.array_recovery
        self.service.recover.side_effect=RuntimeError('Topology or storage jobs block recovery attachment.')
        self.service.inspect.return_value=dict(status='RECOVERY REQUIRED',slots={},live=None,blockers=['pending'],
            continuation_ready=True,continuation_remaining=['4'])
        self.window._start_deployment_worker('recovery_execute',self.service.recover)
        self.fixture.finish()
        self.service.recover.assert_called_once();self.service.inspect.assert_called_once()
        self.assertTrue(page.continue_button.isEnabled())
        self.assertFalse(page.review_button.isEnabled());self.assertFalse(page.access_button.isEnabled())
        self.assertIn('Topology or storage jobs',page.outcome.text())
        self.service.continue_recovery.assert_not_called();self.service.review_continuation.assert_not_called()
        self.switch_tabs_rapidly();self.service.inspect.assert_called_once()

    def test_missing_letter_rechecks_once_and_offers_access_without_an_extra_click(self):
        page=self.window._backend_tab.array_recovery
        self.service.continue_recovery.side_effect=RuntimeError('Existing volume is healthy but has no drive letter; review restoring access.')
        self.service.inspect.return_value=dict(status='RECOVERY REQUIRED',slots={},blockers=['pending'],
            live=dict(volume=dict(filesystem='NTFS',health='Healthy',letter='')),
            access_ready=True,volume_access=dict(target_letter='M'))
        self.window._start_deployment_worker('recovery_execute',self.service.continue_recovery)
        self.fixture.finish()
        self.service.inspect.assert_called_once()
        self.assertTrue(page.access_button.isEnabled());self.assertFalse(page.continue_button.isEnabled())
        self.assertIn('no drive letter',page.outcome.text())
        self.service.restore_access.assert_not_called();self.service.review_access.assert_not_called()

    def test_failed_followup_does_not_loop_or_leave_stale_action_buttons_enabled(self):
        page=self.window._backend_tab.array_recovery
        page.set_result(dict(status='READY TO REATTACH',slots={},blockers=[],live=None))
        self.service.recover.return_value=dict(status='RECOVERED',result=dict(status='RECOVERED'))
        self.service.inspect.side_effect=OSError('Observation unavailable')
        self.window._start_deployment_worker('recovery_execute',self.service.recover)
        self.fixture.finish()
        self.service.inspect.assert_called_once();self.service.recover.assert_called_once()
        self.assertTrue(page.inspect_button.isEnabled())
        self.assertFalse(page.review_button.isEnabled());self.assertFalse(page.continue_button.isEnabled())
        self.assertFalse(page.access_button.isEnabled());self.assertFalse(page.log_button.isEnabled())
        self.assertIn('Automatic status check failed',page.outcome.text())
        self.switch_tabs_rapidly();self.service.inspect.assert_called_once()

    def test_followup_busy_gate_and_navigation_do_not_queue_or_dispatch_more_work(self):
        import time
        page=self.window._backend_tab.array_recovery;started=threading.Event();release=threading.Event()
        def inspect(log):
            started.set()
            if not release.wait(10):raise AssertionError('Read-only refresh was not released')
            return dict(status='RECOVERED',slots={},blockers=[],live=None)
        self.service.inspect.side_effect=inspect
        self.service.recover.return_value=dict(status='RECOVERED')
        try:
            self.window._start_deployment_worker('recovery_execute',self.service.recover)
            deadline=time.monotonic()+10
            while not started.is_set() and time.monotonic()<deadline:
                self.fixture.fixture.app.processEvents();time.sleep(.001)
            self.assertTrue(started.is_set())
            self.assertFalse(page.inspect_button.isEnabled());self.assertFalse(page.review_button.isEnabled())
            self.assertFalse(page.activity.isHidden())
            self.switch_tabs_rapidly();self.window._start_array_recovery('inspect')
            self.service.inspect.assert_called_once()
        finally:release.set()
        self.fixture.finish();self.assertTrue(page.activity.isHidden())
        self.assertIn('RECOVERED',page.summary.text())
        self.service.recover.assert_called_once();self.service.continue_recovery.assert_not_called()

    def test_foreground_inventory_disables_inspect_until_it_can_really_start(self):
        from usb_array_manager.ui.main_window import MainWindow
        page=self.window._backend_tab.array_recovery
        with patch('usb_array_manager.ui.main_window.DeviceScanThread'), patch.object(self.window,'_maybe_inspect_production'):
            MainWindow.refresh_devices(self.window)
            self.assertFalse(page.inspect_button.isEnabled())
            self.assertFalse(page.disconnect_button.isEnabled())
            self.assertIn('device inventory',page.activity.text())
            page.inspect_button.click();self.window._start_array_recovery('inspect')
            self.service.inspect.assert_not_called()
            self.window._scan_finished()
        self.assertTrue(page.inspect_button.isEnabled())
        self.assertTrue(page.activity.isHidden())
        self.service.inspect.assert_not_called()
        page.inspect_button.click();self.fixture.finish()
        self.service.inspect.assert_called_once()

    def test_closing_after_execution_does_not_start_a_followup_worker(self):
        self.service.recover.return_value=dict(status='RECOVERED')
        self.window._start_deployment_worker('recovery_execute',self.service.recover)
        self.window._closing=True
        self.fixture.finish()
        self.service.recover.assert_called_once();self.service.inspect.assert_not_called()

    def test_real_service_flow_advances_from_one_inspect_through_separate_confirmations(self):
        import test_array_recovery as recovery
        from test_recovery_continuation import job,validate_attach_jobs
        from usb_array_manager.services.array_recovery import RecoveryConfirmation
        from usb_array_manager.services.storage_deployment import verify_observation
        base=recovery.ArrayRecoveryTests();base.setUp();self.addCleanup(base.doCleanups)
        domain=base.fixture.domain;runner=base.runner;service=base.service
        self.window._slot_store=domain.slots
        self.window._preparation_service=domain.preparation
        self.window._production_service=domain.service
        self.window._deployment_service=base.fixture.service
        self.window._array_recovery_service=service
        base.detached()
        runner.no_storage_jobs=lambda:len(runner.native.attached)!=3
        runner.recovery_attach_jobs=lambda p,i:(dict(mode='QUIET',jobs=[]) if runner.no_storage_jobs()
                                               else validate_attach_jobs([job(p,i)],p,i))
        letter=base.d['observed']['volume']['letter']
        runner.change=lambda o:dict(o,volume=dict(o['volume'],letter=''))
        def access(adapter,plan,deployment,*,live=None):
            live=runner.snapshot(plan,deployment) if live is None else live
            verify_observation(plan,deployment,live,'FINAL_VERIFIED',require_drive_letter=False)
            current=live['volume']['letter']
            return dict(preferred_letter=letter,current_letter=current,target_letter=current or letter,
                        letter_occupant=[],available=True,live=live)
        def restore(adapter,plan,deployment,target):
            runner.mutations.append('RESTORE_LETTER_'+target)
            runner.change=lambda o:dict(o,volume=dict(o['volume'],letter=target))
            return dict(changed=True)
        page=self.window._backend_tab.array_recovery
        self.window._backend_tab.workflow_tabs.setCurrentWidget(page)
        with (
            patch('usb_array_manager.services.recovery_volume_access.access_snapshot',side_effect=access),
            patch('usb_array_manager.services.recovery_volume_access.restore_letter',side_effect=restore),
            patch('usb_array_manager.services.array_recovery.time.sleep'),
            patch('usb_array_manager.ui.array_recovery.RecoveryDialog') as dialog,
        ):
            dialog.return_value.exec.return_value=QDialog.DialogCode.Accepted
            def confirm():
                review=dialog.call_args.args[0]
                return RecoveryConfirmation(review,review.phrase)
            dialog.return_value.confirmation.side_effect=confirm
            page.inspect_button.click();self.fixture.finish()
            self.assertTrue(page.review_button.isEnabled())
            self.assertEqual(runner.mutations,base.original_mutations)
            page.review_button.click();self.fixture.finish()
            self.assertEqual(runner.mutations[len(base.original_mutations):],['ATTACH_SLOT_1','ATTACH_SLOT_2','ATTACH_SLOT_3'])
            self.assertTrue(page.continue_button.isEnabled());self.assertFalse(page.access_button.isEnabled())
            page.continue_button.click();self.fixture.finish()
            self.assertTrue(page.access_button.isEnabled());self.assertFalse(page.continue_button.isEnabled())
            self.assertIn('no drive letter',page.outcome.text())
            page.access_button.click();self.fixture.finish()
        self.assertIn('Last inspection: RECOVERED',page.summary.text())
        self.assertIn(letter+':',page.summary.text())
        self.assertFalse(page.review_button.isEnabled());self.assertFalse(page.access_button.isEnabled())
        self.assertEqual(dialog.return_value.exec.call_count,3)
        self.assertEqual(runner.mutations[len(base.original_mutations):],
                         ['ATTACH_SLOT_1','ATTACH_SLOT_2','ATTACH_SLOT_3','ATTACH_SLOT_4','RESTORE_LETTER_'+letter])
        self.assertEqual(base.fixture.journal.summary()['status'],'CLEAR')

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
        self.assertIn('Review reattaching',self.window._operation_feedback.outcome[1])
        with patch('usb_array_manager.ui.array_recovery.RecoveryDialog') as dialog:
            dialog.return_value.exec.return_value=QDialog.DialogCode.Rejected
            page.review_button.click()
            self.fixture.finish()
        self.service.review.assert_called_once()
        self.service.recover.assert_not_called()
        self.service.inspect.assert_called_once()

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
        self.service.inspect.assert_called_once()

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
        self.service.inspect.assert_not_called()

    def test_standalone_access_required_uses_its_own_confirmation_without_attachment(self):
        from usb_array_manager.services.array_recovery import RecoveryConfirmation
        page=self.enable_access()
        payload=self.access_review().payload
        payload['status']='ACCESS REQUIRED'
        payload['completion']=dict(access_only=True,pending_operation_ids=[])
        review=RecoveryReview(json.dumps(payload))
        self.service.review_access.return_value=review
        self.service.restore_access.return_value=dict(status='RECOVERED')
        self.service.inspect.return_value=dict(status='RECOVERED',slots={},blockers=[],
            live=dict(volume=dict(filesystem='NTFS',health='Healthy',letter='M')))
        page.set_result(dict(status='ACCESS REQUIRED',slots={},live=None,blockers=[],
                             access_ready=True,volume_access=dict(target_letter='M')))
        self.assertTrue(page.access_button.isEnabled());self.assertFalse(page.review_button.isEnabled())
        with patch('usb_array_manager.ui.array_recovery.RecoveryDialog') as dialog:
            dialog.return_value.exec.return_value=QDialog.DialogCode.Accepted
            dialog.return_value.confirmation.return_value=RecoveryConfirmation(review,review.phrase)
            page.access_button.click();self.fixture.finish()
        self.service.restore_access.assert_called_once()
        self.assertEqual(review.phrase,'RESTORE ARRAY ACCESS ABCD1234')
        self.assertIn('Last inspection: RECOVERED',page.summary.text())
        self.assertIn('M:',page.summary.text())
        self.service.recover.assert_not_called();self.service.continue_recovery.assert_not_called()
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
