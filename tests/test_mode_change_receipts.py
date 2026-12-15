"""Pure generation/receipt checks; fixtures contain mocked disposable storage."""
import copy
import json
import unittest
import uuid

import test_storage_deployment as deployment
from usb_array_manager.services.mode_change_receipts import (
    CODE_MODULES, LEGACY_CODE_MODULES, LEGACY_CONTROLLER_HASHES, OPERATION, REMAINING,
    proven_deployment_receipt, validate_mode_change_receipt,
)
from usb_array_manager.services.production_vhdx import ProductionError, digest
from usb_array_manager.services.storage_layout import layout_for_mode


def replacement(previous, operations, runner, *, previous_recovery=None):
    """Build a coherent synthetic success with every native stage recorded."""
    previous = copy.deepcopy(previous)
    operations = copy.deepcopy(operations)
    old = previous['authorized']
    layout = layout_for_mode('Simple' if old['geometry']['resiliency'] == 'Mirror' else 'Mirror')
    target = copy.deepcopy(old)
    for key in ('continuation', 'revision', 'finalization'):
        target.pop(key, None)
    target.update(geometry=layout.geometry, size=layout.conservative_size(target['members']),
                  mirror_name=layout.name_prefix + target['deployment_id'], reviewed_at='new-review')
    identifier = uuid.uuid4().hex
    suffix = identifier[:8]
    auth = dict(
        source=dict(deployment_digest=digest(previous),
                    deployment_receipt_digest=digest(operations[previous['operation_id']]),
                    recovery_digest=digest(previous_recovery), state_revision='reviewed-state-revision',
                    recovery_revision='reviewed-recovery-revision' if previous_recovery else None,
                    receipt_digests={key: digest(value) for key, value in operations.items()}),
        previous_deployment=previous, previous_recovery=copy.deepcopy(previous_recovery),
        target_plan=target, member_proof=copy.deepcopy(previous['member_proof']),
        boot_time='same-reviewed-boot', code_hashes={name: 'a' * 64 for name in CODE_MODULES},
        observed_digest=digest(previous['observed']),
    )
    old_ids = previous['identities']
    new_ids = dict(pool_id=old_ids['pool_id'], mirror_id='replacement-mirror-' + suffix,
                   disk_id='replacement-disk-' + suffix, partition_id='replacement-partition-' + suffix,
                   volume_id='\\\\?\\Volume{' + str(uuid.uuid4()) + '}\\')
    def snapshot(stage):
        original_stage, original_change = runner.stage, runner.change
        try:
            runner.stage, runner.change = stage, lambda observation: observation
            value = runner.snapshot(target, dict(identities=new_ids))
        finally:
            runner.stage, runner.change = original_stage, original_change
        value['pool']['id'] = new_ids['pool_id']
        if value['mirror'] is not None:
            value['pool']['virtual_ids'] = [new_ids['mirror_id']]
            value['mirror'].update(id=new_ids['mirror_id'], resiliency=layout.resiliency,
                                   copies=layout.copies, columns=layout.columns,
                                   footprint=layout.copies * target['size'])
            value['disk']['id'] = new_ids['disk_id']
        if value['partitions']:
            value['partitions'][0]['id'] = new_ids['partition_id']
            value['volume']['partition_id'] = new_ids['partition_id']
        return value
    empty = snapshot('POOL_CREATED')
    removed = dict(removed_virtual_id=old_ids['mirror_id'], removed_volume_id=old_ids['volume_id'],
                   old_objects_absent=True,
                   volume_lock=dict(volume_id=old_ids['volume_id'], acquired=True, flushed=True,
                                    dismounted=True, disk_offline=True),
                   snapshot=empty)
    steps = [dict(command='REMOVE_EXISTING_VIRTUAL_DISK', timestamp='now', final_identity_proof=copy.deepcopy(auth),
                  preconditions='Exact old generation',
                  result=dict(status='VERIFIED', command_result=removed, postcondition=copy.deepcopy(empty)))]
    ids = dict(pool_id=old_ids['pool_id'])
    for stage in REMAINING:
        commands = {'MIRROR_CREATED': dict(mirror_id=new_ids['mirror_id']),
                    'DISK_INITIALIZED': dict(disk_id=new_ids['disk_id']),
                    'PARTITION_CREATED': {key: new_ids[key] for key in ('partition_id', 'volume_id')},
                    'FORMAT_COMPLETED': {}, 'IO_VERIFIED': dict(io_verified=True, io_sha256='verified-checksum')}
        command = commands[stage]
        steps.append(dict(command=stage, timestamp='now', preconditions='Exact reviewed members',
                          final_identity_proof=copy.deepcopy(dict(authorized=target, identities=ids,
                                                               member_proof=auth['member_proof'])),
                          result=dict(status='VERIFIED', command_result=copy.deepcopy(command), postcondition=snapshot(stage))))
        ids.update(command)
        if stage == 'MIRROR_CREATED':
            ids['disk_id'] = new_ids['disk_id']
    result = copy.deepcopy(previous)
    result.update(operation_id=identifier, authorized=target, identities=ids,
                  status='COMPLETE', stage='FINAL_VERIFIED', pending_stage=None, io_verified=True,
                  observed=snapshot('FINAL_VERIFIED'), previous_deployment=previous,
                  previous_recovery=copy.deepcopy(previous_recovery), mode_changed_from=auth['source'],
                  mode_change_authorization=auth, member_proof=auth['member_proof'])
    record = copy.deepcopy(operations[previous['operation_id']])
    record.update(operation_id=identifier, operation_type=OPERATION, status='SUCCEEDED', ended_at='completed',
                  authorized_identity_snapshot=dict(review=dict(payload_json=json.dumps(auth)), phrase='Confirm'),
                  steps=steps, postcondition=copy.deepcopy(result), recovery='Verified explicit mode change', exception=None)
    operations[identifier] = record
    return result, operations


