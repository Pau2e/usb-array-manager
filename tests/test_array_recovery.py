"""Recovery exercises the production service on disposable fixture state only."""
import copy
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_storage_deployment as deployment
from usb_array_manager.services.array_recovery import ArrayRecoveryService, RecoveryConfirmation
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.application_logging import start_logging


class ArrayRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deployment.StorageDeploymentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.d = self.fixture.service.deploy(self.fixture.confirmation())
        self.runner = self.fixture.runner
        self.service = ArrayRecoveryService(self.fixture.service)
        self.original_mutations = list(self.runner.mutations)
        self.renumber = 100
        def rediscover(member, previous):
            if member['path'] not in self.runner.native.attached:
                raise ProductionError('Attachment disappeared')
            self.runner.native.assert_owned(member)
            slot = member['slot']
            return dict(previous, disk_number=self.renumber + slot,
                        physical_device_id=str(self.renumber + slot),
                        physical_object_id='current-object-' + str(slot),
                        device_path='current-native-' + str(slot))
        self.runner.rediscover_attachment = rediscover
        self.runner.capture_attachment = rediscover
        self.runner.validate_recovery_pool = lambda *args: None
        self.runner.no_storage_jobs = lambda: True

    def detached(self, except_slots=()):
        self.runner.native.attached = {m['path'] for s, m in self.d['authorized']['members'].items() if s in except_slots}

    def confirmation(self):
        review = self.service.review()
        return RecoveryConfirmation(review, review.phrase)

    def test_restart_all_attached_rediscovered_with_new_numbers_zero_writes(self):
        before = self.fixture.service.store.path.read_bytes()
        result = self.service.inspect()
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(result['member_proof']['1']['disk_number'], 101)
        self.assertEqual(self.runner.mutations, self.original_mutations)
        self.assertEqual(self.fixture.service.store.path.read_bytes(), before)
        self.assertFalse(self.service.path.exists())

    def test_reboot_detached_requires_confirmation_only_attaches_existing_four(self):
        self.detached()
        self.runner.boot_time = lambda: '2099-01-01T00:00:00+00:00'
        c = self.confirmation()
        self.assertEqual(self.runner.mutations, self.original_mutations)
        before = self.fixture.service.store.path.read_bytes()
        result = self.service.recover(c)
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations[len(self.original_mutations):], ['ATTACH_SLOT_' + str(i) for i in range(1,5)])
        self.assertEqual(self.fixture.service.store.path.read_bytes(), before)
        self.assertEqual(self.fixture.journal.summary()['status'], 'CLEAR')
        self.assertEqual(self.service.inspect()['status'], 'RECOVERED')

    def test_one_existing_attachment_is_proven_and_preserved(self):
        self.detached(('1',))
        result = self.service.recover(self.confirmation())
        self.assertEqual([a['slot'] for a in result['actions']], ['2','3','4'])
        self.assertEqual(self.runner.mutations[len(self.original_mutations):], ['ATTACH_SLOT_2','ATTACH_SLOT_3','ATTACH_SLOT_4'])

    def test_changed_letter_with_same_volume_identity_is_accepted_without_letter_writes(self):
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter='Q'))
        self.assertEqual(self.service.inspect()['live']['volume']['letter'], 'Q')
        self.assertEqual(self.runner.mutations, self.original_mutations)

    def test_physical_host_renumber_letter_and_port_change_keep_strong_identity(self):
        devices=self.fixture.domain.devices
        host=devices[0]
        changed=replace(host,disk_number=99,device_path=r'\\.\PhysicalDrive99',drive_letters=('Z:',),
                        location_paths=('new-port',),host_volumes=(replace(host.host_volumes[0],drive_letter='Z:'),))
        with patch.object(self.service.production,'detector',return_value=[changed,*devices[1:]]):
            result=self.service.inspect()
        self.assertEqual(result['status'],'RECOVERED',result['blockers'])
        self.assertEqual(self.runner.mutations,self.original_mutations)

    def test_missing_or_wrong_physical_member_never_attaches(self):
        self.detached()
        devices = self.fixture.domain.devices
        for current in (devices[1:], [replace(devices[0],serial_number='FOREIGN'),*devices[1:]]):
            with self.subTest(count=len(current)), patch.object(self.service.production,'detector',return_value=current):
                result = self.service.inspect()
                self.assertNotIn(result['status'], ('READY TO REATTACH','RECOVERED'))
                with self.assertRaises(ProductionError):self.service.review()
        self.assertEqual(self.runner.mutations, self.original_mutations)

    def test_missing_replaced_vhdx_and_wrong_attachment_fail_closed(self):
        for method in ('file_exists','assert_owned','rediscover_attachment'):
            with self.subTest(method=method):
                options = dict(return_value=False) if method == 'file_exists' else dict(side_effect=ProductionError('foreign identity'))
                with patch.object(self.runner,method,**options):
                    self.assertNotEqual(self.service.inspect()['status'],'RECOVERED')
        self.assertEqual(self.runner.mutations,self.original_mutations)

    def test_duplicate_current_attachment_addresses_fail_before_any_mutation(self):
        original=self.runner.rediscover_attachment
        def duplicate(member,previous):
            return dict(original(member,previous),physical_object_id='duplicate-object')
        with patch.object(self.runner,'rediscover_attachment',side_effect=duplicate):
            self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')
        self.assertEqual(self.runner.mutations,self.original_mutations)

    def test_state_or_boot_change_after_confirmation_aborts_without_attach(self):
        self.detached()
        c = self.confirmation()
        self.renumber += 1  # Not itself authoritative, but reviewed attached mappings bind any existing members.
        with patch.object(self.runner,'boot_time',return_value='changed'):
            with self.assertRaises(ProductionError):self.service.recover(c)
        state = self.fixture.service.store.load()
        self.fixture.service.store.save(state)
        with self.assertRaises(ProductionError):self.service.recover(c)
        self.assertEqual(self.runner.mutations,self.original_mutations)

    def test_recovery_state_revision_change_after_confirmation_aborts_before_intent(self):
        self.detached()
        c=self.confirmation()
        StateFile(self.service.path).commit(self.service.load())
        with self.assertRaises(ProductionError):self.service.recover(c)
        self.assertEqual(self.runner.mutations,self.original_mutations)
        self.assertIsNone(self.service.load()['recovery'])

    def test_changed_authorized_path_and_wrong_phrase_are_blocked(self):
        self.detached()
        c = self.confirmation()
        bad = c.review.payload
        bad['backend_plan']['members']['1']['path']='foreign.vhdx'
        for confirmation in (replace(c,phrase='YES'),RecoveryConfirmation(type(c.review)(json.dumps(bad)),c.phrase)):
            with self.assertRaises(ProductionError):self.service.recover(confirmation)
        self.assertEqual(self.runner.mutations,self.original_mutations)

    def test_failure_after_attach_survives_restart_and_never_replays(self):
        self.detached()
        c = self.confirmation()
        self.runner.fault = 'ATTACH_SLOT_1'
        with self.assertRaises(RuntimeError):self.service.recover(c)
        self.assertEqual(self.service.load()['recovery']['status'],'RECOVERY REQUIRED')
        self.assertEqual(ArrayRecoveryService(self.fixture.service).inspect()['status'],'RECOVERY REQUIRED')
        before=list(self.runner.mutations)
        with self.assertRaises(ProductionError):self.service.recover(c)
        self.assertEqual(self.runner.mutations,before)

    def test_terminal_receipt_failure_cannot_become_recovered_after_restart(self):
        self.detached()
        c = self.confirmation()
        save=Receipt.save
        def fail(receipt):
            if receipt.record['operation_type']=='ArrayRecoveryService.recover' and receipt.record['status']=='SUCCEEDED':
                raise OSError('terminal write failure')
            return save(receipt)
        with patch.object(Receipt,'save',fail), self.assertRaises(OSError):self.service.recover(c)
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')

    def test_disconnect_is_preparation_only_preserves_every_file(self):
        before = copy.deepcopy(self.fixture.domain.runner.files)
        result=self.service.prepare_disconnect()
        self.assertFalse(result['disconnect']['executable'])
        self.assertEqual(result['disconnect']['storage_mutations'],0)
        self.assertEqual(self.fixture.domain.runner.files,before)
        self.assertEqual(self.runner.mutations,self.original_mutations)

    def test_wrong_geometry_volume_or_unrelated_pool_membership_blocks(self):
        def wrong(o):o['mirror']['columns']=1; return o
        self.runner.change=wrong
        self.assertEqual(self.service.inspect()['status'],'DEGRADED')
        self.runner.change=lambda o:dict(o,volume=dict(o['volume'],id='wrong-volume'))
        self.assertEqual(self.service.inspect()['status'],'DEGRADED')
        self.runner.pools=[dict(id='foreign',member_ids=[self.d['member_proof']['1']['physical_unique_id']],virtual_ids=[])]
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')

    def test_unrelated_pool_preserved_and_no_unrequested_pool_commands(self):
        self.detached()
        self.runner.pools=[dict(id='foreign',name='unrelated',member_ids=['unrelated'],virtual_ids=[])]
        before=copy.deepcopy(self.runner.pools)
        self.service.recover(self.confirmation())
        self.assertEqual(self.runner.pools,before)
        self.assertTrue(all(c.startswith('ATTACH_SLOT_') for c in self.runner.mutations[len(self.original_mutations):]))

    def test_active_jobs_block_before_first_native_attach(self):
        self.detached()
        c=self.confirmation()
        self.runner.no_storage_jobs=lambda:False
        with self.assertRaises(ProductionError):self.service.recover(c)
        self.assertEqual(self.runner.mutations,self.original_mutations)

    def test_new_process_without_prior_recovery_receipt_is_blocked(self):
        self.detached(); result=self.service.recover(self.confirmation())
        journal=self.fixture.journal.load(); journal['operations'].pop(result['operation_id'])
        StateFile(self.fixture.journal.path).commit(journal)
        self.assertEqual(self.service.inspect()['status'],'RECOVERY REQUIRED')

    def test_inspection_uses_zero_mutating_commands_or_state_writes(self):
        with patch.object(self.runner,'attach',side_effect=AssertionError('attach forbidden')), \
                patch.object(self.runner,'mutate',side_effect=AssertionError('storage mutation forbidden')), \
                patch.object(StateFile,'commit',side_effect=AssertionError('state write forbidden')):
            self.assertEqual(self.service.inspect()['status'],'RECOVERED')
            self.assertFalse(self.service.prepare_disconnect()['disconnect']['executable'])

    def test_canpool_eligibility_change_does_not_change_attachment_ownership(self):
        proof=self.d['member_proof']['1']
        changed=dict(proof,can_pool=not proof['can_pool'])
        self.assertTrue(self.service._same_attachment(proof,changed))
        changed['physical_unique_id']='foreign'
        self.assertFalse(self.service._same_attachment(proof,changed))

    def test_logs_receipt_and_actions_share_operation_session(self):
        self.detached()
        session=start_logging(self.fixture.domain.root/'recovery-logs',install_hooks=False)
        self.addCleanup(session.close)
        result=self.service.recover(self.confirmation())
        record=self.fixture.journal.load()['operations'][result['operation_id']]
        self.assertEqual(record['session_id'],session.session_id)
        self.assertEqual(record['postcondition'],result)
        self.assertEqual(len(record['steps']),4)
        events=[json.loads(line) for line in session.events_path.read_text().splitlines()]
        receipt_events=[e for e in events if e['event_type']=='mutation_receipt' and e['operation_id']==result['operation_id']]
        self.assertTrue(receipt_events)
        self.assertTrue(all(e['session_id']==session.session_id for e in receipt_events))
        self.assertEqual(receipt_events[-1]['result'],'SUCCEEDED')
