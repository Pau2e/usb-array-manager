"""New Simple arrays reuse recovery on disposable state and mocked disks only."""
import copy
import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_storage_deployment as deployment
from test_array_log_recovery import FakeArrayLogRunner
from test_recovery_continuation import job
from usb_array_manager.services.array_recovery import (
    ArrayRecoveryService, AttachmentReconciliationConfirmation, RecoveryConfirmation,
)
from usb_array_manager.services.attachment_reconciliation import resolved_attachment_reconciliations
from usb_array_manager.services.deployment_log_recovery import LogRecoveryConfirmation
from usb_array_manager.services.mutation_receipts import Receipt
from usb_array_manager.services.state_file import StateError, StateFile
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.recovery_continuation import (
    require_recovery_job_profile, resolved_recovery_continuations, stopped_attachment_source, validate_attach_jobs,
)
from usb_array_manager.services.storage_deployment import DeploymentConfirmation, verify_observation
from usb_array_manager.services.storage_layout import SIMPLE
from usb_array_manager.services.windows_cim import DeviceDetectionError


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

    def interrupted_attachments(self, *, uncertain=True):
        self.detach()
        self.runner.environment = lambda: dict(subsystem_id=self.deployed['authorized']['subsystem_id'],
                                               pools=[copy.deepcopy(self.deployed['observed']['pool'])])
        confirmation = self.confirmation()
        original = self.runner.capture_attachment

        def capture(member, previous):
            if uncertain and member['slot'] == 4:
                raise ProductionError('Interrupted before recording the final attachment outcome.')
            return original(member, previous)

        self.runner.capture_attachment = capture
        if not uncertain:
            def time_out(_):
                raise OSError('The Windows device query did not finish within 20 seconds.')
            self.runner.change = time_out
        with self.assertRaises(ProductionError if uncertain else OSError):
            self.service.recover(confirmation)
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
        return self.service.load()['recovery']['operation_id']

    def reconciliation_confirmation(self):
        review = self.service.review_attachment_reconciliation()
        return AttachmentReconciliationConfirmation(review, review.phrase, True)

    def reboot_after_interrupted_attachments(self):
        source = self.interrupted_attachments(uncertain=False)
        previous_boot = self.runner.boot_time
        self.detach()
        self.runner.boot_time = lambda: '2000-01-02T00:00:00+00:00'
        self.runner.environment = lambda: dict(
            subsystem_id=self.deployed['authorized']['subsystem_id'],
            pools=[copy.deepcopy(self.deployed['observed']['pool'])] if self.runner.native.attached else [],
        )
        return source, previous_boot

    def test_reboot_after_final_timeout_reattaches_and_then_restores_access_separately(self):
        source, _ = self.reboot_after_interrupted_attachments()
        letter = self.install_access_adapter()
        journal = self.fixture.journal
        original = journal.load()['operations'][source]
        before = list(self.runner.mutations)
        self.assertTrue(self.service.inspect()['reattach_after_reboot'])
        confirmation = self.confirmation(continuing=True)
        self.assertIn('AFTER REBOOT', confirmation.phrase)
        self.assertEqual(confirmation.review.payload['continuation']['remaining'], ['1', '2', '3', '4'])
        self.assertEqual(self.runner.mutations, before)
        result = self.service.continue_recovery(confirmation)
        self.assertEqual(result['status'], 'ACCESS REQUIRED')
        self.assertEqual(self.runner.mutations[len(before):], [f'ATTACH_SLOT_{i}' for i in range(1, 5)])
        self.assertEqual(journal.summary()['resolved_operations'][source], result['operation_id'])
        self.assertEqual(journal.load()['operations'][source], original)
        self.assertTrue(self.service.inspect()['access_ready'])
        review = self.service.review_access()
        self.assertEqual(self.service.restore_access(RecoveryConfirmation(review, review.phrase))['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations[-1], 'RESTORE_LETTER_' + letter)
        self.assertEqual(journal.summary()['status'], 'CLEAR')

        operations = journal.load()['operations']
        tampered = copy.deepcopy(operations)
        tampered[result['operation_id']]['steps'][0]['result']['command_result']['attached'] = 1
        self.assertNotIn(source, resolved_recovery_continuations(tampered))
        del operations[result['operation_id']]['steps'][1]['final_identity_proof']['member_proof']['1']
        self.assertNotIn(source, resolved_recovery_continuations(operations))

    def test_reboot_reattachment_rejects_stale_boot_and_incomplete_prior_outcome(self):
        source, previous_boot = self.reboot_after_interrupted_attachments()
        new_boot = self.runner.boot_time
        self.runner.boot_time = previous_boot
        with self.assertRaisesRegex(ProductionError, 'requires a new boot'):
            self.service.review_continuation()
        self.runner.boot_time = new_boot
        with patch.object(self.runner, 'assert_owned', side_effect=ProductionError('Foreign file key')):
            with self.assertRaises(ProductionError):
                self.service.review_continuation()
        self.runner.no_storage_jobs = lambda: False
        with self.assertRaisesRegex(ProductionError, 'storage jobs'):
            self.service.review_continuation()
        self.runner.no_storage_jobs = lambda: True
        confirmation = self.confirmation(continuing=True)
        self.runner.boot_time = lambda: '2000-01-03T00:00:00+00:00'
        before = list(self.runner.mutations)
        with self.assertRaisesRegex(ProductionError, 'changed after confirmation'):
            self.service.continue_recovery(confirmation)
        self.assertEqual(self.runner.mutations, before)
        operations = self.fixture.journal.load()['operations']
        operations[source]['steps'][-1]['result'] = None
        with self.assertRaisesRegex(ProductionError, 'verified outcome'):
            stopped_attachment_source(self.service.load()['recovery'], operations, self.deployed)
        journal = self.fixture.journal
        data = journal.load()
        data['operations']['unrelated'] = dict(data['operations'][source], operation_id='unrelated',
                                               operation_type='OtherOperation')
        StateFile(journal.path).commit(data)
        with self.assertRaisesRegex(ProductionError, 'unrelated incomplete mutation'):
            self.service.review_continuation()

    def test_final_inventory_timeout_rechecks_without_repeating_an_attachment(self):
        self.detach()
        confirmation = self.confirmation()
        timed_out = False

        def inventory():
            nonlocal timed_out
            if len(self.runner.native.attached) == 4 and not timed_out:
                timed_out = True
                try:
                    raise subprocess.TimeoutExpired('mock-inventory', 20)
                except subprocess.TimeoutExpired as error:
                    raise DeviceDetectionError('The Windows device query did not finish within 20 seconds.') from error
            return self.fixture.domain.devices

        self.service.production.detector = inventory
        result = self.service.recover(confirmation)
        self.assertTrue(timed_out)
        self.assertEqual(result['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations[len(self.before):], [f'ATTACH_SLOT_{i}' for i in range(1, 5)])

    def test_reboot_reattachment_stops_if_another_attachment_appears_mid_operation(self):
        source, _ = self.reboot_after_interrupted_attachments()
        confirmation = self.confirmation(continuing=True)
        attach = self.runner.attach
        path = self.deployed['authorized']['members']['4']['path']

        def attach_with_intervening_change(member, *, permanent):
            attach(member, permanent=permanent)
            self.runner.native.attached.add(path)

        before = list(self.runner.mutations)
        self.runner.attach = attach_with_intervening_change
        with self.assertRaisesRegex(ProductionError, 'intervening attachment'):
            self.service.continue_recovery(confirmation)
        self.assertEqual(self.runner.mutations[len(before):], ['ATTACH_SLOT_1'])
        self.assertNotIn(source, self.fixture.journal.summary()['resolved_operations'])

    def time_out_inventory(self, times):
        """Time out the next `times` inventory queries made with all four members attached."""
        original = self.service.production.detector
        count = dict(timeouts=0)

        def inventory():
            if len(self.runner.native.attached) == 4 and count['timeouts'] < times:
                count['timeouts'] += 1
                try:
                    raise subprocess.TimeoutExpired('mock-inventory', 20)
                except subprocess.TimeoutExpired as error:
                    raise DeviceDetectionError('The Windows device query did not finish within 20 seconds.') from error
            return original()

        self.service.production.detector = inventory
        return count, original

    def test_reboot_reattachment_rechecks_a_timeout_while_awaiting_quiet_jobs(self):
        source, _ = self.reboot_after_interrupted_attachments()
        confirmation = self.confirmation(continuing=True)
        busy = [True]
        self.runner.no_storage_jobs = lambda: not (len(self.runner.native.attached) == 4 and busy[0])
        before = list(self.runner.mutations)
        # The first final check succeeds with busy jobs; the wait-loop recheck times out once.
        calls = dict(n=0)
        original = self.service.production.detector

        def inventory():
            if len(self.runner.native.attached) == 4:
                calls['n'] += 1
                if calls['n'] == 2:
                    busy[0] = False
                    try:
                        raise subprocess.TimeoutExpired('mock-inventory', 20)
                    except subprocess.TimeoutExpired as error:
                        raise DeviceDetectionError('The Windows device query did not finish within 20 seconds.') from error
            return original()

        self.service.production.detector = inventory
        with patch('usb_array_manager.services.array_recovery.time.sleep'):
            result = self.service.continue_recovery(confirmation)
        self.assertGreaterEqual(calls['n'], 3)
        self.assertEqual(result['status'], 'ACCESS REQUIRED')
        self.assertEqual(self.runner.mutations[len(before):], [f'ATTACH_SLOT_{i}' for i in range(1, 5)])
        self.assertEqual(self.fixture.journal.summary()['resolved_operations'][source], result['operation_id'])

    def test_reboot_reattachment_stopped_by_repeated_timeout_is_reconciled_on_the_pc(self):
        source, _ = self.reboot_after_interrupted_attachments()
        letter = self.install_access_adapter()
        journal = self.fixture.journal
        original_source = journal.load()['operations'][source]
        confirmation = self.confirmation(continuing=True)
        before = list(self.runner.mutations)
        count, original = self.time_out_inventory(2)
        with self.assertRaisesRegex(DeviceDetectionError, 'did not finish within 20 seconds'):
            self.service.continue_recovery(confirmation)
        self.assertEqual(count['timeouts'], 2)
        self.service.production.detector = original
        stopped = self.service.load()['recovery']['operation_id']
        self.assertNotEqual(stopped, source)
        self.assertEqual(self.runner.mutations[len(before):], [f'ATTACH_SLOT_{i}' for i in range(1, 5)])
        self.assertEqual({r['operation_id'] for r in journal.summary()['pending']}, {source, stopped})
        # A second continuation is never offered for the stopped reattachment.
        with self.assertRaises(ProductionError):
            self.service.review_continuation()
        with self.assertRaisesRegex(ProductionError, 'reviewed PC reconciliation'):
            stopped_attachment_source(self.service.load()['recovery'], journal.load()['operations'], self.deployed)

        inspection = self.service.inspect()
        self.assertEqual(inspection['status'], 'RECOVERY REQUIRED')
        self.assertFalse(inspection.get('access_ready', False))
        self.assertTrue(inspection['attachment_reconciliation_ready'], inspection)
        review = self.service.review_attachment_reconciliation()
        self.assertEqual(review.payload['attachment_reconciliation']['pending_operation_ids'], [source, stopped])
        self.assertIn('Also resolves the original stopped recovery: ' + source, review.describe())
        storage = list(self.runner.mutations)
        result = self.service.reconcile_attachments(AttachmentReconciliationConfirmation(review, review.phrase, True))
        self.assertFalse(result['storage_changed'])
        self.assertEqual(self.runner.mutations, storage)
        summary = journal.summary()
        self.assertEqual(summary['status'], 'CLEAR')
        self.assertEqual(summary['resolved_operations'][source], result['operation_id'])
        self.assertEqual(summary['resolved_operations'][stopped], result['operation_id'])
        self.assertEqual(journal.load()['operations'][source], original_source)

        operations = journal.load()['operations']
        tampered = copy.deepcopy(operations)
        tampered[stopped]['steps'][0]['result']['command_result']['attached'] = 1
        self.assertEqual(resolved_attachment_reconciliations(tampered), {})
        tampered = copy.deepcopy(operations)
        tampered[stopped]['steps'][0]['final_identity_proof']['boot_time'] = 'another-boot'
        self.assertEqual(resolved_attachment_reconciliations(tampered), {})

        self.assertTrue(self.service.inspect()['access_ready'])
        access = self.service.review_access()
        self.assertEqual(self.service.restore_access(RecoveryConfirmation(access, access.phrase))['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations, storage + ['RESTORE_LETTER_' + letter])
        self.assertEqual(journal.summary()['status'], 'CLEAR')

    def test_pc_attachment_reconciliation_then_existing_access_restores_simple(self):
        source = self.interrupted_attachments()
        letter = self.install_access_adapter()
        journal = self.fixture.journal
        def source_bytes():
            raw = journal.path.read_text(encoding='utf-8')
            start = raw.index(f'    "{source}": ') + len(f'    "{source}": ')
            _, length = json.JSONDecoder().raw_decode(raw[start:])
            return raw[start:start + length].encode('utf-8')

        original_bytes = source_bytes()
        before = copy.deepcopy(journal.load()['operations'])
        before_state = self.service.path.read_bytes()
        before_storage = list(self.runner.mutations)
        result = self.service.inspect()
        self.assertEqual(result['status'], 'RECOVERY REQUIRED')
        self.assertTrue(result['attachment_reconciliation_ready'], result)
        self.assertFalse(result.get('access_ready', False))
        with self.assertRaises(ProductionError):
            self.service.review_access()

        confirmation = self.reconciliation_confirmation()
        with self.assertRaises(ProductionError):
            self.service.reconcile_attachments(AttachmentReconciliationConfirmation(
                confirmation.review, confirmation.phrase, False))
        with self.assertRaises(ProductionError):
            self.service.reconcile_attachments(AttachmentReconciliationConfirmation(
                confirmation.review, 'YES', True))
        # A rejected confirmation still creates an aborted journal entry.
        result = self.service.reconcile_attachments(self.reconciliation_confirmation())
        self.assertFalse(result['storage_changed'])
        self.assertEqual(self.service.path.read_bytes(), before_state)
        self.assertEqual(self.runner.mutations, before_storage)
        summary = journal.summary()
        self.assertEqual(summary['status'], 'CLEAR')
        self.assertEqual(summary['resolved_operations'][source], result['operation_id'])
        self.assertEqual(before, {k: summary['operations'][k] for k in before})
        self.assertEqual(source_bytes(), original_bytes)
        inspection = self.service.inspect()
        self.assertEqual(inspection['status'], 'ACCESS REQUIRED')
        self.assertTrue(inspection['access_ready'])
        self.assertEqual(inspection['volume_access']['current_letter'], '')
        review = self.service.review_access()
        restored = self.service.restore_access(RecoveryConfirmation(review, review.phrase))
        self.assertEqual(restored['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations, before_storage + ['RESTORE_LETTER_' + letter])
        self.assertEqual(journal.summary()['status'], 'CLEAR')
        self.assertEqual(self.service.inspect()['status'], 'RECOVERED')

    def test_pc_attachment_reconciliation_handles_stop_after_all_verified_attaches(self):
        source = self.interrupted_attachments(uncertain=False)
        original = self.fixture.journal.load()['operations'][source]
        self.assertIn('did not finish', original['exception'])
        self.assertEqual(len(original['steps']), 4)
        self.assertTrue(all(step['result']['status'] == 'VERIFIED' for step in original['steps']))
        # A letter already exposed by Windows is observed without assigning it.
        self.runner.change = lambda o: o
        self.assertTrue(self.service.inspect()['attachment_reconciliation_ready'])
        before_storage = list(self.runner.mutations)
        result = self.service.reconcile_attachments(self.reconciliation_confirmation())
        journal = self.fixture.journal.summary()
        self.assertEqual(journal['resolved_operations'][source], result['operation_id'])
        self.assertEqual(journal['operations'][source], original)
        self.assertEqual(self.service.inspect()['status'], 'RECOVERED')
        self.assertEqual(self.runner.mutations, before_storage)

    def install_detached_log_adapter(self):
        self.detach()
        self.runner.boot_time = lambda: 'later-log-replay-boot'
        self.runner.environment = lambda: dict(subsystem_id=self.deployed['authorized']['subsystem_id'], pools=[])
        logs = FakeArrayLogRunner(SimpleNamespace(members=self.deployed['authorized']['members'], runner=self.runner))
        self.service.log_recovery_runner_factory = lambda: logs
        self.runner.verify_recovered = logs.verify_recovered
        return logs

    def test_later_log_replay_binds_terminal_pc_reconciliation_and_keeps_journal_clear(self):
        source = self.interrupted_attachments()
        journal = self.fixture.journal
        # Model a hard stop after the last attach with an older journal whose
        # display summary projects a different recovery message from raw bytes.
        state = self.service.load()
        state['recovery']['status'] = 'MUTATING'
        StateFile(self.service.path).commit(state)
        data = journal.load()
        data['operations'][source].update(status='MUTATING', recovery='No storage command dispatched')
        StateFile(journal.path).commit(data)
        self.runner.change = lambda observation: observation
        result = self.service.reconcile_attachments(self.reconciliation_confirmation())
        before = journal.load()['operations']
        logs = self.install_detached_log_adapter()
        review = self.service.review_logs()
        self.assertEqual(review.payload['source']['previous_operation_id'], result['operation_id'])
        self.assertFalse(logs.writes)
        recovered = self.service.recover_logs(LogRecoveryConfirmation(review, review.phrase))
        self.assertEqual(recovered['status'], 'LOGS RECOVERED')
        self.assertEqual(recovered['previous_recovery']['operation_id'], source)
        self.assertEqual(logs.writes, [f'REPLAY_LOG_SLOT_{slot}' for slot in range(1, 5)])
        summary = self.fixture.journal.summary()
        self.assertEqual(summary['status'], 'CLEAR')
        self.assertEqual(summary['resolved_operations'][source], result['operation_id'])
        raw = journal.load()['operations']
        self.assertEqual({key: raw[key] for key in before}, before)
        self.assertNotEqual(summary['operations'][source]['recovery'], raw[source]['recovery'])
        self.assertEqual(self.service.inspect()['status'], 'READY TO REATTACH')

        data = journal.load()
        duplicate = copy.deepcopy(data['operations'][result['operation_id']])
        duplicate['operation_id'] = duplicate['postcondition']['operation_id'] = 'duplicate-reconciliation'
        duplicate['steps'][0]['result']['postcondition']['operation_id'] = duplicate['operation_id']
        data['operations'][duplicate['operation_id']] = duplicate
        StateFile(journal.path).commit(data)
        with self.assertRaisesRegex(StateError, 'log recovery terminal evidence'):
            journal.summary()

        data = journal.load()
        data['operations'].pop(duplicate['operation_id'])
        data['operations'][result['operation_id']]['postcondition']['storage_changed'] = True
        StateFile(journal.path).commit(data)
        with self.assertRaisesRegex(StateError, 'log recovery terminal evidence'):
            journal.summary()

    def test_later_log_replay_blocks_unresolved_or_lost_parent_before_dispatch(self):
        self.interrupted_attachments()
        confirmation = self.reconciliation_confirmation()
        with patch.object(self.service, 'log_recovery_runner_factory',
                          side_effect=AssertionError('Unresolved history must block before adapter creation'), create=True):
            with self.assertRaisesRegex(ProductionError, 'Unresolved earlier mutations'):
                self.service.review_logs()
        result = self.service.reconcile_attachments(confirmation)
        logs = self.install_detached_log_adapter()
        review = self.service.review_logs()
        journal = self.fixture.journal
        data = journal.load()
        data['operations'].pop(result['operation_id'])
        StateFile(journal.path).commit(data)
        with self.assertRaisesRegex(ProductionError, 'Unresolved earlier mutations'):
            self.service.recover_logs(LogRecoveryConfirmation(review, review.phrase))
        self.assertFalse(logs.writes)

    def test_pc_attachment_reconciliation_blocks_changed_storage_evidence(self):
        self.interrupted_attachments()
        before = list(self.runner.mutations)
        for role, field, value in [
            ('pool', 'id', 'foreign-pool'), ('pool', 'member_ids', ['foreign-member']),
            ('mirror', 'id', 'foreign-virtual-disk'), ('mirror', 'columns', 2),
            ('mirror', 'provisioning', 'Thin'), ('mirror', 'interleave', 65536),
            ('volume', 'id', 'foreign-volume'), ('volume', 'partition_id', 'foreign-partition'),
            ('volume', 'health', 'Warning'), ('volume', 'operational', ['Scan Needed']),
        ]:
            with self.subTest(role=role, field=field):
                self.runner.change = lambda o: dict(o, **{role: dict(o[role], **{field: value})})
                with self.assertRaises(ProductionError):
                    self.service.review_attachment_reconciliation()
        self.runner.change = lambda o: dict(o, volume=dict(o['volume'], letter=''))
        rediscover = self.runner.rediscover_attachment
        for field in ('image_id', 'physical_unique_id'):
            with self.subTest(field=field):
                self.runner.rediscover_attachment = lambda m, p: dict(rediscover(m, p), **{field: 'foreign'})
                with self.assertRaises(ProductionError):
                    self.service.review_attachment_reconciliation()
        self.runner.rediscover_attachment = rediscover
        path = self.deployed['authorized']['members']['4']['path']
        with patch.object(self.runner, 'assert_owned', side_effect=ProductionError('Foreign owned-file key')):
            with self.assertRaises(ProductionError):
                self.service.review_attachment_reconciliation()
        self.runner.native.attached.remove(path)
        with self.assertRaises(ProductionError):
            self.service.review_attachment_reconciliation()
        self.assertEqual(self.runner.mutations, before)

    def test_pc_attachment_reconciliation_rechecks_boot_state_and_pending_mutations(self):
        source = self.interrupted_attachments()
        before = list(self.runner.mutations)
        confirmation = self.reconciliation_confirmation()
        boot = self.runner.boot_time
        self.runner.boot_time = lambda: 'different-boot'
        with self.assertRaisesRegex(ProductionError, 'changed after review'):
            self.service.reconcile_attachments(confirmation)
        self.runner.boot_time = boot
        confirmation = self.reconciliation_confirmation()
        state = self.service.load()
        state['disposable_test_revision'] = True
        StateFile(self.service.path).commit(state)
        with self.assertRaisesRegex(ProductionError, 'changed after review'):
            self.service.reconcile_attachments(confirmation)
        self.runner.no_storage_jobs = lambda: False
        with self.assertRaisesRegex(ProductionError, 'quiet storage jobs'):
            self.service.review_attachment_reconciliation()
        self.runner.no_storage_jobs = lambda: True
        journal = self.fixture.journal
        data = journal.load()
        data['operations']['unrelated'] = dict(data['operations'][source], operation_id='unrelated',
                                               operation_type='OtherOperation')
        StateFile(journal.path).commit(data)
        with self.assertRaisesRegex(ProductionError, 'other pending mutation'):
            self.service.review_attachment_reconciliation()
        self.assertEqual(self.runner.mutations, before)

    def test_interrupted_pc_reconciliation_preserves_pending_attachment_history(self):
        source = self.interrupted_attachments()
        confirmation = self.reconciliation_confirmation()
        before = list(self.runner.mutations)
        original = self.fixture.journal.load()['operations'][source]
        save = Receipt.save

        def lose_terminal(receipt):
            if (receipt.record['operation_type'] == 'ArrayRecoveryService.reconcile_attachments'
                    and receipt.record['status'] == 'SUCCEEDED'):
                raise OSError('Interrupted while saving terminal receipt.')
            return save(receipt)

        with patch.object(Receipt, 'save', lose_terminal), self.assertRaises(OSError):
            self.service.reconcile_attachments(confirmation)
        journal = self.fixture.journal.summary()
        self.assertNotIn(source, journal['resolved_operations'])
        self.assertEqual(journal['operations'][source], original)
        self.assertEqual(len(journal['pending']), 2)
        self.assertFalse(self.service.inspect().get('access_ready', False))
        self.assertEqual(self.runner.mutations, before)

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
