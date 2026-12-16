"""Existing-volume access uses real services with disposable fixture state."""
import copy
import unittest
from unittest.mock import patch

import test_recovery_continuation as continuation
from usb_array_manager.services.array_recovery import RecoveryConfirmation
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.storage_deployment import verify_observation


class RecoveryAccessTests(unittest.TestCase):
    def setUp(self):
        self.base=continuation.RecoveryContinuationTests();self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.service=self.base.service;self.runner=self.base.runner;self.journal=self.base.journal
        self.original=self.base.d
        self.letter=self.original['observed']['volume']['letter'].upper()
        confirmation=self.base.confirmation()
        self.runner.change=lambda o:dict(o,volume=dict(o['volume'],letter=''))
        with patch('usb_array_manager.services.array_recovery.time.sleep'), self.assertRaisesRegex(ProductionError,'no drive letter'):
            self.service.continue_recovery(confirmation)
        self.previous=copy.deepcopy(self.service.load()['recovery'])
        self.history=copy.deepcopy(self.journal.load()['operations'])
        self.before=list(self.runner.mutations)
        self.occupied=False;self.fail_restore=False
        self.addCleanup(patch.stopall)
        patch('usb_array_manager.services.recovery_volume_access.access_snapshot',side_effect=self.access).start()
        patch('usb_array_manager.services.recovery_volume_access.restore_letter',side_effect=self.restore).start()

    def access(self, runner, plan, deployment, *, live=None):
        live=runner.snapshot(plan,deployment) if live is None else live
        verify_observation(plan,deployment,live,'FINAL_VERIFIED',require_drive_letter=False)
        current=live['volume']['letter']
        return dict(preferred_letter=self.letter,current_letter=current,target_letter=current or self.letter,
                    letter_occupant=['foreign'] if self.occupied else [],available=bool(current or not self.occupied),live=live)

    def restore(self, runner, plan, deployment, letter):
        if self.occupied:raise ProductionError('Letter occupied at dispatch')
        self.runner.mutations.append('RESTORE_LETTER_'+letter)
        if self.fail_restore:raise OSError('uncertain native result')
        self.runner.change=lambda o:dict(o,volume=dict(o['volume'],letter=letter))
        return dict(changed=True)

    def confirmation(self):
        review=self.service.review_access()
        return RecoveryConfirmation(review,review.phrase)

    def test_unlettered_volume_is_distinguished_and_review_is_readonly(self):
        before=(self.service.path.read_bytes(),self.journal.path.read_bytes(),self.original)
        observed=self.service.inspect()
        self.assertTrue(observed['access_ready'])
        self.assertEqual(observed['live']['volume']['letter'],'')
        self.assertNotIn('The final healthy mounted NTFS volume is unproven.',observed['blockers'])
        confirmation=self.confirmation()
        self.assertIn('RESTORE ARRAY ACCESS',confirmation.phrase)
        self.assertEqual(self.runner.mutations,self.before)
        self.assertEqual(before,(self.service.path.read_bytes(),self.journal.path.read_bytes(),self.original))

    def test_restore_only_letter_and_resolve_both_receipts_with_full_final_proof(self):
        result=self.service.restore_access(self.confirmation())
        self.assertEqual(self.runner.mutations[len(self.before):],['RESTORE_LETTER_'+self.letter])
        self.assertEqual(result['status'],'RECOVERED')
        summary=self.journal.summary()
        self.assertEqual(summary['status'],'CLEAR')
        for identifier in result['completed_from']['pending_operation_ids']:
            self.assertEqual(summary['resolved_operations'][identifier],result['operation_id'])
        for identifier,record in self.history.items():self.assertEqual(summary['operations'][identifier],record)
        self.assertEqual(self.service.inspect()['status'],'RECOVERED')

    def test_completed_access_history_allows_next_boots_confirmed_continuation(self):
        completed=self.service.restore_access(self.confirmation())
        self.assertEqual(self.journal.summary()['status'],'CLEAR')
        self.assertEqual(self.journal.load()['operations'][self.previous['operation_id']]['status'],'NEEDS_REVIEW')
        self.base.fixture.detached()
        self.runner.boot_time=lambda:'later-boot-after-restored-access'
        with self.assertRaisesRegex(ProductionError,'Topology or storage jobs'):
            self.service.recover(self.base.fixture.confirmation())
        review=self.service.review_continuation()
        self.assertEqual(review.payload['continuation']['remaining'],['4'])
        result=self.service.continue_recovery(RecoveryConfirmation(review,review.phrase))
        self.assertEqual(result['status'],'RECOVERED')
        self.assertEqual(self.journal.summary()['status'],'CLEAR')
        for identifier,record in self.history.items():self.assertEqual(self.journal.load()['operations'][identifier],record)
        # Losing the real terminal completion receipt must revoke its old resolutions.
        data=self.journal.load();data['operations'].pop(completed['operation_id'])
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')
        with self.assertRaises(ProductionError):self.service.review_continuation()

    def test_old_phrase_or_normal_recovery_cannot_execute_access_authorization(self):
        c=self.confirmation()
        for phrase in ('YES','RECOVER EXISTING ARRAY '+c.review.payload['deployment_id'][:8].upper()):
            with self.assertRaises(ProductionError):self.service.restore_access(RecoveryConfirmation(c.review,phrase))
        with self.assertRaises(ProductionError):self.service.recover(c)
        self.assertEqual(self.runner.mutations,self.before)

    def test_occupied_letter_and_changed_state_boot_jobs_block_before_write(self):
        c=self.confirmation()
        self.occupied=True
        with self.assertRaises(ProductionError):self.service.restore_access(c)
        self.occupied=False
        with patch.object(self.runner,'boot_time',return_value='changed'), self.assertRaises(ProductionError):
            self.service.restore_access(c)
        with patch.object(self.runner,'no_storage_jobs',return_value=False), self.assertRaises(ProductionError):
            self.service.restore_access(c)
        StateFile(self.service.path).commit(self.service.load())
        with self.assertRaises(ProductionError):self.service.restore_access(c)
        self.assertEqual(self.runner.mutations,self.before)

    def test_already_correctly_lettered_finishes_readonly_without_reassignment(self):
        self.runner.change=lambda o:dict(o,volume=dict(o['volume'],letter='Q'))
        result=self.service.restore_access(self.confirmation())
        self.assertEqual(result['status'],'RECOVERED')
        self.assertEqual(result['actions'],[])
        self.assertEqual(self.runner.mutations,self.before)
        self.assertEqual(self.journal.summary()['status'],'CLEAR')

    def test_uncertain_letter_mutation_survives_restart_without_false_success(self):
        self.fail_restore=True
        with self.assertRaises(OSError):self.service.restore_access(self.confirmation())
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')
        self.assertEqual(self.journal.summary()['status'],'NEEDS_REVIEW')
        with self.assertRaises(ProductionError):self.service.review_access()

    def test_terminal_receipt_failure_keeps_all_original_history_pending(self):
        c=self.confirmation();save=Receipt.save
        def fail(receipt):
            if receipt.record['operation_type']=='ArrayRecoveryService.restore_access' and receipt.record['status']=='SUCCEEDED':
                raise OSError('terminal save failed')
            return save(receipt)
        with patch.object(Receipt,'save',fail), self.assertRaises(OSError):self.service.restore_access(c)
        self.assertEqual(self.journal.summary()['status'],'NEEDS_REVIEW')
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')

    def test_bad_original_history_and_changed_live_geometry_block_access_review(self):
        with patch.object(self.runner,'snapshot',side_effect=ProductionError('wrong mirror geometry')):
            with self.assertRaises(ProductionError):self.service.review_access()
        data=self.journal.load();data['operations'].pop(self.previous['continued_from']['operation_id'])
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(ProductionError):self.service.review_access()
        self.assertEqual(self.runner.mutations,self.before)

    def test_letter_appearing_after_intent_aborts_before_native_dispatch(self):
        confirmation=self.confirmation();observe=self.service._observe;calls=0
        def intervening(runner,allowed=None):
            nonlocal calls
            calls+=1
            if calls==3:self.runner.change=lambda o:dict(o,volume=dict(o['volume'],letter='Q'))
            return observe(runner,allowed)
        with patch.object(self.service,'_observe',side_effect=intervening), self.assertRaisesRegex(ProductionError,'immediately before'):
            self.service.restore_access(confirmation)
        self.assertEqual(self.runner.mutations,self.before)
        self.assertEqual(self.journal.summary()['status'],'NEEDS_REVIEW')

    def test_native_noop_is_not_adopted_as_our_authorized_mutation(self):
        c=self.confirmation()
        with patch('usb_array_manager.services.recovery_volume_access.restore_letter',return_value=dict(changed=False)), self.assertRaisesRegex(ProductionError,'cannot be adopted'):
            self.service.restore_access(c)
        self.assertEqual(self.runner.mutations,self.before)
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')

    def test_failed_final_volume_proof_cannot_publish_success(self):
        c=self.confirmation()
        def invalid(*args):
            self.runner.mutations.append('RESTORE_LETTER_'+self.letter)
            self.runner.change=lambda o:dict(o,volume=dict(o['volume'],letter=self.letter,filesystem='RAW'))
            return dict(changed=True)
        with patch('usb_array_manager.services.recovery_volume_access.restore_letter',side_effect=invalid), self.assertRaises(ProductionError):
            self.service.restore_access(c)
        self.assertEqual(self.journal.summary()['status'],'NEEDS_REVIEW')
        self.assertEqual(self.service.load()['recovery']['status'],'RECOVERY REQUIRED')

    def test_default_deployment_verifier_still_requires_letter_and_all_other_proofs(self):
        live=self.runner.snapshot(self.original['authorized'],self.original)
        with self.assertRaises(ProductionError):verify_observation(self.original['authorized'],self.original,live,'FINAL_VERIFIED')
        verify_observation(self.original['authorized'],self.original,live,'FINAL_VERIFIED',require_drive_letter=False)
        for field,value in (('id','foreign'),('filesystem','RAW'),('health','Warning'),('letter','??')):
            changed=copy.deepcopy(live);changed['volume'][field]=value
            with self.assertRaises(ProductionError):
                verify_observation(self.original['authorized'],self.original,changed,'FINAL_VERIFIED',require_drive_letter=False)
