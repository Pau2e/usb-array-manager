"""Layout selection uses disposable UI fixtures and never touches live storage."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox

import test_storage_deployment_ui as deployment_ui
from usb_array_manager.services.storage_deployment import DeploymentConfirmation
from usb_array_manager.services.storage_layout import layout_for_mode
from usb_array_manager.ui.main_window import MainWindow
from usb_array_manager.ui.storage_deployment import DeploymentDialog, DeploymentPage


def review_for(mode):
    simple = mode == 'Simple'
    return SimpleNamespace(
        payload=dict(geometry=layout_for_mode(mode).geometry),
        phrase=('DEPLOY STORAGE STRIPE ' if simple else 'DEPLOY STORAGE MIRROR ') + 'ABCD1234',
        describe=lambda: ('RAID0 / Simple, 1 data copy, 4 columns. No redundancy.' if simple
                          else 'Two-way Mirror, 2 data copies, 2 columns.'),
    )


def recorded(mode):
    return dict(status='COMPLETE', stage='FINAL_VERIFIED', pending_stage=None,
                authorized=dict(geometry=layout_for_mode(mode).geometry))


class LayoutPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.page = DeploymentPage()
        self.addCleanup(self.page.close)

    def test_default_mirror_and_selection_are_presentation_only(self):
        actions = []
        self.page.review_requested.connect(lambda: actions.append('review'))
        self.page.inspect_requested.connect(lambda: actions.append('inspect'))
        self.assertEqual(self.page.selected_mode(), 'Mirror')
        self.assertIn('2 data copies / 2 columns', self.page.mode_description.text())
        self.page.mode_selector.setCurrentIndex(self.page.mode_selector.findData('Simple'))
        self.assertEqual(self.page.selected_mode(), 'Simple')
        self.assertIn('1 data copy / 4 columns', self.page.mode_description.text())
        self.assertIn('No redundancy', self.page.mode_description.text())
        self.assertIn('Selection changes no storage', self.page.details.toPlainText())
        self.assertEqual(actions, [])

    def test_busy_gate_preserves_pending_choice(self):
        self.page.mode_selector.setCurrentIndex(self.page.mode_selector.findData('Simple'))
        self.page.set_busy(True)
        self.assertFalse(self.page.mode_selector.isEnabled())
        self.assertFalse(self.page.review_button.isEnabled())
        self.page.set_busy(False)
        self.assertTrue(self.page.mode_selector.isEnabled())
        self.assertEqual(self.page.selected_mode(), 'Simple')

    def test_existing_layout_is_pinned_to_recorded_geometry(self):
        for mode, other in (('Mirror', 'Simple'), ('Simple', 'Mirror')):
            with self.subTest(mode=mode):
                evidence = recorded(mode)
                before = copy.deepcopy(evidence)
                self.page.set_result(dict(status='COMPLETE', recorded=evidence, live=None))
                self.assertFalse(self.page.mode_selector.isEnabled())
                self.assertFalse(self.page.review_button.isEnabled())
                self.page.mode_selector.setCurrentIndex(self.page.mode_selector.findData(other))
                self.assertEqual(self.page.selected_mode(), mode)
                self.assertEqual(self.page.mode_selector.currentData(), mode)
                self.assertIn('Recorded layout: ' + mode, self.page.mode_description.text())
                self.assertEqual(evidence, before)

    def test_unknown_or_unsupported_recorded_geometry_never_defaults_to_new_layout(self):
        for geometry in (None, dict(resiliency='Simple', copies=2, columns=2, provisioning='Fixed')):
            with self.subTest(geometry=geometry):
                evidence = recorded('Mirror')
                evidence.update(status='RECOVERY REQUIRED', stage='POOL_CREATED')
                evidence['authorized']['geometry'] = geometry
                self.page.set_result(dict(status='RECOVERY REQUIRED', recorded=evidence, live=None))
                self.assertFalse(self.page.mode_selector.isEnabled())
                self.assertIsNone(self.page.selected_mode())
                self.assertIsNone(self.page.mode_selector.currentData())
                self.assertFalse(self.page.continue_button.isEnabled())
                self.assertIn('unavailable or unsupported', self.page.mode_description.text())

    def test_legacy_revision_and_finalization_buttons_remain_mirror_only(self):
        for mode in ('Mirror', 'Simple'):
            with self.subTest(mode=mode):
                evidence = recorded(mode)
                evidence.update(status='RECOVERY REQUIRED', stage='POOL_CREATED',
                                pending_stage='MIRROR_CREATED', continued_from={'source': 'prior'})
                self.page.set_result(dict(status='RECOVERY REQUIRED', recorded=evidence, live=None))
                self.assertEqual(self.page.revision_button.isEnabled(), mode == 'Mirror')
                evidence.update(stage='MIRROR_CREATED', pending_stage=None, revised_from={'source': 'prior'})
                self.page.set_result(dict(status='RECOVERY REQUIRED', recorded=evidence, live=None))
                self.assertEqual(self.page.finalization_button.isEnabled(), mode == 'Mirror')

    def test_simple_verified_pool_can_offer_ordinary_continuation(self):
        evidence = recorded('Simple')
        evidence.update(status='RECOVERY REQUIRED', stage='POOL_CREATED')
        self.page.set_result(dict(status='RECOVERY REQUIRED', recorded=evidence, live=None))
        self.assertTrue(self.page.continue_button.isEnabled())
        self.assertFalse(self.page.mode_selector.isEnabled())

    def test_simple_dialog_requires_separate_exact_phrase_and_unchecked_acknowledgement(self):
        review = review_for('Simple')
        dialog = DeploymentDialog(review)
        self.addCleanup(dialog.close)
        self.assertIn('RAID0 / Simple', dialog.windowTitle())
        self.assertIn('One member failure', dialog.acknowledge.text())
        self.assertFalse(dialog.acknowledge.isChecked())
        self.assertFalse(dialog.execute.isEnabled())
        self.assertTrue(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).isDefault())
        dialog.acknowledge.setChecked(True)
        dialog.phrase.setText('DEPLOY STORAGE MIRROR ABCD1234')
        self.assertFalse(dialog.execute.isEnabled())
        dialog.phrase.setText(review.phrase)
        self.assertTrue(dialog.execute.isEnabled())
        dialog.confirmation().check()


class LayoutWorkerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deployment_ui.DeploymentUiTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.window = self.fixture.window
        self.page = self.fixture.page
        self.service = self.fixture.service

    def choose(self, mode):
        self.page.mode_selector.setCurrentIndex(self.page.mode_selector.findData(mode))

    def test_selection_and_navigation_do_not_dispatch_or_create_state(self):
        with patch.object(self.service, 'review') as review, patch.object(self.service, 'deploy') as deploy:
            for mode in ('Simple', 'Mirror', 'Simple'):
                self.choose(mode)
                self.window._tabs.setCurrentWidget(self.window._backend_tab)
                self.window._backend_tab.workflow_tabs.setCurrentWidget(self.page)
                self.fixture.fixture.app.processEvents()
            review.assert_not_called()
            deploy.assert_not_called()
        self.assertFalse(self.service.store.path.exists())
        self.assertEqual(self.fixture.runner.mutations, [])

    def test_explicit_review_passes_selected_mode_and_cancel_never_deploys(self):
        self.choose('Simple')
        with (
            patch.object(self.service, 'review', return_value=review_for('Simple')) as review,
            patch.object(self.service, 'deploy') as deploy,
            patch('usb_array_manager.ui.main_window.DeploymentDialog') as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.review_button.click()
            self.assertFalse(self.page.mode_selector.isEnabled())
            self.window._review_storage_deployment()
            self.fixture.finish()
            review.assert_called_once()
            self.assertEqual(review.call_args.kwargs, {'mode': 'Simple'})
            deploy.assert_not_called()
        self.assertTrue(self.page.mode_selector.isEnabled())
        self.assertEqual(self.page.selected_mode(), 'Simple')
        self.choose('Mirror')
        self.assertIn('layout selection changed', self.page.summary.text())
        self.assertNotIn('Simple', self.page.details.toPlainText())
        self.assertEqual(self.fixture.runner.mutations, [])

    def test_default_review_keeps_legacy_mirror_mode(self):
        with (
            patch.object(self.service, 'review', return_value=review_for('Mirror')) as review,
            patch('usb_array_manager.ui.main_window.DeploymentDialog') as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.review_button.click()
            self.fixture.finish()
        self.assertEqual(review.call_args.kwargs, {'mode': 'Mirror'})

    def test_real_simple_review_from_ui_keeps_authorized_geometry_and_writes_no_state(self):
        self.choose('Simple')
        manifest = self.fixture.domain.manifest.path.read_bytes()
        with (
            patch.object(self.service, 'review', wraps=self.service.review) as review,
            patch.object(self.service, 'deploy') as deploy,
            patch('usb_array_manager.ui.main_window.DeploymentDialog') as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.page.review_button.click()
            self.fixture.finish()
            actual = dialog.call_args.args[0]
            self.assertEqual(actual.payload['geometry'], layout_for_mode('Simple').geometry)
            self.assertTrue(actual.phrase.startswith('DEPLOY STORAGE STRIPE '))
            self.assertEqual(review.call_args.kwargs, {'mode': 'Simple'})
            deploy.assert_not_called()
        self.assertFalse(self.service.store.path.exists())
        self.assertEqual(self.fixture.domain.manifest.path.read_bytes(), manifest)
        self.assertEqual(self.fixture.runner.mutations, [])

    def test_confirmed_simple_dispatches_the_reviewed_plan_once(self):
        self.choose('Simple')
        review = review_for('Simple')
        confirmation = DeploymentConfirmation(review, review.phrase)
        result = recorded('Simple')
        result['observed'] = {}
        with (
            patch.object(self.service, 'review', return_value=review),
            patch.object(self.service, 'deploy', return_value=result) as deploy,
            patch('usb_array_manager.ui.main_window.DeploymentDialog') as dialog,
        ):
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            dialog.return_value.confirmation.return_value = confirmation
            self.page.review_button.click()
            self.fixture.finish()
            deploy.assert_called_once()
            self.assertIs(deploy.call_args.args[0], confirmation)
        self.assertEqual(self.page.selected_mode(), 'Simple')
        self.assertFalse(self.page.mode_selector.isEnabled())
        self.assertEqual(self.fixture.runner.mutations, [])

    def test_persisted_mirror_cannot_be_changed_by_selection_or_navigation(self):
        review = self.service.review()
        self.service.deploy(DeploymentConfirmation(review, review.phrase))
        before = self.service.store.path.read_bytes()
        manifest = self.fixture.domain.manifest.path.read_bytes()
        mutations = list(self.fixture.runner.mutations)
        self.window._refresh_recorded_deployment()
        with patch.object(self.service, 'review') as new_review, patch.object(self.service, 'deploy') as deploy:
            self.choose('Simple')
            self.page.review_button.click()
            self.window._tabs.setCurrentWidget(self.window._backend_tab)
            self.window._backend_tab.workflow_tabs.setCurrentWidget(self.page)
            self.window._set_storage_controls_busy(False)
            self.fixture.fixture.app.processEvents()
            new_review.assert_not_called()
            deploy.assert_not_called()
        self.assertEqual(self.page.selected_mode(), 'Mirror')
        self.assertFalse(self.page.mode_selector.isEnabled())
        self.assertEqual(self.service.store.path.read_bytes(), before)
        self.assertEqual(self.fixture.domain.manifest.path.read_bytes(), manifest)
        self.assertEqual(self.fixture.runner.mutations, mutations)

    def test_foreground_scan_disables_selection_without_losing_choice(self):
        self.choose('Simple')
        with patch('usb_array_manager.ui.main_window.DeviceScanThread'), patch.object(self.window, '_maybe_inspect_production'):
            MainWindow.refresh_devices(self.window)
            self.assertFalse(self.page.mode_selector.isEnabled())
            self.window._scan_finished()
        self.assertTrue(self.page.mode_selector.isEnabled())
        self.assertEqual(self.page.selected_mode(), 'Simple')
