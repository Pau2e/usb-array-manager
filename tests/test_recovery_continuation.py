import copy
import json
import unittest
from unittest.mock import patch, Mock

import test_array_recovery as recovery
from usb_array_manager.services.array_recovery import RecoveryConfirmation, ArrayRecoveryService
from usb_array_manager.services.recovery_continuation import validate_attach_jobs, verified_prefix, resolved_recovery_continuations
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.state_file import StateFile, StateError
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.storage_deployment_windows import WindowsDeploymentRunner


def job(plan, identities):
    return dict(id='job-id', object_id='job-object', name=plan['mirror_name']+'-Repair', state='Suspended',
                operational=['OK'],percent=0,error=40000,description=None,background=True,processed=0,total=2147483648,
                mirrors=[dict(id=identities['mirror_id'],pool_ids=[identities['pool_id']])])


class JobPolicyTests(unittest.TestCase):
    def test_native_job_associations_are_readonly_and_global_gate_is_preserved(self):
        plan=dict(mirror_name='known-mirror',geometry=dict(resiliency='Mirror',copies=2,columns=2,provisioning='Fixed')); ids=dict(pool_id='pool',mirror_id='mirror')
        runner=object.__new__(WindowsDeploymentRunner)
        runner.no_storage_jobs=Mock(return_value=True)
        runner._query=Mock(return_value=[job(plan,ids)])
        self.assertEqual(runner.recovery_attach_jobs(plan,ids),dict(mode='QUIET',jobs=[]))
        runner._query.assert_not_called()
        runner.no_storage_jobs.return_value=False
        self.assertEqual(runner.recovery_attach_jobs(plan,ids)['mode'],'OWN_SUSPENDED_REPAIR')
        query=runner._query.call_args
        self.assertEqual(query.kwargs,{})
        self.assertIn('Get-VirtualDisk -StorageJob $j',query.args[0])
        self.assertIn('Get-StoragePool',query.args[0])
        for forbidden in ('Repair-', 'Resume-', 'Stop-', 'New-', 'Remove-', 'Set-'):
            self.assertNotIn(forbidden,query.args[0])
        self.assertIs(runner.no_storage_jobs(),False)

    def test_only_exact_associated_suspended_job_can_authorize_original_attachment(self):
        plan=dict(mirror_name='known-mirror',geometry=dict(resiliency='Mirror',copies=2,columns=2,provisioning='Fixed')); ids=dict(pool_id='pool',mirror_id='mirror')
        good=job(plan,ids)
        self.assertEqual(validate_attach_jobs([good],plan,ids)['mode'],'OWN_SUSPENDED_REPAIR')
        for field,values in {
            'id':('',None), 'object_id':('',None), 'name':('foreign-Repair',), 'state':('Running','Completed','Failed',None),
            'operational':(['Error'],[],None), 'percent':(1,None,'0',False), 'error':(0,1,None,'40000',True),
            'description':('error',), 'background':(False,None), 'processed':(1,None,'0'), 'total':(0,None,'1'),
            'mirrors':([], [dict(id='foreign',pool_ids=['pool'])], [dict(id='mirror',pool_ids=['foreign'])]),
        }.items():
            for value in values:
                with self.subTest(field=field,value=value):
                    bad=copy.deepcopy(good);bad[field]=value
                    with self.assertRaises(ProductionError):validate_attach_jobs([bad],plan,ids)
        for jobs in ([],[good,good],None):
            with self.assertRaises(ProductionError):validate_attach_jobs(jobs,plan,ids)


class RecoveryContinuationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=recovery.ArrayRecoveryTests();self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service=self.fixture.service;self.runner=self.fixture.runner
        self.journal=self.fixture.fixture.journal;self.d=self.fixture.d
        self.fixture.detached()
        self.runner.no_storage_jobs=lambda:len(self.runner.native.attached)!=3
        c=self.fixture.confirmation()
        with self.assertRaisesRegex(ProductionError,'Topology or storage jobs'):
            self.service.recover(c)
        self.old=copy.deepcopy(self.service.load()['recovery'])
        self.history=copy.deepcopy(self.journal.load()['operations'])
        self.jobs=job(self.d['authorized'],self.d['identities'])
        self.runner.recovery_attach_jobs=lambda p,i:(dict(mode='QUIET',jobs=[]) if self.runner.no_storage_jobs()
                                                    else validate_attach_jobs([self.jobs],p,i))

    def confirmation(self):
        review=self.service.review_continuation()
        return RecoveryConfirmation(review,review.phrase)

    def test_review_is_readonly_and_new_confirmation_attaches_only_remaining_slot(self):
        before=(self.service.path.read_bytes(),self.journal.path.read_bytes(),list(self.runner.mutations))
        c=self.confirmation()
        self.assertIn('CONTINUE EXISTING ARRAY',c.phrase)
        self.assertEqual(c.review.payload['continuation']['remaining'],['4'])
        self.assertEqual(before,(self.service.path.read_bytes(),self.journal.path.read_bytes(),self.runner.mutations))
        result=self.service.continue_recovery(c)
        self.assertEqual(self.runner.mutations[len(before[2]):],['ATTACH_SLOT_4'])
        self.assertEqual(result['status'],'RECOVERED')
        self.assertEqual(result['previous_recovery'],self.old)
        self.assertEqual(self.journal.summary()['status'],'CLEAR')
        for key,value in self.history.items():self.assertEqual(self.journal.load()['operations'][key],value)
        self.assertEqual(self.service.inspect()['status'],'RECOVERED')

    def test_failed_or_unverified_old_intent_is_never_accepted(self):
        for change in ('result','extra','action','snapshot'):
            with self.subTest(change=change):
                ops=copy.deepcopy(self.history);old=copy.deepcopy(self.old);r=ops[old['operation_id']]
                if change=='result':r['steps'][-1]['result']=None
                if change=='extra':r['steps'].append(copy.deepcopy(r['steps'][-1]))
                if change=='action':old['actions'][-1]['proof']['image_id']='foreign'
                if change=='snapshot':r['recovery_evidence']['recovery']['updated_at']='changed'
                with self.assertRaises(ProductionError):verified_prefix(old,ops,self.d)

    def test_changed_job_boot_state_or_source_after_review_blocks_before_attach(self):
        c=self.confirmation();before=list(self.runner.mutations)
        for field,value in (('state','Running'),('error',0),('processed',1)):
            original=self.jobs[field];self.jobs[field]=value
            with self.assertRaises(ProductionError):self.service.continue_recovery(c)
            self.jobs[field]=original
        with patch.object(self.runner,'boot_time',return_value='different'):
            with self.assertRaises(ProductionError):self.service.continue_recovery(c)
        state=self.service.load();StateFile(self.service.path).commit(state)
        with self.assertRaises(ProductionError):self.service.continue_recovery(c)
        self.assertEqual(self.runner.mutations,before)

    def test_missing_changed_or_unowned_prefix_never_reattached_or_adopted(self):
        self.runner.native.attached.remove(self.d['authorized']['members']['1']['path'])
        before=list(self.runner.mutations)
        with self.assertRaises(ProductionError):self.service.review_continuation()
        self.assertEqual(self.runner.mutations,before)

    def test_no_normal_recovery_path_can_use_continuation_authorization(self):
        c=self.confirmation();before=list(self.runner.mutations)
        with self.assertRaises(ProductionError):self.service.recover(c)
        with self.assertRaises(ProductionError):self.service.continue_recovery(RecoveryConfirmation(c.review,'YES'))
        mixed=c.review.payload;mixed['completion']={'unexpected':True}
        access=type(c.review)(json.dumps(mixed))
        with self.assertRaises(ProductionError):self.service.continue_recovery(RecoveryConfirmation(access,access.phrase))
        self.assertEqual(self.runner.mutations,before)

    def test_uncertain_last_attach_stays_pending_without_retry(self):
        c=self.confirmation();self.runner.fault='ATTACH_SLOT_4'
        with self.assertRaises(RuntimeError):self.service.continue_recovery(c)
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')
        state=self.service.load();state['recovery']=self.old;StateFile(self.service.path).commit(state)
        with self.assertRaises(ProductionError):self.service.review_continuation()

    def test_terminal_save_failure_does_not_resolve_old_receipt(self):
        c=self.confirmation();save=Receipt.save
        def fail(receipt):
            if receipt.record['operation_type']=='ArrayRecoveryService.continue_recovery' and receipt.record['status']=='SUCCEEDED':
                raise OSError('terminal save failed')
            return save(receipt)
        with patch.object(Receipt,'save',fail), self.assertRaises(OSError):self.service.continue_recovery(c)
        self.assertEqual(self.journal.summary()['status'],'NEEDS_REVIEW')
        self.assertNotIn(self.old['operation_id'],self.journal.summary()['resolved_operations'])

    def test_removed_or_tampered_source_after_success_revokes_recovered(self):
        self.service.continue_recovery(self.confirmation())
        with self.assertRaises(ProductionError):self.service.review_continuation()
        data=self.journal.load();data['operations'].pop(self.old['operation_id'])
        StateFile(self.journal.path).commit(data)
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')

    def test_proven_success_does_not_block_a_later_boots_new_confirmed_recovery(self):
        first=self.service.continue_recovery(self.confirmation())
        self.fixture.detached()
        self.runner.boot_time=lambda:'later-boot'
        with self.assertRaisesRegex(ProductionError,'Topology or storage jobs'):
            self.service.recover(self.fixture.confirmation())
        confirmation=self.confirmation()
        self.assertNotEqual(confirmation.review.payload['continuation']['operation_id'],self.old['operation_id'])
        self.assertEqual(confirmation.review.payload['continuation']['remaining'],['4'])
        second=self.service.continue_recovery(confirmation)
        self.assertEqual(second['status'],'RECOVERED')
        self.assertNotEqual(first['operation_id'],second['operation_id'])
        self.assertEqual(self.journal.summary()['status'],'CLEAR')

    def test_resolution_requires_full_final_job_identity_and_attachment_evidence(self):
        result=self.service.continue_recovery(self.confirmation())
        operations=self.journal.load()['operations']
        self.assertEqual(resolved_recovery_continuations(operations)[self.old['operation_id']],result['operation_id'])
        for field in ('quiet','identity','plan','intent','history'):
            with self.subTest(field=field):
                changed=copy.deepcopy(operations)
                record=changed[result['operation_id']]
                final=record['postcondition']['result']
                if field=='quiet':final['storage_jobs_quiet']=False
                if field=='identity':final['identities']['mirror_id']='foreign'
                if field=='plan':final['backend_plan']['label']='foreign'
                if field=='intent':record['steps'][0]['final_identity_proof']['slots']['4']['attachment']='ATTACHED'
                if field=='history':changed.pop(self.old['operation_id'])
                self.assertEqual(resolved_recovery_continuations(changed),{})

    def test_foreign_recovery_state_write_during_revalidation_blocks_before_intent(self):
        c=self.confirmation();before=list(self.runner.mutations)
        observe=self.service._observe;calls=0
        def edited(runner,allowed=None):
            nonlocal calls
            calls+=1
            if calls==2:
                StateFile(self.service.path).commit(self.service.load())
                self.foreign_state=self.service.path.read_bytes()
            return observe(runner,allowed)
        with patch.object(self.service,'_observe',side_effect=edited), self.assertRaisesRegex((ProductionError,StateError),'[Ss]tate.*changed'):
            self.service.continue_recovery(c)
        self.assertEqual(self.runner.mutations,before)
        self.assertEqual(self.service.path.read_bytes(),self.foreign_state)
        self.assertTrue(all(not r['steps'] for r in self.journal.load()['operations'].values()
                            if r['operation_type']=='ArrayRecoveryService.continue_recovery'))

    def test_unrelated_pending_operation_cannot_be_whitelisted(self):
        data=self.journal.load()
        foreign=copy.deepcopy(data['operations'][self.old['operation_id']])
        foreign['operation_id']='foreign-pending';foreign['operation_type']='UnrelatedService.write'
        data['operations']['foreign-pending']=foreign
        StateFile(self.journal.path).commit(data)
        with self.assertRaises(ProductionError):self.service.review_continuation()
        self.assertFalse(self.service.inspect().get('continuation_ready',False))

    def test_storage_job_wait_is_bounded_readonly_and_no_false_success(self):
        c=self.confirmation()
        self.runner.no_storage_jobs=lambda:False
        with patch('usb_array_manager.services.array_recovery.time.sleep'), self.assertRaisesRegex(ProductionError,'terminal state'):
            self.service.continue_recovery(c)
        self.assertEqual(self.service.load()['recovery']['status'],'RECOVERY REQUIRED')
        self.assertEqual(self.journal.summary()['status'],'NEEDS_REVIEW')

    def test_readonly_inspection_exposes_continuation_but_never_executes_it(self):
        before=list(self.runner.mutations)
        r=self.service.inspect()
        self.assertEqual(r['status'],'RECOVERY REQUIRED')
        self.assertTrue(r['continuation_ready'])
        self.assertEqual(self.runner.mutations,before)
