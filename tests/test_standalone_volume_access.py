"""Access-only recovery uses disposable deployment state and mocked native calls."""
import copy
import json
import unittest
from unittest.mock import patch

import test_array_recovery as recovery
from usb_array_manager.services.array_recovery import ArrayRecoveryService, RecoveryConfirmation
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.storage_deployment import verify_observation


class StandaloneVolumeAccessTests(unittest.TestCase):
    def setUp(self):
        self.fixture = recovery.ArrayRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service
        self.runner = self.fixture.runner
        self.journal = self.fixture.fixture.journal
        self.original = self.fixture.d
        self.letter = self.original['observed']['volume']['letter'].upper()
        self.before = list(self.runner.mutations)
        self.occupied = False
        self.fail_restore = False
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
        self.enterContext(patch(
            'usb_array_manager.services.recovery_volume_access.access_snapshot',
            side_effect=self.access_snapshot,
        ))
        self.restore_mock = self.enterContext(patch(
            'usb_array_manager.services.recovery_volume_access.restore_letter',
            side_effect=self.restore,
        ))

    def access_snapshot(self, runner, plan, deployment, *, live=None):
        live = runner.snapshot(plan, deployment) if live is None else live
        verify_observation(plan, deployment, live, 'FINAL_VERIFIED', require_drive_letter=False)
        current = live['volume']['letter']
        return dict(
            preferred_letter=self.letter, current_letter=current, target_letter=current or self.letter,
            letter_occupant=['foreign'] if self.occupied else [],
            available=bool(current or not self.occupied), live=live,
        )

    def restore(self, runner, plan, deployment, letter):
        if self.occupied:
            raise ProductionError('Letter occupied at dispatch')
        self.runner.mutations.append('RESTORE_LETTER_' + letter)
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=letter))
        if self.fail_restore:
            raise OSError('Letter changed but native result was lost')
        return dict(changed=True)

    def confirmation(self):
        review = self.service.review_access()
        return RecoveryConfirmation(review, review.phrase)

    def state_bytes(self):
        return {p.name: p.read_bytes() for p in self.fixture.fixture.domain.root.glob('*.json')}

    def successful_previous_recovery(self):
        self.runner.change = lambda o: o
        self.fixture.detached()
        result = self.service.recover(self.fixture.confirmation())
        self.before = list(self.runner.mutations)
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
        return result

    def test_clean_attached_array_offers_readonly_access_plan_without_prior_recovery(self):
        before = self.state_bytes()
        self.assertFalse(self.service.path.exists())
        observed = self.service.inspect()
        self.assertEqual(observed['status'], 'ACCESS REQUIRED')
        self.assertEqual(observed['blockers'], [])
        self.assertTrue(observed['access_ready'])
        self.assertEqual(len(observed['member_proof']), 4)
        confirmation = self.confirmation()
        self.assertTrue(confirmation.review.payload['completion']['access_only'])
        self.assertEqual(confirmation.review.payload['completion']['pending_operation_ids'], [])
        self.assertEqual(confirmation.review.payload['identities'], self.original['identities'])
        self.assertEqual(confirmation.review.payload['volume_access']['target_letter'], self.letter)
        self.assertEqual(self.state_bytes(), before)
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()

    def test_access_keeps_distinct_typed_confirmation_and_cannot_dispatch_attachment(self):
        confirmation = self.confirmation()
        suffix = confirmation.review.payload['deployment_id'][:8].upper()
        self.assertEqual(confirmation.phrase, 'RESTORE ARRAY ACCESS ' + suffix)
        for phrase in ('YES', 'RECOVER EXISTING ARRAY ' + suffix, 'CONTINUE EXISTING ARRAY ' + suffix):
            with self.subTest(phrase=phrase), self.assertRaises(ProductionError):
                self.service.restore_access(RecoveryConfirmation(confirmation.review, phrase))
        with self.assertRaises(ProductionError):
            self.service.recover(confirmation)
        with self.assertRaises(ProductionError):
            self.service.continue_recovery(confirmation)
        for field in ('access_only', 'preserved_attachment'):
            tampered = confirmation.review.payload
            if field == 'access_only':
                tampered['completion']['access_only'] = 1
            else:
                tampered['completion']['preserved']['1']['attached'] = 1
            review = type(confirmation.review)(json.dumps(tampered, sort_keys=True))
            with self.subTest(numeric_authorization=field), self.assertRaises(ProductionError):
                self.service.restore_access(RecoveryConfirmation(review, confirmation.phrase))
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()

    def test_access_only_restores_letter_and_records_a_valid_durable_receipt(self):
        history = copy.deepcopy(self.journal.load()['operations'])
        result = self.service.restore_access(self.confirmation())
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertTrue(result['completed_from']['access_only'])
        self.assertEqual(result['completed_from']['pending_operation_ids'], [])
        self.assertEqual(self.runner.mutations[len(self.before):], ['RESTORE_LETTER_' + self.letter])
        self.restore_mock.assert_called_once()
        self.assertEqual(len(result['actions']), 1)
        self.assertEqual(result['actions'][0]['volume_id'], self.original['identities']['volume_id'])
        summary = self.journal.summary()
        self.assertEqual(summary['status'], 'CLEAR')
        record = summary['operations'][result['operation_id']]
        self.assertEqual(record['status'], 'SUCCEEDED')
        self.assertEqual(record['operation_type'], 'ArrayRecoveryService.restore_access')
        self.assertEqual(record['postcondition'], result)
        self.assertEqual([s['command'] for s in record['steps']], ['RESTORE_EXISTING_VOLUME_LETTER_' + self.letter])
        for identifier, prior in history.items():
            self.assertEqual(summary['operations'][identifier], prior)
        restarted = ArrayRecoveryService(self.fixture.fixture.service)
        self.assertEqual(restarted.inspect()['status'], 'RECOVERED')

    def test_previous_successful_recovery_is_preserved_and_allows_new_access_plan(self):
        previous = self.successful_previous_recovery()
        history = copy.deepcopy(self.journal.load()['operations'])
        before = self.state_bytes()
        self.assertTrue(self.service.inspect()['access_ready'])
        confirmation = self.confirmation()
        self.assertTrue(confirmation.review.payload['completion']['access_only'])
        self.assertEqual(confirmation.review.payload['completion']['pending_operation_ids'], [])
        self.assertEqual(self.state_bytes(), before)
        result = self.service.restore_access(confirmation)
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(result['previous_recovery'], previous)
        self.assertEqual(self.runner.mutations[len(self.before):], ['RESTORE_LETTER_' + self.letter])
        summary = self.journal.summary()
        self.assertEqual(summary['status'], 'CLEAR')
        for identifier, prior in history.items():
            self.assertEqual(summary['operations'][identifier], prior)

    def test_completed_access_allows_a_later_boots_new_separately_confirmed_plan(self):
        first = self.service.restore_access(self.confirmation())
        self.runner.boot_time = lambda: 'later-clean-boot-with-existing-attachments'
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
        restarted = ArrayRecoveryService(self.fixture.fixture.service)
        self.assertTrue(restarted.inspect()['access_ready'])
        review = restarted.review_access()
        self.assertTrue(review.payload['completion']['access_only'])
        second = restarted.restore_access(RecoveryConfirmation(review, review.phrase))
        self.assertNotEqual(first['operation_id'], second['operation_id'])
        self.assertEqual(self.journal.summary()['status'], 'CLEAR')
        self.assertEqual(restarted.inspect()['status'], 'RECOVERED')

    def test_occupied_preferred_letter_blocks_review_and_never_takes_the_letter(self):
        self.occupied = True
        observed = self.service.inspect()
        self.assertFalse(observed.get('access_ready', False))
        with self.assertRaises(ProductionError):
            self.service.review_access()
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()

    def test_letter_becoming_occupied_after_review_blocks_before_dispatch(self):
        confirmation = self.confirmation()
        self.occupied = True
        with self.assertRaises(ProductionError):
            self.service.restore_access(confirmation)
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()

    def test_changed_valid_letter_is_retained_without_offering_reattachment(self):
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter='Q'))
        observed = self.service.inspect()
        self.assertEqual(observed['status'], 'RECOVERED')
        self.assertEqual(observed['live']['volume']['letter'], 'Q')
        self.assertFalse(observed.get('access_ready', False))
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()

    def test_boot_attachment_or_storage_jobs_change_after_review_blocks_before_write(self):
        confirmation = self.confirmation()
        cases = (
            patch.object(self.runner, 'boot_time', return_value='unreviewed-boot'),
            patch.object(self.runner, 'rediscover_attachment', side_effect=ProductionError('Attachment changed')),
            patch.object(self.runner, 'no_storage_jobs', return_value=False),
        )
        for index, change in enumerate(cases):
            with self.subTest(change=index), change, self.assertRaises((ProductionError, OSError)):
                self.service.restore_access(confirmation)
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()

    def test_recovery_state_revision_change_after_review_blocks_before_write(self):
        confirmation = self.confirmation()
        StateFile(self.service.path).commit(self.service.load())
        with self.assertRaises((ProductionError, OSError)):
            self.service.restore_access(confirmation)
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()

    def test_deployment_state_revision_change_after_review_blocks_before_write(self):
        confirmation = self.confirmation()
        state = self.fixture.fixture.service.store.load()
        StateFile(self.fixture.fixture.service.store.path).commit(state)
        with self.assertRaises((ProductionError, OSError)):
            self.service.restore_access(confirmation)
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()

    def test_unrelated_incomplete_mutation_never_gets_bypassed_by_access_only(self):
        journal = self.journal.load()
        record = copy.deepcopy(journal['operations'][self.original['operation_id']])
        record.update(operation_id='unrelated-operation', operation_type='UnrelatedService.mutate',
                      status='NEEDS_REVIEW', postcondition=None, exception='Unknown native outcome', steps=[])
        journal['operations'][record['operation_id']] = record
        StateFile(self.journal.path).commit(journal)
        observed = self.service.inspect()
        self.assertEqual(observed['status'], 'RECOVERY REQUIRED')
        self.assertFalse(observed.get('access_ready', False))
        with self.assertRaises(ProductionError):
            self.service.review_access()
        self.assertEqual(self.runner.mutations, self.before)

    def test_uncertain_prior_attachment_cannot_be_adopted_as_clean_access_only(self):
        self.runner.change = lambda o: o
        self.fixture.detached()
        confirmation = self.fixture.confirmation()
        self.runner.fault = 'ATTACH_SLOT_1'
        with self.assertRaises(RuntimeError):
            self.service.recover(confirmation)
        self.runner.native.attached = {m['path'] for m in self.original['authorized']['members'].values()}
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
        before = list(self.runner.mutations)
        restarted = ArrayRecoveryService(self.fixture.fixture.service)
        observed = restarted.inspect()
        self.assertEqual(observed['status'], 'RECOVERY REQUIRED')
        self.assertFalse(observed.get('access_ready', False))
        with self.assertRaises(ProductionError):
            restarted.review_access()
        self.assertEqual(self.runner.mutations, before)
        self.restore_mock.assert_not_called()

    def test_letter_appearing_after_intent_is_not_adopted_as_our_mutation(self):
        confirmation = self.confirmation()
        observe = self.service._observe
        calls = 0
        def intervening(runner, allowed=None):
            nonlocal calls
            calls += 1
            if calls == 3:
                self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter='Q'))
            return observe(runner, allowed)
        with patch.object(self.service, '_observe', side_effect=intervening), self.assertRaises(ProductionError):
            self.service.restore_access(confirmation)
        self.assertEqual(self.runner.mutations, self.before)
        self.restore_mock.assert_not_called()
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(ArrayRecoveryService(self.fixture.fixture.service).inspect()['status'], 'RECOVERY REQUIRED')

    def test_uncertain_letter_outcome_survives_restart_without_false_recovered_state(self):
        self.fail_restore = True
        with self.assertRaisesRegex(OSError, 'native result was lost'):
            self.service.restore_access(self.confirmation())
        self.assertEqual(self.runner.mutations[len(self.before):], ['RESTORE_LETTER_' + self.letter])
        restarted = ArrayRecoveryService(self.fixture.fixture.service)
        self.assertEqual(restarted.inspect()['status'], 'RECOVERY REQUIRED')
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        with self.assertRaises(ProductionError):
            restarted.review_access()
        self.restore_mock.assert_called_once()

    def test_terminal_receipt_save_failure_never_becomes_recovered_after_restart(self):
        confirmation = self.confirmation()
        save = Receipt.save
        def fail(receipt):
            if (receipt.record['operation_type'] == 'ArrayRecoveryService.restore_access'
                    and receipt.record['status'] == 'SUCCEEDED'):
                raise OSError('terminal access receipt failed')
            return save(receipt)
        with patch.object(Receipt, 'save', fail), self.assertRaises(OSError):
            self.service.restore_access(confirmation)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(ArrayRecoveryService(self.fixture.fixture.service).inspect()['status'], 'RECOVERY REQUIRED')

    def test_failed_final_ntfs_verification_cannot_publish_success(self):
        confirmation = self.confirmation()
        def invalid(*args):
            self.runner.mutations.append('RESTORE_LETTER_' + self.letter)
            self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=self.letter, filesystem='RAW'))
            return dict(changed=True)
        with patch('usb_array_manager.services.recovery_volume_access.restore_letter', side_effect=invalid), self.assertRaises(ProductionError):
            self.service.restore_access(confirmation)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(self.service.load()['recovery']['status'], 'RECOVERY REQUIRED')

    def test_missing_success_receipt_revokes_recovered_state(self):
        result = self.service.restore_access(self.confirmation())
        state = self.journal.load()
        state['operations'].pop(result['operation_id'])
        StateFile(self.journal.path).commit(state)
        self.assertEqual(ArrayRecoveryService(self.fixture.fixture.service).inspect()['status'], 'RECOVERY REQUIRED')

    def test_missing_original_deployment_receipt_revokes_access_success(self):
        self.service.restore_access(self.confirmation())
        state = self.journal.load()
        state['operations'].pop(self.original['operation_id'])
        StateFile(self.journal.path).commit(state)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(ArrayRecoveryService(self.fixture.fixture.service).inspect()['status'], 'RECOVERY REQUIRED')

    def test_missing_previous_successful_recovery_receipt_revokes_access_success(self):
        previous = self.successful_previous_recovery()
        self.service.restore_access(self.confirmation())
        state = self.journal.load()
        state['operations'].pop(previous['operation_id'])
        StateFile(self.journal.path).commit(state)
        self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertEqual(ArrayRecoveryService(self.fixture.fixture.service).inspect()['status'], 'RECOVERY REQUIRED')

    def test_changed_verified_letter_step_evidence_revokes_the_terminal_receipt(self):
        result = self.service.restore_access(self.confirmation())
        original = copy.deepcopy(self.journal.load()['operations'][result['operation_id']])
        for field in ('verified_step', 'numeric_authorization'):
            with self.subTest(changed_evidence=field):
                state = self.journal.load()
                record = copy.deepcopy(original)
                if field == 'verified_step':
                    record['steps'][0]['result']['postcondition']['volume']['id'] = 'foreign-volume'
                else:
                    authorized = json.loads(record['authorized_identity_snapshot']['review']['payload_json'])
                    authorized['completion']['preserved']['1']['attached'] = 1
                    record['authorized_identity_snapshot']['review']['payload_json'] = json.dumps(authorized, sort_keys=True)
                state['operations'][result['operation_id']] = record
                StateFile(self.journal.path).commit(state)
                self.assertEqual(self.journal.summary()['status'], 'NEEDS_REVIEW')
                self.assertEqual(ArrayRecoveryService(self.fixture.fixture.service).inspect()['status'], 'RECOVERY REQUIRED')
