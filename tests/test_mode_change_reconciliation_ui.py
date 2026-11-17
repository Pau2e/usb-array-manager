"""PC-only reconciliation is distinct from authorizing an array erasure."""
import copy
import json
import threading
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox

import test_storage_mode_change_ui as mode_ui
from usb_array_manager.services.mode_change_reconciliation import ModeReconcileConfirmation, ModeReconcileReview
from usb_array_manager.ui.storage_deployment import DeploymentPage
from usb_array_manager.ui.storage_mode_change import ModeReconcileDialog


def stopped():
    return dict(status='RECOVERY REQUIRED', stage='PRECHECK', pending_stage='REMOVE_EXISTING_VIRTUAL_DISK',
                mode_change_authorization={}, previous_deployment=mode_ui.recorded(),
                authorized=copy.deepcopy(mode_ui.recorded()['authorized']))


def review():
    return ModeReconcileReview(json.dumps(dict(source=dict(change_operation_id='stopped-id'),
        previous_deployment=dict(identities=dict(pool_id='old-pool', mirror_id='old-disk', volume_id='old-volume')),
        observation=dict(live=dict(volume=dict(letter='M'))))))


class ReconcilePageDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_only_initial_stopped_change_offers_readonly_old_array_review(self):
        page = DeploymentPage()
        self.addCleanup(page.close)
        page.set_result(dict(recorded=stopped(), status='RECOVERY REQUIRED', blockers=['Uncertain intent']))
        self.assertTrue(page.mode_reconcile_button.isEnabled())
        self.assertFalse(page.mode_change_button.isEnabled())
        self.assertFalse(page.mode_selector.isEnabled())
        page.set_busy(True)
        self.assertFalse(page.mode_reconcile_button.isEnabled())
        page.set_busy(False)
        self.assertTrue(page.mode_reconcile_button.isEnabled())
        for key, value in (('status', 'COMPLETE'), ('stage', 'POOL_CREATED'), ('pending_stage', 'MIRROR_CREATED'),
                           ('mode_change_authorization', None), ('previous_deployment', {})):
            with self.subTest(key=key):
                page.set_result(dict(recorded=dict(stopped(), **{key: value}), status='RECOVERY REQUIRED'))
                self.assertFalse(page.mode_reconcile_button.isEnabled())

    def test_pc_only_dialog_requires_separate_unchecked_literal_confirmation(self):
        expected = review()
        dialog = ModeReconcileDialog(expected)
        self.addCleanup(dialog.close)
        self.assertIn('PC records only', dialog.windowTitle())
        self.assertIn('KEEP THE EXISTING ARRAY', dialog.warning.text())
        self.assertIn('PC records only', dialog.acknowledge.text())
        self.assertNotIn('Erase', dialog.execute.text())
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertFalse(dialog.execute.isEnabled())
        self.assertTrue(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).isDefault())
        dialog.phrase.setText('Confirm')
        self.assertFalse(dialog.execute.isEnabled())
        dialog.acknowledge.setChecked(True)
        for phrase in ('confirm', 'CONFIRM', ' Confirm', 'Confirm '):
            dialog.phrase.setText(phrase)
            self.assertFalse(dialog.execute.isEnabled())
            with self.assertRaises(ValueError):
                dialog.confirmation()
        dialog.phrase.setText('Confirm')
        self.assertTrue(dialog.execute.isEnabled())
        c = dialog.confirmation()
        self.assertIsInstance(c, ModeReconcileConfirmation)
        self.assertIs(c.review, expected)
        dialog.reject()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)


class ReconcileWorkerTests(unittest.TestCase):
    def setUp(self):
        self.base = mode_ui.ModeChangeWorkerTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.window, self.page, self.service = self.base.window, self.base.page, self.base.mode_service
        self.review = review()
        self.confirmation = ModeReconcileConfirmation(self.review, 'Confirm')
        self.service.review_reconciliation.return_value = self.review
        self.service.reconcile.return_value = dict(status='RECONCILED', restored_deployment=self.base.old,
                                                   observation=dict(live=self.base.old['observed']))
        self.page.set_result(dict(status='RECOVERY REQUIRED', recorded=stopped()))

    def dialog(self, accepted):
        dialog = self.enterContext(patch('usb_array_manager.ui.storage_mode_change.ModeReconcileDialog'))
        dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected
        dialog.return_value.confirmation.return_value = self.confirmation
        return dialog

    def test_cancel_after_readonly_proof_starts_no_pc_commit_or_erasure(self):
        dialog = self.dialog(False)
        self.page.mode_reconcile_button.click()
        self.window._review_mode_reconcile()
        self.base.ui.finish()
        self.service.review_reconciliation.assert_called_once()
        dialog.assert_called_once_with(self.review, self.window)
        self.service.reconcile.assert_not_called()
        self.service.change.assert_not_called()
        self.base.recovery.inspect.assert_not_called()
        self.base.unchanged()

    def test_confirm_commits_once_off_ui_thread_then_inspects_once_without_erasure(self):
        self.dialog(True)
        threads = []
        def reconcile(confirmation, log):
            threads.append(threading.get_ident())
            self.assertIs(confirmation, self.confirmation)
            return dict(status='RECONCILED', restored_deployment=self.base.old,
                        observation=dict(live=self.base.old['observed']))
        self.service.reconcile.side_effect = reconcile
        self.page.mode_reconcile_button.click()
        self.window._review_mode_reconcile()
        self.base.ui.finish()
        self.service.review_reconciliation.assert_called_once()
        self.service.reconcile.assert_called_once()
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())
        self.base.recovery.inspect.assert_called_once()
        self.service.change.assert_not_called()
        self.base.switch_tabs()
        self.base.recovery.inspect.assert_called_once()
        self.service.change.assert_not_called()
        self.base.unchanged()

    def test_failed_proof_or_commit_never_runs_layout_change_or_loops(self):
        self.dialog(True)
        self.service.reconcile.side_effect = RuntimeError('Old identity changed; reconciliation stopped')
        self.base.recovery.inspect.return_value = dict(status='RECOVERY REQUIRED', slots={}, blockers=['Old identity changed'], live=None)
        self.page.mode_reconcile_button.click()
        self.base.ui.finish()
        self.service.reconcile.assert_called_once()
        self.base.recovery.inspect.assert_called_once()
        self.service.change.assert_not_called()
        self.base.switch_tabs()
        self.base.recovery.inspect.assert_called_once()
        self.base.unchanged()

    def test_busy_scan_and_closing_prevent_reconciliation_dispatch(self):
        for attribute, value in (('_host_thread', object()), ('_scan_thread', object()), ('_closing', True)):
            with self.subTest(attribute=attribute), patch.object(self.window, attribute, value):
                with patch('usb_array_manager.ui.main_window.ProductionWorker') as worker:
                    self.window._review_mode_reconcile()
                    worker.assert_not_called()
        self.service.review_reconciliation.assert_not_called()
        self.service.reconcile.assert_not_called()
        self.service.change.assert_not_called()
        self.base.unchanged()
