"""Existing-array layout changes require separate review and explicit consent."""

import copy
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox

import test_storage_deployment_ui as deployment_ui
from usb_array_manager.services.storage_deployment import DeploymentConfirmation
from usb_array_manager.services.storage_layout import layout_for_mode
from usb_array_manager.ui.storage_deployment import DeploymentPage
from usb_array_manager.ui.storage_mode_change import ModeChangeDialog, ModeChangeTargetDialog


def recorded(mode='Mirror'):
    return dict(status='COMPLETE', stage='FINAL_VERIFIED', pending_stage=None,
                authorized=dict(geometry=layout_for_mode(mode).geometry))


def review():
    return SimpleNamespace(phrase='Confirm', payload={'plan': 'immutable'},
                           describe=lambda: 'Existing volume: exact-volume-id\nMirror -> Simple\nAll existing files erased.')


class ModeChangePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.page = DeploymentPage()
        self.addCleanup(self.page.close)

    def result(self, mode='Mirror', status='COMPLETE', evidence=None, **extra):
        self.page.set_result(dict(status=status, recorded=evidence or recorded(mode), live=None, **extra))

    def test_fresh_array_cannot_offer_existing_array_change(self):
        self.assertFalse(self.page.mode_change_button.isEnabled())
        self.page.set_busy(False)
        self.assertFalse(self.page.mode_change_button.isEnabled())
        self.assertTrue(self.page.mode_selector.isEnabled())

    def test_complete_known_arrays_offer_separate_review_without_unlocking_selector(self):
        for mode in ('Mirror', 'Simple'):
            with self.subTest(mode=mode):
                self.result(mode)
                self.assertTrue(self.page.mode_change_button.isEnabled())
                self.assertFalse(self.page.mode_selector.isEnabled())
                self.assertEqual(self.page.selected_mode(), mode)
                self.assertIn('erases array', self.page.mode_change_button.text())
                self.assertIn('typing Confirm', self.page.mode_change_button.toolTip())
                self.assertIn('Use the separate change review', self.page.mode_description.text())

    def test_recorded_complete_can_request_readonly_review_before_live_proof(self):
        self.result(status='RECORDED COMPLETE — live inspection required')
        self.assertTrue(self.page.mode_change_button.isEnabled())
        self.assertFalse(self.page.mode_selector.isEnabled())

    def test_incomplete_unknown_pending_or_blocked_state_never_offers_change(self):
        cases = []
        for field, value in (('status', 'RECOVERY REQUIRED'), ('stage', 'MIRROR_CREATED'),
                             ('pending_stage', 'FORMAT_COMPLETED')):
            evidence = recorded()
            evidence[field] = value
            cases.append(dict(evidence=evidence))
        for geometry in (None, dict(resiliency='Simple', copies=True, columns=4, provisioning='Fixed')):
            evidence = recorded()
            evidence['authorized']['geometry'] = geometry
            cases.append(dict(evidence=evidence))
        cases += [dict(status='RECOVERY REQUIRED'), dict(blockers=['Ownership unproven'])]
        for case in cases:
            with self.subTest(case=case):
                self.result(**case)
                self.assertFalse(self.page.mode_change_button.isEnabled())
                self.assertFalse(self.page.mode_selector.isEnabled())

    def test_busy_missing_pool_and_shared_blocker_disable_change(self):
        self.result()
        self.page.set_busy(True)
        self.assertFalse(self.page.mode_change_button.isEnabled())
        self.page.set_busy(False)
        self.assertTrue(self.page.mode_change_button.isEnabled())
        self.page.pool_missing = True
        self.page.set_busy(False)
        self.assertFalse(self.page.mode_change_button.isEnabled())
        self.page.pool_missing = False
        self.page.continuation_blocker = 'Untrusted mutation state'
        self.page.set_busy(False)
        self.assertFalse(self.page.mode_change_button.isEnabled())

    def test_explicit_button_requests_review_once_and_busy_gate_stops_second_click(self):
        requests = []
        def request():
            requests.append('review')
            self.page.set_busy(True)
        self.page.mode_change_requested.connect(request)
        self.result()
        self.assertEqual(requests, [])
        self.page.mode_change_button.click()
        self.page.mode_change_button.click()
        self.assertEqual(requests, ['review'])
        self.assertFalse(self.page.mode_selector.isEnabled())


class ModeChangeDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_target_dialog_only_selects_other_exact_supported_mode(self):
        for mode, target in (('Mirror', 'Simple'), ('Simple', 'Mirror')):
            with self.subTest(mode=mode):
                dialog = ModeChangeTargetDialog(mode)
                self.addCleanup(dialog.close)
                self.assertEqual(dialog.target_mode(), target)
                self.assertEqual(dialog.mode_selector.count(), 1)
                self.assertIn('next step checks the exact existing array', dialog.description.text())
                self.assertTrue(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).isDefault())
                if target == 'Simple':
                    self.assertIn('no redundancy', dialog.description.text())

    def test_unknown_current_mode_never_defaults_to_supported_target(self):
        for mode in (None, 'RAID0', 'mirror', True):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                ModeChangeTargetDialog(mode)

    def test_target_cancel_does_not_confirm_or_dispatch(self):
        dialog = ModeChangeTargetDialog('Mirror')
        self.addCleanup(dialog.close)
        accepted = Mock()
        dialog.accepted.connect(accepted)
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        accepted.assert_not_called()

    def test_confirmation_is_exact_plan_readonly_and_starts_unchecked(self):
        expected = review()
        dialog = ModeChangeDialog(expected)
        self.addCleanup(dialog.close)
        self.assertIs(dialog.review, expected)
        self.assertEqual(dialog.description.toPlainText(), expected.describe())
        self.assertTrue(dialog.description.isReadOnly())
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertFalse(dialog.execute.isEnabled())
        self.assertTrue(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).isDefault())
        self.assertIn('erases existing files', dialog.windowTitle())
        with self.assertRaises(ValueError):
            dialog.confirmation()

    def test_literal_confirm_and_backup_acknowledgement_are_both_required(self):
        dialog = ModeChangeDialog(review())
        self.addCleanup(dialog.close)
        dialog.phrase.setText('Confirm')
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        for text in ('', 'confirm', 'CONFIRM', ' Confirm', 'Confirm ', 'Confirm\n'):
            with self.subTest(text=text):
                dialog.phrase.setText(text)
                self.assertFalse(dialog.execute.isEnabled())
                with self.assertRaises(ValueError):
                    dialog.confirmation()
        dialog.phrase.setText('Confirm')
        self.assertTrue(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(False)
        self.assertFalse(dialog.execute.isEnabled())

    def test_confirmation_passes_original_review_and_exact_literal_to_service(self):
        expected = review()
        dialog = ModeChangeDialog(expected)
        self.addCleanup(dialog.close)
        dialog.acknowledge.setChecked(True)
        dialog.phrase.setText('Confirm')
        factory = Mock(return_value='confirmed-plan')
        with patch.dict(sys.modules, {'usb_array_manager.services.storage_mode_change': SimpleNamespace(ModeChangeConfirmation=factory)}):
            self.assertEqual(dialog.confirmation(), 'confirmed-plan')
        factory.assert_called_once_with(expected, 'Confirm')

    def test_cancel_after_typing_authorizes_no_service_action(self):
        dialog = ModeChangeDialog(review())
        self.addCleanup(dialog.close)
        dialog.acknowledge.setChecked(True)
        dialog.phrase.setText('Confirm')
        factory = Mock()
        with patch.dict(sys.modules, {'usb_array_manager.services.storage_mode_change': SimpleNamespace(ModeChangeConfirmation=factory)}):
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        factory.assert_not_called()

    def test_unknown_confirmation_phrase_never_weakens_typed_boundary(self):
        altered = review()
        altered.phrase = 'confirm'
        with self.assertRaises(ValueError):
            ModeChangeDialog(altered)


class ModeChangeWorkerTests(unittest.TestCase):
    """Worker dispatch and one read-only follow-up use disposable domain state."""

    def setUp(self):
        self.ui = deployment_ui.DeploymentUiTests()
        self.ui.setUp()
        self.addCleanup(self.ui.doCleanups)
        self.window, self.page = self.ui.window, self.ui.page
        old_review = self.ui.service.review()
        self.old = self.ui.service.deploy(DeploymentConfirmation(old_review, old_review.phrase))
        self.window._refresh_recorded_deployment()
        self.window._set_storage_controls_busy(False)
        self.assertTrue(self.page.mode_change_button.isEnabled())
        self.mode_service = Mock()
        self.review = review()
        self.mode_service.review.return_value = self.review
        self.changed = copy.deepcopy(self.old)
        self.changed['authorized']['geometry'] = layout_for_mode('Simple').geometry
        self.changed['observed']['mirror'].update(resiliency='Simple', copies=1, columns=4)
        self.mode_service.change.return_value = self.changed
        self.window._mode_change_service = self.mode_service
        self.recovery = Mock()
        self.recovery.inspect.return_value = dict(status='RECOVERED', slots={}, blockers=[], live=dict(
            pool=dict(health='Healthy'), mirror=dict(resiliency='Simple', health='Healthy'),
            volume=dict(filesystem='NTFS', health='Healthy', letter='M')))
        self.window._array_recovery_service = self.recovery
        self.confirmation = SimpleNamespace(review=self.review, phrase='Confirm')
        self.state = self.ui.service.store.path.read_bytes()
        self.manifest = self.ui.domain.manifest.path.read_bytes()
        self.calls = list(self.ui.runner.mutations)

    def dialogs(self, *, target=True, confirm=False):
        chooser = self.enterContext(patch('usb_array_manager.ui.storage_mode_change.ModeChangeTargetDialog'))
        chooser.return_value.exec.return_value = QDialog.DialogCode.Accepted if target else QDialog.DialogCode.Rejected
        chooser.return_value.target_mode.return_value = 'Simple'
        dialog = self.enterContext(patch('usb_array_manager.ui.storage_mode_change.ModeChangeDialog'))
        dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted if confirm else QDialog.DialogCode.Rejected
        dialog.return_value.confirmation.return_value = self.confirmation
        return chooser, dialog

    def unchanged(self):
        self.assertEqual(self.ui.service.store.path.read_bytes(), self.state)
        self.assertEqual(self.ui.domain.manifest.path.read_bytes(), self.manifest)
        self.assertEqual(self.ui.runner.mutations, self.calls)

    def switch_tabs(self):
        for _ in range(3):
            for widget in (self.window._backend_tab.array_recovery, self.page):
                self.window._backend_tab.workflow_tabs.setCurrentWidget(widget)
                self.ui.fixture.app.processEvents()

    def test_target_cancel_keeps_array_and_starts_no_worker(self):
        chooser, dialog = self.dialogs(target=False)
        with patch('usb_array_manager.ui.main_window.ProductionWorker') as worker:
            self.page.mode_change_button.click()
        chooser.assert_called_once_with('Mirror', self.window)
        dialog.assert_not_called()
        worker.assert_not_called()
        self.mode_service.review.assert_not_called()
        self.mode_service.change.assert_not_called()
        self.recovery.inspect.assert_not_called()
        self.unchanged()

    def test_review_cancel_captures_target_and_never_executes_or_inspects(self):
        chooser, dialog = self.dialogs(confirm=False)
        self.page.mode_change_button.click()
        self.window._review_mode_change()
        self.ui.finish()
        chooser.assert_called_once()
        self.mode_service.review.assert_called_once()
        self.assertEqual(self.mode_service.review.call_args.kwargs, {'mode': 'Simple'})
        dialog.assert_called_once_with(self.review, self.window)
        self.mode_service.change.assert_not_called()
        self.recovery.inspect.assert_not_called()
        self.assertIn('cancelled', self.page.progress.text())
        self.assertFalse(self.page.mode_selector.isEnabled())
        self.unchanged()

    def test_confirmed_change_runs_once_on_worker_and_rechecks_readonly_once(self):
        self.dialogs(confirm=True)
        ui_thread, worker_threads = threading.get_ident(), []
        def reviewed(log, *, mode):
            worker_threads.append(threading.get_ident())
            self.assertEqual(mode, 'Simple')
            return self.review
        def changed(confirmation, log):
            worker_threads.append(threading.get_ident())
            self.assertIs(confirmation, self.confirmation)
            return self.changed
        self.mode_service.review.side_effect = reviewed
        self.mode_service.change.side_effect = changed
        self.page.mode_change_button.click()
        self.window._review_mode_change()
        self.ui.finish()
        self.mode_service.review.assert_called_once()
        self.mode_service.change.assert_called_once()
        self.recovery.inspect.assert_called_once()
        self.assertEqual(len(worker_threads), 2)
        self.assertTrue(all(identifier != ui_thread for identifier in worker_threads))
        self.assertEqual(self.page.selected_mode(), 'Simple')
        self.assertFalse(self.page.mode_selector.isEnabled())
        self.assertIn('Previous layout change result: COMPLETE', self.window._backend_tab.array_recovery.outcome.text())
        self.switch_tabs()
        self.recovery.inspect.assert_called_once()
        self.mode_service.change.assert_called_once()
        self.unchanged()

    def test_failed_change_rechecks_once_preserves_error_and_never_retries(self):
        self.dialogs(confirm=True)
        self.mode_service.change.side_effect = RuntimeError('Volume is busy; erasure not started')
        self.recovery.inspect.return_value = dict(status='RECOVERY REQUIRED', slots={}, blockers=['Review retained evidence'], live=None)
        self.page.mode_change_button.click()
        self.ui.finish()
        self.mode_service.change.assert_called_once()
        self.recovery.inspect.assert_called_once()
        self.assertIn('Volume is busy', self.window._backend_tab.array_recovery.outcome.text())
        self.assertFalse(self.page.mode_change_button.isEnabled())
        self.switch_tabs()
        self.recovery.inspect.assert_called_once()
        self.mode_service.change.assert_called_once()
        self.unchanged()

    def test_failed_automatic_check_stops_without_loop_and_keeps_original_result(self):
        self.dialogs(confirm=True)
        self.recovery.inspect.side_effect = RuntimeError('Read-only observation unavailable')
        self.page.mode_change_button.click()
        self.ui.finish()
        self.mode_service.change.assert_called_once()
        self.recovery.inspect.assert_called_once()
        outcome = self.window._backend_tab.array_recovery.outcome.text()
        self.assertIn('Previous layout change result: COMPLETE', outcome)
        self.assertIn('Automatic status check failed', outcome)
        self.switch_tabs()
        self.recovery.inspect.assert_called_once()
        self.unchanged()

    def test_other_storage_worker_scan_and_closing_block_target_dialog(self):
        for attribute, value in (('_host_thread', object()), ('_scan_thread', object()), ('_closing', True)):
            with self.subTest(attribute=attribute), patch.object(self.window, attribute, value):
                with patch('usb_array_manager.ui.storage_mode_change.ModeChangeTargetDialog') as chooser:
                    self.window._review_mode_change()
                    chooser.assert_not_called()
        self.mode_service.review.assert_not_called()
        self.mode_service.change.assert_not_called()
        self.unchanged()

    def test_record_refresh_and_tab_changes_never_start_mode_change(self):
        self.window._refresh_recorded_deployment()
        self.switch_tabs()
        self.mode_service.review.assert_not_called()
        self.mode_service.change.assert_not_called()
        self.recovery.inspect.assert_not_called()
        self.unchanged()
