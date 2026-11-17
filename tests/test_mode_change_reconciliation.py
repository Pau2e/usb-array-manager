"""PC-only recovery of a stopped initial change; all Windows storage is mocked."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import test_storage_mode_change as mode_fixture
from usb_array_manager.services.array_recovery import ArrayRecoveryService
from usb_array_manager.services.mode_change_reconciliation import (
    ModeReconcileConfirmation, ModeReconcileReview, interrupted_source, validate_reconciliation,
)
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile


class ModeReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.base = mode_fixture.ModeChangeTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.service, self.runner = self.base.service, self.base.runner
        self.deployment, self.journal = self.base.deployment, self.base.journal
        self.original_remove = self.runner.remove_existing
        approved = self.base.confirmation()
        self.runner.remove_existing = Mock(side_effect=ProductionError('Ambiguous or absent: partition volume'))
        with self.assertRaises(ProductionError):
            self.service.change(approved)
        self.failed = copy.deepcopy(self.deployment.store.load()['deployment'])
        self.old = self.failed['previous_deployment']
        self.old_receipt = copy.deepcopy(self.journal.load()['operations'][self.failed['operation_id']])
        self.calls = list(self.runner.mutations)

    def confirmation(self):
        return ModeReconcileConfirmation(self.service.review_reconciliation(), 'Confirm')

    def test_stopped_source_can_be_inspected_without_claiming_removal_outcome(self):
        source = interrupted_source(self.failed, self.journal.load()['operations'], self.failed['previous_recovery'])
        self.assertEqual(source['change_operation_id'], self.failed['operation_id'])
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        before = {p: p.read_bytes() for p in self.deployment.store.path.parent.glob('*.json')}
        reviewed = self.service.review_reconciliation()
        self.assertIn('PC RECORDS ONLY', reviewed.describe())
        self.assertIn('No storage command', reviewed.describe())
        self.assertEqual(self.runner.mutations, self.calls)
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))

    def test_confirmed_reconciliation_preserves_old_receipt_and_performs_no_storage_write(self):
        result = self.service.reconcile(self.confirmation())
        self.assertEqual(result['status'], 'RECONCILED')
        self.assertIs(result['storage_changed'], False)
        self.assertEqual(self.deployment.store.load()['deployment'], self.old)
        ops = self.journal.load()['operations']
        self.assertEqual(ops[self.failed['operation_id']], self.old_receipt)
        self.assertEqual(validate_reconciliation(ops[result['operation_id']], ops), self.failed['operation_id'])
        summary = self.journal.summary()
        self.assertEqual(summary['status'], 'CLEAR')
        self.assertEqual(summary['resolved_operations'][self.failed['operation_id']], result['operation_id'])
        self.assertEqual(ArrayRecoveryService(self.deployment).inspect()['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations, self.calls)

    def test_layout_change_requires_another_separate_review_and_confirmation(self):
        self.service.reconcile(self.confirmation())
        self.runner.remove_existing.assert_called_once()  # Initial failed attempt only.
        self.runner.remove_existing = self.original_remove
        confirmation = self.base.confirmation()
        self.assertEqual(self.runner.mutations, self.calls)
        result = self.service.change(confirmation)
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(result['authorized']['geometry']['resiliency'], 'Simple')
        self.assertEqual(self.journal.summary()['status'], 'CLEAR')

    def test_wrong_confirmation_keeps_pending_state_and_never_writes_storage(self):
        reviewed = self.service.review_reconciliation()
        with self.assertRaises(ProductionError):
            self.service.reconcile(ModeReconcileConfirmation(reviewed, 'confirm'))
        self.assertEqual(self.deployment.store.load()['deployment'], self.failed)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(self.runner.mutations, self.calls)

    def test_missing_replaced_unhealthy_or_changed_old_volume_blocks_review(self):
        original = self.runner.change
        variants = (
            lambda o: dict(o, mirror=dict(o['mirror'], id='foreign')),
            lambda o: dict(o, volume=dict(o['volume'], id='foreign')),
            lambda o: dict(o, pool=dict(o['pool'], health='Warning')),
        )
        for change in variants:
            with self.subTest(change=change), patch.object(self.runner, 'change', change), self.assertRaises(ProductionError):
                self.service.review_reconciliation()
        self.runner.change = original
        self.runner.native.attached.remove(self.old['authorized']['members']['4']['path'])
        with self.assertRaises(ProductionError):
            self.service.review_reconciliation()
        self.assertEqual(self.runner.mutations, self.calls)

    def test_busy_jobs_or_changed_production_manifest_blocks_review(self):
        with patch.object(self.runner, 'no_storage_jobs', return_value=False), self.assertRaises(ProductionError):
            self.service.review_reconciliation()
        manifest = self.deployment.production.manifest.load()
        manifest['foreign'] = True
        self.deployment.production.manifest.save(manifest)
        with self.assertRaises(ProductionError):
            self.service.review_reconciliation()

    def test_changed_boot_or_old_evidence_after_review_blocks_pc_commit(self):
        c = self.confirmation()
        with patch.object(self.runner, 'boot_time', return_value='different-boot'), self.assertRaises(ProductionError):
            self.service.reconcile(c)
        self.assertEqual(self.deployment.store.load()['deployment'], self.failed)
        self.assertEqual(self.runner.mutations, self.calls)

    def test_later_or_known_removed_stage_is_not_eligible_for_old_array_reconciliation(self):
        for change in (dict(stage='POOL_CREATED'), dict(pending_stage='MIRROR_CREATED'),
                       dict(recovery_retired=True), dict(identities={'pool_id': 'pool'})):
            wrong = dict(self.failed, **change)
            with self.subTest(change=change), self.assertRaises(ProductionError):
                interrupted_source(wrong, self.journal.load()['operations'], wrong['previous_recovery'])

    def test_corrupted_reconciliation_receipt_revokes_success_and_preserves_pending(self):
        result = self.service.reconcile(self.confirmation())
        data = self.journal.load()
        data['operations'][result['operation_id']]['postcondition']['storage_changed'] = 0
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(ArrayRecoveryService(self.deployment).inspect()['status'], 'RECOVERY REQUIRED')

    def test_losing_successful_reconciliation_receipt_reopens_original_pending_operation(self):
        result = self.service.reconcile(self.confirmation())
        data = self.journal.load()
        data['operations'].pop(result['operation_id'])
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(ArrayRecoveryService(self.deployment).inspect()['status'], 'RECOVERY REQUIRED')

    def test_terminal_receipt_failure_does_not_silently_become_recovered(self):
        from usb_array_manager.services.mutation_receipts import Receipt
        original = Receipt.save
        def save(receipt):
            if receipt.record['operation_type'] == 'StorageModeChangeService.reconcile' and receipt.record['status'] == 'SUCCEEDED':
                raise OSError('Terminal receipt failed')
            return original(receipt)
        c = self.confirmation()
        with patch.object(Receipt, 'save', save), self.assertRaises(OSError):
            self.service.reconcile(c)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(ArrayRecoveryService(self.deployment).inspect()['status'], 'RECOVERY REQUIRED')
        self.assertEqual(self.runner.mutations, self.calls)

    def test_reconciliation_plan_cannot_be_used_as_an_erasure_confirmation(self):
        from usb_array_manager.services.storage_mode_change import ModeChangeConfirmation
        review = self.service.review_reconciliation()
        with self.assertRaises(ProductionError):
            self.service.change(ModeChangeConfirmation(review, 'Confirm'))
        self.assertEqual(self.runner.mutations, self.calls)

    def test_jobs_starting_after_pc_intent_preserve_both_pending_records(self):
        from usb_array_manager.services import mode_change_reconciliation as module
        original_step = module.mutation_step
        c = self.confirmation()
        def intent(*args, **kwargs):
            original_step(*args, **kwargs)
            self.runner.no_storage_jobs = lambda: False
        with patch.object(module, 'mutation_step', intent), self.assertRaises(ProductionError):
            self.service.reconcile(c)
        self.assertEqual(self.deployment.store.load()['deployment'], self.failed)
        self.assertEqual(len(self.journal.summary()['pending']), 2)
        self.assertEqual(self.runner.mutations, self.calls)

    def test_other_unresolved_operation_or_missing_administrator_blocks_review(self):
        with patch.object(self.service.preparation, 'elevated', return_value=False), self.assertRaises(ProductionError):
            self.service.review_reconciliation()
        data = self.journal.load()
        other = copy.deepcopy(self.old_receipt)
        other['operation_id'] = 'unrelated-pending-intent'
        data['operations'][other['operation_id']] = other
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(ProductionError):
            self.service.review_reconciliation()
        self.assertEqual(self.runner.mutations, self.calls)

    def test_changed_original_intent_or_unknown_legacy_controller_is_rejected(self):
        for change in ('result', 'proof', 'code'):
            with self.subTest(change=change):
                data = copy.deepcopy(self.journal.load()['operations'])
                failed = copy.deepcopy(self.failed)
                record = data[failed['operation_id']]
                if change == 'result':
                    record['steps'][0]['result'] = {'status': 'UNKNOWN'}
                elif change == 'proof':
                    record['steps'][0]['final_identity_proof']['boot_time'] = 'another-boot'
                else:
                    auth = failed['mode_change_authorization']
                    auth['code_hashes'].pop('mode_change_reconciliation.py')
                    auth['code_hashes']['storage_mode_change.py'] = 'f' * 64
                with self.assertRaises(ProductionError):
                    interrupted_source(failed, data, failed['previous_recovery'])

    def test_crashed_initial_mutating_receipt_can_only_be_resolved_by_new_confirmed_proof(self):
        data = self.journal.load()
        record = data['operations'][self.failed['operation_id']]
        record.update(status='MUTATING', ended_at=None, recovery_evidence=None, exception=None)
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        c = self.confirmation()
        self.assertEqual(self.deployment.store.load()['deployment'], self.failed)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.service.reconcile(c)
        self.assertEqual(self.deployment.store.load()['deployment'], self.old)
        self.assertEqual(self.journal.summary()['status'], 'CLEAR')
        self.assertEqual(self.runner.mutations, self.calls)


if __name__ == '__main__':
    unittest.main()
