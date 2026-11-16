import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_recovery_continuation as continuation
import test_array_recovery as recovery
from usb_array_manager.services.array_recovery import ArrayRecoveryService, RecoveryReview
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.recovery_completion import (
    completion_source, resolved_recovery_completions, validated_recovery_completions,
)


class RecoveryCompletionEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = continuation.RecoveryContinuationTests()
        fixture.setUp()
        try:
            fixture.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
            with patch('usb_array_manager.services.array_recovery.time.sleep'):
                try:
                    fixture.service.continue_recovery(fixture.confirmation())
                except ProductionError:
                    pass
                else:
                    raise AssertionError('The unlettered final volume must not publish a successful recovery.')
            cls.previous = copy.deepcopy(fixture.service.load()['recovery'])
            cls.operations = copy.deepcopy(fixture.journal.load()['operations'])
            cls.deployment = copy.deepcopy(fixture.d)
            fixture.runner.change = lambda o: o
            cls.live = fixture.runner.snapshot(cls.deployment['authorized'], cls.deployment)
        finally:
            fixture.doCleanups()

    def valid_completion(self, *, lettered=False):
        operations = copy.deepcopy(self.operations)
        source = completion_source(self.previous, operations, self.deployment)
        auth = copy.deepcopy(self.previous['authorized'])
        auth.pop('continuation', None)
        auth.pop('recovery_jobs', None)
        auth.update(status='RECOVERED' if lettered else 'ACCESS REQUIRED', blockers=[], history_blockers=[],
                    completion=source, member_proof=source['preserved'], live=copy.deepcopy(self.live))
        for row in auth['slots'].values():
            row['attachment'] = 'ATTACHED'
        if not lettered:
            auth['live']['volume']['letter'] = ''
        letter = self.live['volume']['letter']
        auth['volume_access'] = dict(preferred_letter=letter, target_letter=letter,
                                     current_letter=letter if lettered else '', available=True, live=auth['live'])
        auth['binding'] = ArrayRecoveryService._binding(auth)
        final = copy.deepcopy(auth)
        final.update(status='RECOVERED', live=copy.deepcopy(self.live), storage_jobs_quiet=True)
        identifier = 'verified-access-restoration'
        command_result = dict(letter=letter, volume_id=self.deployment['identities']['volume_id'])
        actions = [] if lettered else [dict(command_result, proof=final['live'])]
        result = dict(operation_id=identifier, status='RECOVERED', authorized=auth, source=auth['source'],
                      completed_from=source, previous_recovery=self.previous, deployment_snapshot=self.deployment,
                      actions=actions, result=final)
        original = operations[self.previous['operation_id']]
        result.update({k: original[k] for k in ('session_id', 'app_version', 'git_revision')})
        steps = [] if lettered else [dict(command='RESTORE_EXISTING_VOLUME_LETTER_' + letter,
            final_identity_proof=copy.deepcopy(auth),
            result=dict(status='VERIFIED', command_result=command_result, postcondition=final['live']))]
        record = dict(original, operation_id=identifier, operation_type='ArrayRecoveryService.restore_access',
                      status='SUCCEEDED', postcondition=result, steps=steps, exception=None, traceback=None,
                      authorized_identity_snapshot=dict(review=dict(payload_json=json.dumps(auth)),
                                                        phrase=RecoveryReview(json.dumps(auth)).phrase))
        operations[identifier] = record
        return operations, source, identifier

    def test_verified_final_attach_can_be_reconciled_without_changing_old_records(self):
        before = copy.deepcopy(self.operations)
        source = completion_source(self.previous, self.operations, self.deployment)
        self.assertEqual(len(source['pending_operation_ids']), 2)
        self.assertEqual(set(source['preserved']), {'1', '2', '3', '4'})
        self.assertEqual(source['source'], self.previous['source'])
        self.assertEqual(self.operations, before)

    def test_uncertain_extra_missing_or_changed_last_intent_is_rejected(self):
        for field in ('result', 'extra', 'action', 'exception', 'snapshot', 'source', 'phrase', 'original'):
            with self.subTest(field=field):
                operations = copy.deepcopy(self.operations)
                previous = copy.deepcopy(self.previous)
                record = operations[previous['operation_id']]
                if field == 'result': record['steps'][0]['result'] = None
                if field == 'extra': record['steps'].append(copy.deepcopy(record['steps'][0]))
                if field == 'action': previous['actions'][0]['proof']['image_id'] = 'foreign'
                if field == 'exception': record['exception'] = previous['exception'] = 'Uncertain native attach'
                if field == 'snapshot': record['recovery_evidence']['recovery']['status'] = 'RECOVERED'
                if field == 'source': previous['source']['state_revision'] = 'changed'
                if field == 'phrase': record['authorized_identity_snapshot']['phrase'] = 'YES'
                if field == 'original': operations.pop(previous['continued_from']['operation_id'])
                with self.assertRaises(ProductionError): completion_source(previous, operations, self.deployment)

    def test_mount_receipt_resolves_both_pending_ids_only_after_strict_final_proof(self):
        operations, source, identifier = self.valid_completion()
        expected = {i: identifier for i in source['pending_operation_ids']}
        self.assertEqual(resolved_recovery_completions(operations), expected)
        for i in source['pending_operation_ids']:
            self.assertEqual(operations[i], self.operations[i])

    def test_conflicting_valid_completions_cannot_both_resolve_the_same_pending_history(self):
        from usb_array_manager.services.mutation_receipts import MutationJournal

        operations, source, first = self.valid_completion()
        second = 'conflicting-second-access-completion'
        duplicate = copy.deepcopy(operations[first])
        duplicate['operation_id'] = duplicate['postcondition']['operation_id'] = second
        operations[second] = duplicate
        self.assertEqual(set(validated_recovery_completions(operations)), {first, second})
        before = copy.deepcopy(operations)
        with tempfile.TemporaryDirectory(prefix='synthetic-conflicting-access-') as folder:
            journal = MutationJournal(Path(folder) / 'mutation_operations.json')
            with patch.object(journal, 'load', return_value={'schema_version': 1, 'operations': operations}):
                summary = journal.summary()
        self.assertEqual(summary['status'], 'NEEDS_REVIEW')
        self.assertIn(first, {r['operation_id'] for r in summary['pending']})
        self.assertEqual(summary['resolved_operations'], {i: second for i in source['pending_operation_ids']})
        self.assertEqual(operations, before)

    def test_already_mounted_verification_has_zero_mutation_steps_or_actions(self):
        operations, source, identifier = self.valid_completion(lettered=True)
        self.assertEqual(resolved_recovery_completions(operations), {i: identifier for i in source['pending_operation_ids']})
        operations[identifier]['steps'] = [dict(command='unexpected')]
        self.assertEqual(resolved_recovery_completions(operations), {})

    def test_no_false_recovered_with_incomplete_foreign_unmounted_or_nonterminal_evidence(self):
        for field in ('status', 'unmounted', 'geometry', 'quiet', 'source', 'boot', 'proof', 'intent', 'result',
                      'extra', 'action', 'authorization', 'normal-phrase', 'history', 'available', 'foreign-volume'):
            with self.subTest(field=field):
                operations, source, identifier = self.valid_completion()
                record = operations[identifier]
                outcome = record['postcondition']
                final = outcome['result']
                if field == 'status': record['status'] = 'MUTATING'
                if field == 'unmounted': final['live']['volume']['letter'] = ''
                if field == 'geometry': final['live']['mirror']['columns'] = 1
                if field == 'quiet': final['storage_jobs_quiet'] = False
                if field == 'source': final['source']['state_revision'] = 'changed'
                if field == 'boot': final['boot_time'] = 'changed'
                if field == 'proof': final['member_proof']['4']['physical_unique_id'] = 'foreign'
                if field == 'intent': record['steps'][0]['final_identity_proof']['slots']['4']['attachment'] = 'DETACHED'
                if field == 'result': record['steps'][0]['result'] = None
                if field == 'extra': record['steps'].append(copy.deepcopy(record['steps'][0]))
                if field == 'action': outcome['actions'] = []
                if field == 'authorization': record['authorized_identity_snapshot']['phrase'] = 'YES'
                if field == 'normal-phrase': record['authorized_identity_snapshot']['phrase'] = 'RECOVER EXISTING ARRAY ' + outcome['authorized']['deployment_id'][:8].upper()
                if field == 'history': operations.pop(source['pending_operation_ids'][0])
                if field == 'available': outcome['authorized']['volume_access']['available'] = False
                if field == 'foreign-volume': record['steps'][0]['result']['command_result']['volume_id'] = 'foreign'
                self.assertEqual(resolved_recovery_completions(operations), {})

    def test_fully_verified_normal_recovery_can_finish_access_on_a_later_reboot(self):
        fixture = recovery.ArrayRecoveryTests()
        fixture.setUp()
        try:
            fixture.detached()
            fixture.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
            with self.assertRaises(ProductionError): fixture.service.recover(fixture.confirmation())
            previous = fixture.service.load()['recovery']
            operations = fixture.fixture.journal.load()['operations']
            source = completion_source(previous, operations, fixture.d)
            self.assertEqual(source['pending_operation_ids'], [previous['operation_id']])
            self.assertEqual(set(source['preserved']), {'1', '2', '3', '4'})
            operations[previous['operation_id']]['steps'][-1]['result'] = None
            with self.assertRaises(ProductionError): completion_source(previous, operations, fixture.d)
        finally:
            fixture.doCleanups()
