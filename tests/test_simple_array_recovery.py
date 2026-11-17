"""New Simple arrays reuse recovery on disposable state and mocked disks only."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import test_storage_deployment as deployment
from test_recovery_continuation import job
from usb_array_manager.services.array_recovery import ArrayRecoveryService, RecoveryConfirmation
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.recovery_continuation import (
    require_recovery_job_profile, resolved_recovery_continuations, validate_attach_jobs,
)
from usb_array_manager.services.storage_deployment import DeploymentConfirmation, verify_observation
from usb_array_manager.services.storage_layout import SIMPLE


class SimpleDeploymentRunner(deployment.FakeDeploymentRunner):
    def snapshot(self, plan, state):
        change, self.change = self.change, lambda observation: observation
        try:
            observed = super().snapshot(plan, state)
        finally:
            self.change = change
        if observed['mirror']:
            observed['mirror'].update(resiliency='Simple', copies=1, columns=4,
                                      footprint=plan['size'])
        return change(observed)


class SimpleRepairPolicyTests(unittest.TestCase):
    def test_simple_cannot_authorize_mirror_repair_even_with_matching_job_ids(self):
        plan = dict(geometry=SIMPLE.geometry, mirror_name='USBStripe-known')
        identities = dict(pool_id='known-pool', mirror_id='known-simple-disk')
        evidence = job(plan, identities)
        with self.assertRaises(ProductionError):
            validate_attach_jobs([evidence], plan, identities)
        with self.assertRaises(ProductionError):
            require_recovery_job_profile(plan, dict(mode='OWN_SUSPENDED_REPAIR', jobs=[evidence]))
        require_recovery_job_profile(plan, dict(mode='QUIET', jobs=[]))

    def test_unknown_or_missing_layout_never_authorizes_suspended_repair(self):
        identities = dict(pool_id='pool', mirror_id='disk')
        for geometry in (None, dict(resiliency='Simple', copies=2, columns=2, provisioning='Fixed'),
                         dict(resiliency='Simple', copies=True, columns=4, provisioning='Fixed')):
            plan = dict(mirror_name='USBMirror-unknown')
            if geometry is not None:
                plan['geometry'] = geometry
            with self.subTest(geometry=geometry), self.assertRaises((ProductionError, ValueError)):
                validate_attach_jobs([job(plan, identities)], plan, identities)


class SimpleArrayRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = deployment.StorageDeploymentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.runner = SimpleDeploymentRunner(self.fixture.domain.runner)
        self.fixture.service.runner_factory = lambda: self.runner
        review = self.fixture.service.review(mode='Simple')
        self.deployed = self.fixture.service.deploy(DeploymentConfirmation(review, review.phrase))
        self.service = ArrayRecoveryService(self.fixture.service)
        self.before = list(self.runner.mutations)
        self.runner.no_storage_jobs = lambda: True
        self.runner.validate_recovery_pool = lambda *args: None
        self.runner.recovery_attach_jobs = Mock(side_effect=AssertionError('Simple cannot use the mirror job policy'))
        self.runner.rediscover_attachment = self.rediscover
        self.runner.capture_attachment = self.rediscover

    def rediscover(self, member, previous):
        if member['path'] not in self.runner.native.attached:
            raise ProductionError('Original attachment disappeared')
        self.runner.native.assert_owned(member)
        slot = member['slot']
        return dict(previous, disk_number=200 + slot, physical_device_id=str(200 + slot),
                    physical_object_id='new-simple-object-' + str(slot), device_path='new-native-' + str(slot))

    def detach(self, except_slots=()):
        self.runner.native.attached = {m['path'] for s, m in self.deployed['authorized']['members'].items()
                                       if s in except_slots}

    def confirmation(self, *, continuing=False):
        review = self.service.review_continuation() if continuing else self.service.review()
        return RecoveryConfirmation(review, review.phrase)

    def stop_before_last(self):
        self.detach()
        self.runner.no_storage_jobs = lambda: len(self.runner.native.attached) != 3
        with self.assertRaisesRegex(ProductionError, 'Topology or storage jobs'):
            self.service.recover(self.confirmation())

    def install_access_adapter(self):
        letter = self.deployed['observed']['volume']['letter']
        def access(runner, plan, state, *, live=None):
            live = self.runner.snapshot(plan, state) if live is None else live
            verify_observation(plan, state, live, 'FINAL_VERIFIED', require_drive_letter=False)
            current = live['volume']['letter']
            return dict(preferred_letter=letter, current_letter=current, target_letter=current or letter,
                        letter_occupant=[], available=True, live=live)
        def restore(runner, plan, state, target):
            self.runner.mutations.append('RESTORE_LETTER_' + target)
            self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=target))
            return dict(changed=True)
        self.enterContext(patch('usb_array_manager.services.recovery_volume_access.access_snapshot', side_effect=access))
        self.enterContext(patch('usb_array_manager.services.recovery_volume_access.restore_letter', side_effect=restore))
        return letter

    def test_all_attached_simple_array_is_rediscovered_without_mutation(self):
        result = self.service.inspect()
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(result['backend_plan']['geometry'], SIMPLE.geometry)
        self.assertEqual(result['member_proof']['1']['disk_number'], 201)
        self.assertEqual(result['live']['mirror']['resiliency'], 'Simple')
        self.assertEqual((result['live']['mirror']['copies'], result['live']['mirror']['columns']), (1, 4))
        self.assertEqual(self.runner.mutations, self.before)
        self.runner.recovery_attach_jobs.assert_not_called()

    def test_detached_simple_recovery_only_attaches_original_members(self):
        self.detach()
        self.runner.boot_time = lambda: 'later-simple-boot'
        confirmation = self.confirmation()
        self.assertIn('no drive-failure protection', confirmation.review.describe())
        self.assertIn('Simple virtual disk:', confirmation.review.describe())
        self.assertEqual(self.runner.mutations, self.before)
        with self.assertRaises(ProductionError):
            self.service.recover(RecoveryConfirmation(confirmation.review, 'YES'))
        result = self.service.recover(confirmation)
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations[len(self.before):], ['ATTACH_SLOT_' + str(i) for i in range(1, 5)])
        self.assertEqual(self.fixture.journal.summary()['status'], 'CLEAR')
        self.runner.recovery_attach_jobs.assert_not_called()

    def test_existing_simple_attachment_is_preserved(self):
        self.detach(('1',))
        result = self.service.recover(self.confirmation())
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations[len(self.before):], ['ATTACH_SLOT_2', 'ATTACH_SLOT_3', 'ATTACH_SLOT_4'])

    def test_missing_member_or_wrong_actual_geometry_cannot_report_recovered(self):
        for field, value in (('resiliency', 'Mirror'), ('copies', 2), ('columns', 2), ('provisioning', 'Thin')):
            self.runner.change = lambda o, k=field, v=value: dict(o, mirror=dict(o['mirror'], **{k: v}))
            with self.subTest(field=field):
                self.assertEqual(self.service.inspect()['status'], 'DEGRADED')
                with self.assertRaises(ProductionError):
                    self.service.review()
        self.runner.change = lambda o: o
        self.runner.native.files.pop(self.deployed['authorized']['members']['4']['path'])
        self.assertEqual(self.service.inspect()['status'], 'MEMBER MISSING')
        with self.assertRaises(ProductionError):
            self.service.review()
        self.assertEqual(self.runner.mutations, self.before)

    def test_active_jobs_block_simple_before_any_attachment(self):
        self.detach()
        confirmation = self.confirmation()
        self.runner.no_storage_jobs = lambda: False
        with self.assertRaisesRegex(ProductionError, 'storage jobs'):
            self.service.recover(confirmation)
        self.assertEqual(self.runner.mutations, self.before)
        self.runner.recovery_attach_jobs.assert_not_called()

    def test_simple_partial_continuation_requires_quiet_jobs_and_preserves_evidence(self):
        self.stop_before_last()
        previous = copy.deepcopy(self.service.load()['recovery'])
        self.assertFalse(self.service.inspect().get('continuation_ready', False))
        with self.assertRaises(ProductionError):
            self.service.review_continuation()
        self.runner.no_storage_jobs = lambda: True
        confirmation = self.confirmation(continuing=True)
        self.assertEqual(confirmation.review.payload['recovery_jobs'], dict(mode='QUIET', jobs=[]))
        self.assertIn('never applies to Simple', confirmation.review.describe())
        result = self.service.continue_recovery(confirmation)
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(result['previous_recovery'], previous)
        self.assertEqual(self.runner.mutations[len(self.before):], ['ATTACH_SLOT_' + str(i) for i in range(1, 5)])
        self.assertEqual(self.fixture.journal.summary()['status'], 'CLEAR')
        self.runner.recovery_attach_jobs.assert_not_called()
        operations = copy.deepcopy(self.fixture.journal.load()['operations'])
        record = operations[result['operation_id']]
        auth = json.loads(record['authorized_identity_snapshot']['review']['payload_json'])
        auth['recovery_jobs'] = dict(mode='OWN_SUSPENDED_REPAIR', jobs=[job(auth['backend_plan'], auth['identities'])])
        auth['binding'] = ArrayRecoveryService._binding(auth)
        record['authorized_identity_snapshot']['review']['payload_json'] = json.dumps(auth)
        record['postcondition']['authorized'] = auth
        self.assertEqual(resolved_recovery_continuations(operations), {})

    def test_simple_unlettered_volume_uses_separate_access_confirmation_only(self):
        letter = self.install_access_adapter()
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
        observed = self.service.inspect()
        self.assertTrue(observed['access_ready'])
        review = self.service.review_access()
        self.assertIn('Simple virtual disk:', review.describe())
        self.assertIn('RESTORE ARRAY ACCESS', review.phrase)
        result = self.service.restore_access(RecoveryConfirmation(review, review.phrase))
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations[len(self.before):], ['RESTORE_LETTER_' + letter])
        self.assertEqual(self.fixture.journal.summary()['status'], 'CLEAR')

    def test_simple_verified_partial_recovery_can_close_only_after_volume_access_proof(self):
        self.stop_before_last()
        letter = self.install_access_adapter()
        self.runner.no_storage_jobs = lambda: True
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
        confirmation = self.confirmation(continuing=True)
        with patch('usb_array_manager.services.array_recovery.time.sleep'), self.assertRaisesRegex(ProductionError, 'no drive letter'):
            self.service.continue_recovery(confirmation)
        self.assertEqual(self.fixture.journal.summary()['status'], 'NEEDS_REVIEW')
        self.assertTrue(self.service.inspect()['access_ready'])
        review = self.service.review_access()
        self.assertEqual(len(review.payload['completion']['pending_operation_ids']), 2)
        self.assertFalse(review.payload['completion'].get('access_only', False))
        result = self.service.restore_access(RecoveryConfirmation(review, review.phrase))
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations[len(self.before):],
                         ['ATTACH_SLOT_' + str(i) for i in range(1, 5)] + ['RESTORE_LETTER_' + letter])
        self.assertEqual(self.fixture.journal.summary()['status'], 'CLEAR')
        self.runner.recovery_attach_jobs.assert_not_called()

    def test_uncertain_simple_attachment_remains_blocked_after_restart(self):
        self.detach()
        confirmation = self.confirmation()
        self.runner.fault = 'ATTACH_SLOT_1'
        with self.assertRaises(RuntimeError):
            self.service.recover(confirmation)
        before = list(self.runner.mutations)
        restarted = ArrayRecoveryService(self.fixture.service)
        self.assertEqual(restarted.inspect()['status'], 'RECOVERY REQUIRED')
        with self.assertRaises(ProductionError):
            restarted.review()
        self.assertEqual(self.runner.mutations, before)
