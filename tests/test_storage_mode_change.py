"""Existing-array replacement uses disposable state and simulated Windows only."""
import copy
import json
import unittest
from unittest.mock import patch

import test_array_recovery as recovery_fixture
from usb_array_manager.services.array_recovery import (
    ArrayRecoveryService, AttachmentReconciliationConfirmation, RecoveryConfirmation,
)
from usb_array_manager.services.mode_change_receipts import validate_mode_change_receipt
from usb_array_manager.services.mode_change_reconciliation import ModeReconcileConfirmation
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.storage_deployment import STAGES
from usb_array_manager.services.storage_mode_change import ModeChangeConfirmation, StorageModeChangeService


class ModeChangeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = recovery_fixture.ArrayRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.deployment = self.fixture.fixture.service
        self.runner = self.fixture.runner
        self.recovery = self.fixture.service
        self.old = copy.deepcopy(self.fixture.d)
        self.generation = 0
        self.fail_remove = False
        self.remove_count = 0
        original_snapshot, original_mutate = self.runner.snapshot, self.runner.mutate

        def snapshot(plan, state):
            result = original_snapshot(plan, state)
            if result['mirror']:
                result['mirror'].update(resiliency=plan['geometry']['resiliency'],
                                        copies=plan['geometry']['copies'], columns=plan['geometry']['columns'],
                                        footprint=plan['geometry']['copies'] * plan['size'])
                if self.generation:
                    suffix = str(self.generation)
                    result['pool']['virtual_ids'] = ['virtual-' + suffix]
                    result['mirror']['id'] = 'virtual-' + suffix
                    result['disk']['id'] = 'disk-' + suffix
                    if result['partitions']:
                        result['partitions'][0]['id'] = 'partition-' + suffix
                        result['volume']['partition_id'] = 'partition-' + suffix
            return result

        def mutate(stage, plan, state):
            result = original_mutate(stage, plan, state)
            suffix = str(self.generation)
            if self.generation:
                result = dict(result)
                if stage == 'MIRROR_CREATED':
                    result['mirror_id'] = 'virtual-' + suffix
                if stage == 'DISK_INITIALIZED':
                    result['disk_id'] = 'disk-' + suffix
                if stage == 'PARTITION_CREATED':
                    result.update(partition_id='partition-' + suffix,
                                  volume_id='\\\\?\\Volume{12345678-1234-1234-1234-' + str(self.generation).zfill(12) + '}\\')
            return result

        def remove(plan, state):
            self.remove_count += 1
            self.runner.mutations.append('REMOVE_EXISTING_VIRTUAL_DISK')
            self.generation += 1
            self.runner.stage = 'POOL_CREATED'
            if self.fail_remove:
                raise RuntimeError('Removal result uncertain; old disk may be offline or removed')
            return dict(removed_virtual_id=state['identities']['mirror_id'],
                        removed_volume_id=state['identities']['volume_id'], old_objects_absent=True,
                        volume_lock=dict(volume_id=state['identities']['volume_id'], acquired=True,
                                         flushed=True, dismounted=True, disk_offline=True),
                        snapshot=snapshot(plan, dict(identities={'pool_id': state['identities']['pool_id']})))

        self.runner.snapshot, self.runner.mutate = snapshot, mutate
        self.runner.mode_change_snapshot = snapshot
        self.runner.remove_existing = remove
        self.service = StorageModeChangeService(self.deployment, recovery=self.recovery, runner_factory=lambda: self.runner)
        self.journal = self.fixture.fixture.journal
        self.start_mutations = list(self.runner.mutations)

    def confirmation(self, mode='Simple'):
        review = self.service.review(mode=mode)
        return ModeChangeConfirmation(review, 'Confirm')

    def test_review_is_readonly_and_explains_exact_erase_and_retained_pool(self):
        before = {p: p.read_bytes() for p in self.deployment.store.path.parent.glob('*.json')}
        review = self.service.review(mode='Simple')
        self.assertEqual(review.phrase, 'Confirm')
        self.assertIn('ALL files', review.describe())
        self.assertIn(self.old['identities']['pool_id'], review.describe())
        self.assertEqual(review.payload['target_plan']['geometry']['copies'], 1)
        self.assertEqual(self.runner.mutations, self.start_mutations)
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))

    def test_mirror_to_simple_preserves_pool_and_files_and_verifies_new_volume_receipt(self):
        files = dict(self.runner.native.files)
        result = self.service.change(self.confirmation())
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(result['authorized']['geometry']['resiliency'], 'Simple')
        self.assertEqual(result['identities']['pool_id'], self.old['identities']['pool_id'])
        self.assertNotEqual(result['identities']['volume_id'], self.old['identities']['volume_id'])
        self.assertEqual(self.runner.native.files, files)
        self.assertEqual(self.runner.mutations[len(self.start_mutations):], ['REMOVE_EXISTING_VIRTUAL_DISK', *STAGES[3:-1]])
        operations = self.journal.load()['operations']
        validate_mode_change_receipt(result, operations)
        self.assertEqual(self.journal.summary()['status'], 'CLEAR')
        self.assertEqual(self.recovery.inspect()['status'], 'RECOVERED')

    def test_simple_to_mirror_requires_second_review_and_keeps_prior_receipts(self):
        first = self.service.change(self.confirmation())
        previous_operations = copy.deepcopy(self.journal.load()['operations'])
        second = self.service.change(self.confirmation('Mirror'))
        self.assertEqual(second['authorized']['geometry']['resiliency'], 'Mirror')
        self.assertEqual(second['previous_deployment'], first)
        current = self.journal.load()['operations']
        for key, old in previous_operations.items():
            self.assertEqual(current[key], old)
        self.assertEqual(self.journal.summary()['status'], 'CLEAR')
        self.assertEqual(self.recovery.inspect()['status'], 'RECOVERED')

    def stop_simple_recovery_while_mounted(self):
        simple = self.service.change(self.confirmation())
        self.runner.native.attached.clear()
        self.runner.environment = lambda: dict(subsystem_id=simple['authorized']['subsystem_id'],
                                               pools=[copy.deepcopy(simple['observed']['pool'])])
        review = self.recovery.review()

        def time_out(_):
            raise OSError('Provider query timed out after the last attachment.')

        with patch.object(self.runner, 'change', time_out), self.assertRaises(OSError):
            self.recovery.recover(RecoveryConfirmation(review, review.phrase))
        return self.recovery.load()['recovery']['operation_id']

    def reconcile_simple_recovery(self):
        review = self.recovery.review_attachment_reconciliation()
        return self.recovery.reconcile_attachments(AttachmentReconciliationConfirmation(review, review.phrase, True))

    def test_mounted_reconciled_simple_layout_review_binds_both_receipts(self):
        interrupted = self.stop_simple_recovery_while_mounted()
        count = self.remove_count
        with self.assertRaises(ProductionError):
            self.service.review(mode='Mirror')
        reconciled = self.reconcile_simple_recovery()
        original = self.journal.load()['operations'][interrupted]
        review = self.service.review(mode='Mirror')
        ancestors = review.payload['source']['receipt_digests']
        self.assertIn(interrupted, ancestors)
        self.assertIn(reconciled['operation_id'], ancestors)
        self.assertIn('attachment_reconciliation.py', review.payload['code_hashes'])
        self.assertEqual(self.remove_count, count)
        with self.assertRaises(ProductionError):
            self.service.change(ModeChangeConfirmation(review, 'YES'))
        self.assertEqual(self.remove_count, count)

        # An interrupted layout attempt must still have its existing PC-only
        # escape hatch when the original attachment history was reconciled.
        with patch.object(self.runner, 'remove_existing', side_effect=OSError('Stopped before removal')):
            with self.assertRaises(OSError):
                self.service.change(self.confirmation('Mirror'))
        repair = self.service.review_reconciliation()
        self.service.reconcile(ModeReconcileConfirmation(repair, repair.phrase))
        self.assertEqual(self.remove_count, count)
        self.assertEqual(self.journal.summary()['status'], 'CLEAR')

        result = self.service.change(self.confirmation('Mirror'))
        self.assertEqual(result['previous_recovery']['operation_id'], interrupted)
        self.assertEqual(result['authorized']['geometry']['resiliency'], 'Mirror')
        operations = self.journal.load()['operations']
        validate_mode_change_receipt(result, operations)
        self.assertEqual(operations[interrupted], original)
        self.assertEqual(self.journal.summary()['status'], 'CLEAR')

        broken = copy.deepcopy(operations)
        broken.pop(reconciled['operation_id'])
        with self.assertRaises(ProductionError):
            validate_mode_change_receipt(result, broken)

    def test_mounted_reconciled_layout_confirmation_blocks_tampered_parent(self):
        self.stop_simple_recovery_while_mounted()
        reconciled = self.reconcile_simple_recovery()
        confirmation = self.confirmation('Mirror')
        count = self.remove_count
        data = self.journal.load()
        data['operations'][reconciled['operation_id']]['postcondition']['storage_changed'] = True
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(ProductionError):
            self.service.change(confirmation)
        self.assertEqual(self.remove_count, count)

    def test_wrong_or_unchecked_confirmation_does_not_remove(self):
        review = self.service.review(mode='Simple')
        for value in ('confirm', 'CONFIRM', '', 'Confirm '):
            with self.subTest(value=value), self.assertRaises(ProductionError):
                self.service.change(ModeChangeConfirmation(review, value))
        self.assertEqual(self.remove_count, 0)
        self.assertEqual(self.deployment.store.load()['deployment'], self.old)

    def test_same_or_unknown_mode_never_opens_mutating_flow(self):
        for mode in ('Mirror', 'RAID0', '', True):
            with self.subTest(mode=mode), self.assertRaises((ProductionError, ValueError)):
                self.service.review(mode=mode)
        self.assertEqual(self.remove_count, 0)

    def test_missing_member_or_busy_jobs_blocks_review(self):
        self.runner.native.attached.remove(self.old['authorized']['members']['4']['path'])
        with self.assertRaises(ProductionError):
            self.service.review(mode='Simple')
        self.runner.native.attached.add(self.old['authorized']['members']['4']['path'])
        self.runner.no_storage_jobs = lambda: False
        with self.assertRaises(ProductionError):
            self.service.review(mode='Simple')
        self.assertEqual(self.remove_count, 0)

    def test_boot_or_jobs_changed_after_confirm_blocks_before_removal(self):
        confirmation = self.confirmation()
        for method, replacement in (('boot_time', lambda: 'new-boot'), ('no_storage_jobs', lambda: False)):
            with self.subTest(method=method), patch.object(self.runner, method, replacement), self.assertRaises(ProductionError):
                self.service.change(confirmation)
        self.assertEqual(self.remove_count, 0)

    def test_target_or_old_identity_tampering_is_not_a_selector_unlock(self):
        confirmation = self.confirmation()
        for path, value in (('copies', 2), ('columns', True)):
            auth = confirmation.review.payload
            auth['target_plan']['geometry'][path] = value
            with self.subTest(path=path), self.assertRaises((ProductionError, ValueError)):
                self.service.change(ModeChangeConfirmation(type(confirmation.review)(json.dumps(auth)), 'Confirm'))
        self.assertEqual(self.remove_count, 0)

    def test_failed_removal_stays_pending_on_restart_without_replay(self):
        self.fail_remove = True
        with self.assertRaises(RuntimeError):
            self.service.change(self.confirmation())
        d = self.deployment.store.load()['deployment']
        self.assertEqual(d['status'], 'RECOVERY REQUIRED')
        self.assertEqual(d['pending_stage'], 'REMOVE_EXISTING_VIRTUAL_DISK')
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(ArrayRecoveryService(self.deployment).inspect()['status'], 'RECOVERY REQUIRED')
        with self.assertRaises(ProductionError):
            self.service.review(mode='Simple')
        self.assertEqual(self.remove_count, 1)

    def test_failed_new_stage_never_destroys_again_or_recreates_pool(self):
        for stage in STAGES[3:-1]:
            with self.subTest(stage=stage):
                other = ModeChangeTests()
                other.setUp()
                try:
                    confirmation = other.confirmation()
                    other.runner.fault = stage
                    with self.assertRaises(RuntimeError):
                        other.service.change(confirmation)
                    self.assertEqual(other.remove_count, 1)
                    self.assertNotIn('POOL_CREATED', other.runner.mutations[len(other.start_mutations):])
                    self.assertEqual(other.deployment.store.load()['deployment']['status'], 'RECOVERY REQUIRED')
                    self.assertEqual(other.journal.summary()['status'], 'NEEDS_REVIEW')
                finally:
                    other.doCleanups()

    def test_successful_old_recovery_is_archived_and_retired_before_new_generation(self):
        from usb_array_manager.services.array_recovery import RecoveryConfirmation
        self.runner.native.attached.clear()
        reviewed = self.recovery.review()
        previous = self.recovery.recover(RecoveryConfirmation(reviewed, reviewed.phrase))
        self.assertEqual(previous['status'], 'RECOVERED')
        result = self.service.change(self.confirmation())
        self.assertEqual(result['previous_recovery'], previous)
        self.assertIsNone(self.recovery.load()['recovery'])
        self.assertEqual(self.recovery.inspect()['status'], 'RECOVERED')
        stale = self.recovery.load()
        stale['recovery'] = previous
        StateFile(self.recovery.path).commit(stale)
        self.assertEqual(self.recovery.inspect()['status'], 'RECOVERY REQUIRED')

    def test_foreign_state_write_after_intent_blocks_before_native_removal(self):
        confirmation = self.confirmation()
        original = self.deployment._intent
        def intent(data, stage, proof, log):
            original(data, stage, proof, log)
            if stage == 'REMOVE_EXISTING_VIRTUAL_DISK':
                state = self.deployment.store.load()
                state['foreign_change'] = True
                self.deployment.store.save(state)
        with patch.object(self.deployment, '_intent', side_effect=intent), self.assertRaises((ProductionError, OSError)):
            self.service.change(confirmation)
        self.assertEqual(self.remove_count, 0)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')

    def test_missing_terminal_receipt_revokes_recorded_complete(self):
        result = self.service.change(self.confirmation())
        data = self.journal.load()
        data['operations'].pop(result['operation_id'])
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.recovery.inspect()['status'], 'RECOVERY REQUIRED')

    def test_interruption_after_old_removal_or_new_format_never_replays(self):
        for stage in ('REMOVE_EXISTING_VIRTUAL_DISK', 'FORMAT_COMPLETED', 'IO_VERIFIED'):
            with self.subTest(stage=stage):
                other = ModeChangeTests()
                other.setUp()
                try:
                    confirmation = other.confirmation()
                    if stage == 'REMOVE_EXISTING_VIRTUAL_DISK':
                        original = other.runner.remove_existing
                        def interrupted(*args):
                            original(*args)
                            raise KeyboardInterrupt('Interrupted after removal')
                        other.runner.remove_existing = interrupted
                    else:
                        other.runner.interrupt = stage
                    with self.assertRaises(KeyboardInterrupt):
                        other.service.change(confirmation)
                    self.assertEqual(other.remove_count, 1)
                    self.assertEqual(other.journal.summary()['status'], 'NEEDS_REVIEW')
                    self.assertEqual(ArrayRecoveryService(other.deployment).inspect()['status'], 'RECOVERY REQUIRED')
                finally:
                    other.doCleanups()

    def test_terminal_receipt_save_failure_revokes_recorded_complete(self):
        from usb_array_manager.services.mutation_receipts import Receipt
        original = Receipt.save
        def save(receipt):
            if receipt.record['operation_type'] == 'StorageModeChangeService.change' and receipt.record['status'] == 'SUCCEEDED':
                raise OSError('Terminal receipt write failed')
            return original(receipt)
        with patch.object(Receipt, 'save', save), self.assertRaises(OSError):
            self.service.change(self.confirmation())
        self.assertEqual(self.remove_count, 1)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(self.recovery.inspect()['status'], 'RECOVERY REQUIRED')

    def test_permanent_logs_and_existing_diagnostics_keep_correlated_readonly_evidence(self):
        from usb_array_manager.services.application_logging import start_logging
        session = start_logging(self.deployment.store.path.parent / 'mode-change-logs', install_hooks=False)
        self.addCleanup(session.close)
        result = self.service.change(self.confirmation())
        before = {p: p.read_bytes() for p in self.deployment.store.path.parent.glob('*.json')}
        self.assertEqual(self.deployment.inspect()['status'], 'COMPLETE')
        self.assertEqual(self.recovery.inspect()['status'], 'RECOVERED')
        self.assertEqual(self.journal.summary()['status'], 'CLEAR')
        self.assertTrue(all(p.read_bytes() == data for p, data in before.items()))
        events = [json.loads(line) for line in session.events_path.read_text().splitlines()]
        matching = [e for e in events if e['operation_id'] == result['operation_id']]
        self.assertTrue(any(e['event_type'] == 'mutation_receipt' and e.get('result') == 'SUCCEEDED' for e in matching))
        receipt = self.journal.load()['operations'][result['operation_id']]
        self.assertEqual(receipt['session_id'], session.session_id)
        self.assertIn('git_revision', receipt)


if __name__ == '__main__':
    unittest.main()
