"""Completed-array log recovery uses the existing copy/replay adapter contract."""
import copy
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import test_array_recovery as recovery
import test_deployment_log_recovery as legacy
from usb_array_manager.services.array_log_recovery import ArrayLogHistory, ArrayLogReview
from usb_array_manager.services.array_recovery import ArrayRecoveryService
from usb_array_manager.services.deployment_log_recovery import LogRecoveryConfirmation, LogRecoveryReview
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.state_file import StateFile, StateError


class FakeArrayLogRunner(legacy.FakeLogRunner):
    def inspect_log_source(self, member):
        if self.changed or not self.dirty[str(member['slot'])]:raise ProductionError('Source identity/header changed')
        return dict(file_key=member['ownership']['file_key'],headers=dict(status='NONZERO_LOG_GUID'),physical_bytes=1024)

    def is_detached_recovery(self, member):
        return not self.attached and not self.fixture.runner.native.attached


class ArrayLogTests(unittest.TestCase):
    def setUp(self):
        self.fixture=recovery.ArrayRecoveryTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.service=self.fixture.service;self.runner=self.fixture.runner;self.d=self.fixture.d
        self.journal=self.fixture.fixture.journal
        self.fixture.detached()
        context=SimpleNamespace(members=self.d['authorized']['members'],runner=self.runner)
        self.logs=FakeArrayLogRunner(context)
        self.service.log_recovery_runner_factory=lambda:self.logs
        self.runner.verify_recovered=self.logs.verify_recovered
        owned=self.runner.assert_owned
        def dirty(member):
            if self.logs.dirty[str(member['slot'])]:raise ProductionError('Read-only VHDX inspection blocked: nonzero log GUID')
            return owned(member)
        self.runner.assert_owned=dirty

    def confirmation(self):
        review=self.service.review_logs()
        return LogRecoveryConfirmation(review,review.phrase)

    def test_inspection_identifies_log_preparation_without_source_or_metadata_writes(self):
        before=self.journal.path.read_bytes()
        r=self.service.inspect()
        self.assertEqual(r['status'],'BLOCKED');self.assertTrue(r['log_recovery_ready'])
        self.assertFalse(self.logs.trials);self.assertFalse(self.logs.writes)
        self.assertEqual(before,self.journal.path.read_bytes())
        self.assertFalse(self.service.path.exists())

    def test_review_reuses_four_copy_proofs_and_keeps_sources_state_and_receipts_unchanged(self):
        before=(self.journal.path.read_bytes(),self.service.deployment.store.path.read_bytes())
        c=self.confirmation()
        self.assertIsInstance(c.review,ArrayLogReview)
        self.assertIn('RECOVER ARRAY VHDX LOGS',c.phrase)
        self.assertEqual(self.logs.trials,['1','2','3','4']);self.assertFalse(self.logs.writes)
        self.assertEqual(before,(self.journal.path.read_bytes(),self.service.deployment.store.path.read_bytes()))
        self.assertFalse(ArrayLogHistory(self.service.path.parent).path.exists())

    def test_confirmed_replay_does_not_attach_or_modify_original_deployment(self):
        history=copy.deepcopy(self.journal.load()['operations']);deployment=self.service.deployment.store.path.read_bytes()
        result=self.service.recover_logs(self.confirmation())
        self.assertEqual(result['status'],'LOGS RECOVERED')
        self.assertEqual(self.logs.writes,['REPLAY_LOG_SLOT_'+str(i) for i in range(1,5)])
        self.assertFalse(self.runner.native.attached)
        self.assertEqual(deployment,self.service.deployment.store.path.read_bytes())
        self.assertEqual(self.journal.summary()['status'],'CLEAR')
        self.assertEqual(self.service.inspect()['status'],'READY TO REATTACH')
        for key,value in history.items():self.assertEqual(self.journal.load()['operations'][key],value)
        with self.assertRaises(ProductionError):self.service.recover_logs(self.confirmation())

    def test_attach_after_log_preparation_still_requires_new_confirmation(self):
        c=self.confirmation();self.service.recover_logs(c)
        before=list(self.runner.mutations)
        with self.assertRaises(ProductionError):self.service.recover(c)
        self.assertEqual(self.runner.mutations,before)
        result=self.service.recover(self.fixture.confirmation())
        self.assertEqual(result['status'],'RECOVERED')
        self.assertEqual(self.journal.summary()['status'],'CLEAR')

    def test_replayed_bytes_must_remain_exact_until_separately_confirmed_attachment(self):
        self.service.recover_logs(self.confirmation())
        c=self.fixture.confirmation();before=list(self.runner.mutations)
        self.logs.changed=True
        with self.assertRaises(ProductionError):self.service.recover(c)
        self.assertEqual(self.runner.mutations,before)

    def test_log_byte_proofs_follow_a_later_last_member_continuation(self):
        self.service.recover_logs(self.confirmation())
        c=self.fixture.confirmation()
        self.runner.no_storage_jobs=lambda:len(self.runner.native.attached)!=3
        self.runner.recovery_attach_jobs=lambda *args:dict(mode='QUIET',jobs=[])
        with self.assertRaisesRegex(ProductionError,'Topology or storage jobs'):self.service.recover(c)
        review=self.service.review_continuation()
        self.assertEqual(review.payload['log_prepared'],c.review.payload['log_prepared'])
        self.logs.changed=True;before=list(self.runner.mutations)
        from usb_array_manager.services.array_recovery import RecoveryConfirmation
        with self.assertRaisesRegex(ProductionError,'bytes/native'):
            self.service.continue_recovery(RecoveryConfirmation(review,review.phrase))
        self.assertEqual(self.runner.mutations,before)

    def test_log_byte_proofs_allow_unchanged_last_member_to_attach_successfully(self):
        self.service.recover_logs(self.confirmation())
        c=self.fixture.confirmation()
        self.runner.no_storage_jobs=lambda:len(self.runner.native.attached)!=3
        self.runner.recovery_attach_jobs=lambda *args:dict(mode='QUIET',jobs=[])
        with self.assertRaisesRegex(ProductionError,'Topology or storage jobs'):self.service.recover(c)
        review=self.service.review_continuation()
        from usb_array_manager.services.array_recovery import RecoveryConfirmation
        result=self.service.continue_recovery(RecoveryConfirmation(review,review.phrase))
        self.assertEqual(result['status'],'RECOVERED')
        self.assertEqual(self.journal.summary()['status'],'CLEAR')

    def test_wrong_phrase_and_legacy_review_never_authorize_new_replay(self):
        c=self.confirmation()
        with self.assertRaises(ProductionError):self.service.recover_logs(replace(c,phrase='REPLAY VHDX LOGS 1234'))
        old_review=LogRecoveryReview(c.review.payload_json)
        old=LogRecoveryConfirmation(old_review,old_review.phrase)
        with self.assertRaises(ProductionError):self.service.recover_logs(old)
        self.assertFalse(self.logs.writes)

    def test_copy_failure_or_changed_backup_and_source_stop_before_any_original_write(self):
        self.logs.copy_fault='4'
        with self.assertRaises(ProductionError):self.service.review_logs()
        self.logs.copy_fault=None;c=self.confirmation()
        for field in ('changed','backup_changed'):
            setattr(self.logs,field,True)
            with self.assertRaises(ProductionError):self.service.recover_logs(c)
            setattr(self.logs,field,False)
        self.assertFalse(self.logs.writes)
        self.assertFalse(ArrayLogHistory(self.service.path.parent).path.exists())

    def test_boot_topology_jobs_or_attached_images_after_review_block_before_write(self):
        c=self.confirmation()
        for method,value in (('boot_time','other-boot'),('no_storage_jobs',False),('environment',dict(subsystem_id='foreign',pools=[]))):
            with patch.object(self.runner,method,return_value=value),self.assertRaises(ProductionError):self.service.recover_logs(c)
        self.logs.attached=True
        with self.assertRaises(ProductionError):self.service.recover_logs(c)
        self.assertFalse(self.logs.writes)

    def test_physical_replacement_after_review_blocks_before_write(self):
        c=self.confirmation();devices=self.fixture.fixture.domain.devices
        with patch.object(self.service.production,'detector',return_value=[replace(devices[0],serial_number='FOREIGN'),*devices[1:]]):
            with self.assertRaises(RuntimeError):self.service.recover_logs(c)
        self.assertFalse(self.logs.writes)

    def test_foreign_journal_revision_after_intent_blocks_before_original_write(self):
        from usb_array_manager.services.mutation_receipts import mutation_step
        c=self.confirmation()
        def changed(*args):
            mutation_step(*args)
            StateFile(self.journal.path).commit(self.journal.load())
        with patch('usb_array_manager.services.array_log_recovery.mutation_step',side_effect=changed),self.assertRaises(StateError):
            self.service.recover_logs(c)
        self.assertFalse(self.logs.writes)
        self.assertEqual(self.journal.summary()['status'],'NEEDS_REVIEW')

    def test_failure_after_each_source_replay_stays_pending_across_restart(self):
        for slot in ('1','2','3','4'):
            with self.subTest(slot=slot):
                f=ArrayLogTests();f.setUp()
                try:
                    c=f.confirmation();f.logs.fault=slot
                    with self.assertRaises(RuntimeError):f.service.recover_logs(c)
                    self.assertEqual(f.journal.summary()['status'],'NEEDS_REVIEW')
                    self.assertEqual(f.service.load()['recovery']['status'],'RECOVERY REQUIRED')
                    restarted=ArrayRecoveryService(f.service.deployment);restarted.log_recovery_runner_factory=lambda:f.logs
                    count=len(f.logs.writes)
                    with self.assertRaises(ProductionError):restarted.review_logs()
                    self.assertEqual(len(f.logs.writes),count)
                finally:f.doCleanups()

    def test_lost_log_history_never_silently_becomes_success(self):
        self.service.recover_logs(self.confirmation())
        data=ArrayLogHistory(self.service.path.parent).load();data['operations'].clear()
        StateFile(ArrayLogHistory(self.service.path.parent).path).commit(data)
        with self.assertRaises(StateError):self.journal.summary()
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')

    def test_terminal_receipt_failure_cannot_unlock_attachment(self):
        c=self.confirmation();save=Receipt.save
        def fail(receipt):
            if receipt.record['operation_type']=='ArrayRecoveryService.recover_logs' and receipt.record['status']=='SUCCEEDED':
                raise OSError('terminal save failed')
            return save(receipt)
        with patch.object(Receipt,'save',fail),self.assertRaises(OSError):self.service.recover_logs(c)
        self.assertEqual(self.journal.summary()['status'],'NEEDS_REVIEW')
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')

    def test_completed_cycle_does_not_reset_old_history_on_later_reboot(self):
        first=self.service.recover_logs(self.confirmation())
        self.service.recover(self.fixture.confirmation());self.fixture.detached()
        self.logs.dirty={s:True for s in self.logs.dirty};self.runner.boot_time=lambda:'later-boot'
        second=self.service.recover_logs(self.confirmation())
        self.assertNotEqual(first['operation_id'],second['operation_id'])
        self.assertEqual(len(ArrayLogHistory(self.service.path.parent).load()['operations']),2)
        self.assertEqual(self.journal.summary()['status'],'CLEAR')