def refresh_terminal(result, operations):
    operations[result['operation_id']]['postcondition'] = copy.deepcopy(result)


class ModeChangeReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = deployment.StorageDeploymentTests()
        fixture.setUp()
        cls.addClassCleanup(fixture.doCleanups)
        cls.original = fixture.service.deploy(fixture.confirmation())
        cls.original_operations = fixture.journal.load()['operations']
        cls.runner = fixture.runner

    def setUp(self):
        self.result, self.operations = replacement(self.original, self.original_operations, self.runner)

    def assert_blocked(self):
        with self.assertRaises(ProductionError):
            validate_mode_change_receipt(self.result, self.operations)

    def test_exact_completed_change_keeps_pool_and_validates_without_mutation(self):
        before = copy.deepcopy((self.result, self.operations))
        source = validate_mode_change_receipt(self.result, self.operations)
        self.assertEqual(source, self.result['mode_changed_from'])
        self.assertEqual(proven_deployment_receipt(self.result, self.operations),
                         self.operations[self.result['operation_id']])
        self.assertEqual((self.result, self.operations), before)
        self.assertEqual(self.result['identities']['pool_id'], self.original['identities']['pool_id'])

    def test_original_deployment_still_uses_its_matching_known_success_receipt(self):
        self.assertEqual(proven_deployment_receipt(self.original, self.original_operations),
                         self.original_operations[self.original['operation_id']])
        wrong = copy.deepcopy(self.original_operations)
        wrong[self.original['operation_id']]['operation_type'] = 'UnknownService.claim_success'
        with self.assertRaises(ProductionError):
            proven_deployment_receipt(self.original, wrong)

    def test_multiple_mode_generations_remain_bound_to_all_original_receipts(self):
        result, operations = replacement(self.result, self.operations, self.runner)
        self.assertEqual(result['authorized']['geometry']['resiliency'], 'Mirror')
        validate_mode_change_receipt(result, operations)
        operations.pop(self.original['operation_id'])
        with self.assertRaises(ProductionError):
            validate_mode_change_receipt(result, operations)

    def test_missing_or_changed_bound_journal_evidence_revokes_success(self):
        for change in ('missing', 'changed'):
            with self.subTest(change=change):
                operations = copy.deepcopy(self.operations)
                identifier = self.original['operation_id']
                if change == 'missing':
                    operations.pop(identifier)
                else:
                    operations[identifier]['recovery'] = 'tampered historical evidence'
                with self.assertRaises(ProductionError):
                    validate_mode_change_receipt(self.result, operations)

    def test_later_unrelated_terminal_receipts_do_not_rewrite_historical_binding(self):
        self.operations['later-diagnostic-independent-record'] = dict(status='SUCCEEDED', operation_id='later')
        validate_mode_change_receipt(self.result, self.operations)

    def test_wrong_phrase_or_unfinished_terminal_receipt_never_counts_as_complete(self):
        for field, value in (('status', 'NEEDS_REVIEW'), ('ended_at', None)):
            with self.subTest(field=field):
                operations = copy.deepcopy(self.operations)
                operations[self.result['operation_id']][field] = value
                with self.assertRaises(ProductionError):
                    validate_mode_change_receipt(self.result, operations)
        self.operations[self.result['operation_id']]['authorized_identity_snapshot']['phrase'] = 'confirm'
        self.assert_blocked()

    def test_missing_stage_uncertain_result_or_extra_native_command_is_rejected(self):
        for index in range(6):
            with self.subTest(index=index):
                operations = copy.deepcopy(self.operations)
                operations[self.result['operation_id']]['steps'][index]['result']['status'] = 'UNKNOWN'
                with self.assertRaises(ProductionError):
                    validate_mode_change_receipt(self.result, operations)
        self.operations[self.result['operation_id']]['steps'].append(copy.deepcopy(
            self.operations[self.result['operation_id']]['steps'][-1]))
        self.assert_blocked()

    def test_removal_requires_exclusive_flushed_dismounted_original_volume(self):
        original = self.operations[self.result['operation_id']]['steps'][0]['result']['command_result']
        for field in ('acquired', 'flushed', 'dismounted', 'disk_offline'):
            for value in (False, 1):
                with self.subTest(field=field, value=value):
                    operations = copy.deepcopy(self.operations)
                    operations[self.result['operation_id']]['steps'][0]['result']['command_result']['volume_lock'][field] = value
                    with self.assertRaises(ProductionError):
                        validate_mode_change_receipt(self.result, operations)
        original['volume_lock']['volume_id'] = 'foreign-volume'
        self.assert_blocked()

    def test_reported_remove_success_without_old_objects_absent_is_rejected(self):
        self.operations[self.result['operation_id']]['steps'][0]['result']['command_result']['old_objects_absent'] = False
        self.assert_blocked()

    def test_wrong_result_geometry_or_membership_never_has_successful_receipt(self):
        for field, value in (('copies', 2), ('columns', 2), ('resiliency', 'Mirror')):
            with self.subTest(field=field):
                operations = copy.deepcopy(self.operations)
                operations[self.result['operation_id']]['steps'][1]['result']['postcondition']['mirror'][field] = value
                with self.assertRaises(ProductionError):
                    validate_mode_change_receipt(self.result, operations)
        self.result['observed']['pool']['member_ids'][0] = 'foreign-member'
        refresh_terminal(self.result, self.operations)
        self.assert_blocked()

    def test_old_object_identity_cannot_be_reused_for_replacement_volume(self):
        self.result['identities']['volume_id'] = self.original['identities']['volume_id']
        refresh_terminal(self.result, self.operations)
        self.assert_blocked()

    def test_self_reference_or_missing_source_code_binding_blocks(self):
        for change in ('self', 'code', 'bool-code'):
            with self.subTest(change=change):
                result, operations = copy.deepcopy((self.result, self.operations))
                auth = result['mode_change_authorization']
                if change == 'self':
                    auth['source']['receipt_digests'][result['operation_id']] = '0' * 64
                elif change == 'code':
                    auth['code_hashes'].pop(CODE_MODULES[0])
                else:
                    auth['code_hashes'][CODE_MODULES[0]] = True
                operations[result['operation_id']]['authorized_identity_snapshot']['review']['payload_json'] = json.dumps(auth)
                refresh_terminal(result, operations)
                with self.assertRaises(ProductionError):
                    validate_mode_change_receipt(result, operations)

    def test_prior_recovery_must_have_matching_successful_terminal_receipt(self):
        previous = dict(operation_id='prior-recovery', status='RECOVERY REQUIRED', actions=[])
        operations = copy.deepcopy(self.original_operations)
        operations['prior-recovery'] = dict(operation_id='prior-recovery', status='NEEDS_REVIEW',
                                            operation_type='ArrayRecoveryService.recover', postcondition=None)
        result, operations = replacement(self.original, operations, self.runner, previous_recovery=previous)
        with self.assertRaises(ProductionError):
            validate_mode_change_receipt(result, operations)

        previous.update(status='RECOVERED', source=dict(deployment_digest=digest(self.original)))
        operations = copy.deepcopy(self.original_operations)
        operations['prior-recovery'] = dict(operation_id='prior-recovery', status='SUCCEEDED',
                                            operation_type='ArrayRecoveryService.recover', postcondition=copy.deepcopy(previous))
        result, operations = replacement(self.original, operations, self.runner, previous_recovery=previous)
        validate_mode_change_receipt(result, operations)
        previous['source']['deployment_digest'] = 'another-generation'
        operations['prior-recovery']['postcondition'] = copy.deepcopy(previous)
        result, operations = replacement(self.original, operations, self.runner, previous_recovery=previous)
        with self.assertRaises(ProductionError):
            validate_mode_change_receipt(result, operations)

    def test_only_known_released_controller_accepts_historical_thirteen_file_binding(self):
        for controller in sorted(LEGACY_CONTROLLER_HASHES) + ['a' * 64]:
            with self.subTest(controller=controller):
                result, operations = copy.deepcopy((self.result, self.operations))
                auth = result['mode_change_authorization']
                auth['code_hashes'] = {name: 'a' * 64 for name in LEGACY_CODE_MODULES}
                auth['code_hashes']['storage_mode_change.py'] = controller
                record = operations[result['operation_id']]
                record['authorized_identity_snapshot']['review']['payload_json'] = json.dumps(auth)
                record['steps'][0]['final_identity_proof'] = copy.deepcopy(auth)
                refresh_terminal(result, operations)
                if controller in LEGACY_CONTROLLER_HASHES:
                    validate_mode_change_receipt(result, operations)
                else:
                    with self.assertRaises(ProductionError):
                        validate_mode_change_receipt(result, operations)

    def test_historical_layout_receipt_without_attachment_validator_keeps_its_original_binding(self):
        auth = self.result['mode_change_authorization']
        auth['code_hashes'].pop('attachment_reconciliation.py')
        record = self.operations[self.result['operation_id']]
        record['authorized_identity_snapshot']['review']['payload_json'] = json.dumps(auth)
        record['steps'][0]['final_identity_proof'] = copy.deepcopy(auth)
        refresh_terminal(self.result, self.operations)
        validate_mode_change_receipt(self.result, self.operations)

    def test_final_state_and_io_result_must_both_be_verified(self):
        for status, io in (('RECOVERY REQUIRED', True), ('COMPLETE', False), ('COMPLETE', 1)):
            with self.subTest(status=status, io=io):
                result, operations = copy.deepcopy((self.result, self.operations))
                result.update(status=status, io_verified=io)
                refresh_terminal(result, operations)
                with self.assertRaises(ProductionError):
                    validate_mode_change_receipt(result, operations)


if __name__ == '__main__':
    unittest.main()
