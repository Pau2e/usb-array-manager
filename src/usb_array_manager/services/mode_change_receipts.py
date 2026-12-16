"""Pure validation of explicit, completed array-mode replacement evidence.

This module never opens a production file, queries Windows or summarizes the
journal recursively. Historical generation anchors remain immutable receipts.
"""
import json
import re

from usb_array_manager.services.production_vhdx import ProductionError, digest, token
from usb_array_manager.services.storage_layout import layout_for_plan

OPERATION = 'StorageModeChangeService.change'
AUTH_KEYS = {'source', 'previous_deployment', 'previous_recovery', 'target_plan',
             'member_proof', 'boot_time', 'code_hashes', 'observed_digest'}
SOURCE_KEYS = {'deployment_digest', 'deployment_receipt_digest', 'recovery_digest',
               'state_revision', 'recovery_revision', 'receipt_digests'}
NORMAL_DEPLOYMENTS = {'StorageDeploymentService.deploy', 'StorageDeploymentService.continue_deployment',
                      'StorageDeploymentService.revise_deployment', 'StorageDeploymentService.finalize_deployment'}
REMAINING = ('MIRROR_CREATED', 'DISK_INITIALIZED', 'PARTITION_CREATED', 'FORMAT_COMPLETED', 'IO_VERIFIED')
HEX_DIGEST = re.compile('[0-9a-f]{64}')
LEGACY_CODE_MODULES = ('storage_mode_change.py', 'mode_change_receipts.py', 'storage_mode_change_windows.py',
                'storage_layout.py', 'storage_deployment.py', 'storage_deployment_windows.py',
                'mutation_receipts.py', 'array_recovery.py', 'recovery_completion.py',
                'recovery_continuation.py', 'recovery_volume_access.py', 'production_windows.py',
                'vhdx_write_target.py')
PRE_ATTACHMENT_CODE_MODULES = (*LEGACY_CODE_MODULES, 'mode_change_reconciliation.py')
CODE_MODULES = (*PRE_ATTACHMENT_CODE_MODULES, 'attachment_reconciliation.py')
# Released pre-reconciliation controller, with either repository line ending.
# Historical evidence is accepted; fresh dispatch still binds all current files.
LEGACY_CONTROLLER_HASHES = {
    '6fd4de849ec3226a69f05f8c7276d121cb82b4585dc82e757e99f0672da9192e',
    'd24541adf6cd16223cf00d36135f2b94a12483ebcf5bbc600b904c525102fdc2',
}


def _require(condition, message):
    if not condition:
        raise ProductionError('Mode-change receipt is untrusted: ' + message)


def known_code_modules(codes):
    return (set(codes) in (set(CODE_MODULES), set(PRE_ATTACHMENT_CODE_MODULES))
            or (set(codes) == set(LEGACY_CODE_MODULES)
                and codes.get('storage_mode_change.py') in LEGACY_CONTROLLER_HASHES))


def validate_recovery_parent(recovery, operations, deployment, authorization):
    """Require layout authorization to bind both saved recovery and its terminal proof."""
    if recovery is None:
        return
    from usb_array_manager.services.attachment_reconciliation import terminal_recovery_parent

    parent_id, parent = terminal_recovery_parent(recovery, operations, deployment)
    receipt_digests = authorization['source']['receipt_digests']
    _require(receipt_digests.get(recovery['operation_id']) == digest(operations[recovery['operation_id']])
             and receipt_digests.get(parent_id) == digest(parent),
             'the layout review did not bind the exact prior recovery and its terminal receipt.')
    if parent_id != recovery['operation_id']:
        _require(set(authorization['code_hashes']) == set(CODE_MODULES),
                 'the layout review did not bind the attachment reconciliation validator.')


def _same(left, right):
    # Canonical JSON distinguishes booleans and numbers in authorization proof.
    return digest(left) == digest(right)


def _proofs(plan, proofs):
    _require(isinstance(proofs, dict) and set(proofs) == {'1', '2', '3', '4'},
             'all four original native member proofs are required.')
    for slot, member in plan['members'].items():
        proof = proofs[slot]
        _require(isinstance(proof, dict) and proof['attached'] is True
                 and proof['path'] == member['path']
                 and type(proof['logical_bytes']) is int
                 and proof['logical_bytes'] == member['logical_bytes']
                 and token(proof['image_id']) == token(member['expected_image_id'])
                 and token(proof['physical_unique_id']) == token(member['virtual_identity']['physical_unique_id']),
                 'a current attachment differs from its owned production member.')
    for field in ('image_id', 'physical_unique_id', 'physical_object_id', 'physical_device_id', 'device_path'):
        values = [token(proof[field]) for proof in proofs.values()]
        _require(all(values) and len(set(values)) == 4,
                 'current native identities are missing or duplicated.')


def proven_deployment_receipt(deployment, operations, seen=None):
    """Return a recognized successful deployment's exact historical receipt."""
    try:
        record = operations[deployment['operation_id']]
        _require(deployment['status'] == 'COMPLETE' and deployment['stage'] == 'FINAL_VERIFIED'
                 and deployment['pending_stage'] is None and deployment['io_verified'] is True
                 and record['status'] == 'SUCCEEDED' and _same(record['postcondition'], deployment),
                 'a successful deployment and matching terminal receipt are required.')
        if record['operation_type'] == OPERATION:
            validate_mode_change_receipt(deployment, operations, seen)
        else:
            _require(record['operation_type'] in NORMAL_DEPLOYMENTS,
                     'the deployment operation is not a recognized creation or explicit mode change.')
        return record
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise ProductionError('Deployment receipt is incomplete or untrusted; human review is required.') from error


def validate_mode_change_receipt(deployment, operations, seen=None):
    """Prove a successful replacement and its immutable prior generation.

    Return the reviewed source binding. A receipt mismatch raises rather than
    adopting a partial replacement, inferring success or authorizing replay.
    """
    from usb_array_manager.services.storage_deployment import StorageDeploymentService, verify_observation

    try:
        d = deployment
        identifier = d['operation_id']
        visited = set() if seen is None else set(seen)
        _require(identifier not in visited and len(visited) < len(operations),
                 'generation history is cyclic or incomplete.')
        visited.add(identifier)
        record = operations[identifier]
        auth = json.loads(record['authorized_identity_snapshot']['review']['payload_json'])
        _require(isinstance(auth, dict) and set(auth) == AUTH_KEYS,
                 'the complete reviewed mode-change plan is missing.')
        source = auth['source']
        _require(isinstance(source, dict) and set(source) == SOURCE_KEYS,
                 'the source identity binding is malformed.')
        previous = auth['previous_deployment']
        old_recovery = auth['previous_recovery']
        plan = auth['target_plan']
        old_record = operations[previous['operation_id']]
        _require(record['operation_type'] == OPERATION and record['status'] == 'SUCCEEDED'
                 and bool(record.get('ended_at'))
                 and record['authorized_identity_snapshot']['phrase'] == 'Confirm'
                 and _same(record['postcondition'], d)
                 and all(record[key] == d[key] for key in ('operation_id', 'session_id', 'app_version', 'git_revision')),
                 'the successful terminal operation or typed confirmation is absent.')
        _require(d['status'] == 'COMPLETE' and d['stage'] == 'FINAL_VERIFIED'
                 and d['pending_stage'] is None and d['io_verified'] is True
                 and _same(d['mode_change_authorization'], auth)
                 and _same(d['mode_changed_from'], source)
                 and _same(d['previous_deployment'], previous)
                 and _same(d['previous_recovery'], old_recovery)
                 and _same(d['authorized'], plan)
                 and _same(d['member_proof'], auth['member_proof']),
                 'the active deployment differs from its reviewed generation.')
        _require(previous['operation_id'] != identifier
                 and previous['status'] == 'COMPLETE' and previous['stage'] == 'FINAL_VERIFIED'
                 and previous['pending_stage'] is None and previous['io_verified'] is True
                 and old_record['status'] == 'SUCCEEDED'
                 and _same(old_record['postcondition'], previous)
                 and source['deployment_digest'] == digest(previous)
                 and source['deployment_receipt_digest'] == digest(old_record)
                 and source['recovery_digest'] == digest(old_recovery),
                 'the previous successful array or its receipt changed.')
        if old_record['operation_type'] == OPERATION:
            validate_mode_change_receipt(previous, operations, visited)
        else:
            _require(old_record['operation_type'] in NORMAL_DEPLOYMENTS,
                     'the previous array is not a recognized completed deployment.')
        receipts = source['receipt_digests']
        _require(isinstance(receipts, dict) and bool(receipts) and identifier not in receipts
                 and previous['operation_id'] in receipts,
                 'the original journal snapshot is missing or self-referential.')
        for operation_id, checksum in receipts.items():
            _require(isinstance(operation_id, str) and isinstance(checksum, str)
                     and HEX_DIGEST.fullmatch(checksum) is not None
                     and operation_id in operations and digest(operations[operation_id]) == checksum,
                     'a bound historical operation changed or disappeared.')
        validate_recovery_parent(old_recovery, operations, previous, auth)
        _require(isinstance(source['state_revision'], str) and bool(source['state_revision'])
                 and (source['recovery_revision'] is None
                      or (isinstance(source['recovery_revision'], str) and bool(source['recovery_revision'])))
                 and isinstance(auth['boot_time'], str) and bool(auth['boot_time'])
                 and isinstance(auth['observed_digest'], str)
                 and HEX_DIGEST.fullmatch(auth['observed_digest']) is not None
                 and isinstance(auth['code_hashes'], dict) and known_code_modules(auth['code_hashes'])
                 and all(isinstance(name, str) and bool(name) and isinstance(checksum, str)
                         and HEX_DIGEST.fullmatch(checksum) is not None
                         for name, checksum in auth['code_hashes'].items()),
                 'review revision, boot, observation or source-code binding is missing.')
        old_plan = previous['authorized']
        old_layout, layout = layout_for_plan(old_plan), layout_for_plan(plan)
        _require(old_layout != layout, 'the selected target is not a different supported mode.')
        StorageDeploymentService._validate_plan(plan)
        expected = dict(old_plan)
        for key in ('continuation', 'revision', 'finalization'):
            expected.pop(key, None)
        expected.update(geometry=layout.geometry, mirror_name=layout.name_prefix + old_plan['deployment_id'],
                        size=layout.conservative_size(old_plan['members']), fingerprints=plan['fingerprints'],
                        reviewed_at=plan['reviewed_at'], other_pools=plan['other_pools'])
        _require(_same(plan, expected), 'the target changes original members, pool or other unauthorized configuration.')
        _proofs(plan, auth['member_proof'])
        verify_observation(old_plan, previous, previous['observed'], 'FINAL_VERIFIED')
        old_ids = previous['identities']
        _require(token(d['identities']['pool_id']) == token(old_ids['pool_id'])
                 and all(token(d['identities'][key]) != token(old_ids[key])
                         for key in ('mirror_id', 'disk_id', 'partition_id', 'volume_id')),
                 'replacement did not preserve its pool or reused an old volume identity.')
        steps = record['steps']
        _require([step['command'] for step in steps] == ['REMOVE_EXISTING_VIRTUAL_DISK', *REMAINING],
                 'the exact removal and replacement stages are incomplete.')
        removal = steps[0]
        outcome = removal['result']
        result = outcome['command_result']
        snapshot = result['snapshot']
        _require(_same(removal['final_identity_proof'], auth) and outcome['status'] == 'VERIFIED'
                 and set(result) == {'removed_virtual_id', 'removed_volume_id', 'old_objects_absent', 'volume_lock', 'snapshot'}
                 and token(result['removed_virtual_id']) == token(old_ids['mirror_id'])
                 and token(result['removed_volume_id']) == token(old_ids['volume_id'])
                 and result['old_objects_absent'] is True
                 and _same(outcome['postcondition'], snapshot)
                 and _same(result['volume_lock'], dict(volume_id=old_ids['volume_id'], acquired=True,
                                                       flushed=True, dismounted=True, disk_offline=True))
                 and snapshot['mirror'] is None and snapshot['disk'] is None
                 and snapshot['volume'] is None and snapshot['partitions'] == [],
                 'exclusive original-volume removal has no exact queried empty-pool proof.')
        ids = dict(pool_id=old_ids['pool_id'])
        verify_observation(plan, dict(identities=ids), snapshot, 'POOL_CREATED')
        for stage, step in zip(REMAINING, steps[1:]):
            _require(_same(step['final_identity_proof'], dict(
                authorized=plan, identities=ids, member_proof=auth['member_proof'])),
                'a native replacement stage lost its exact authorization or member proof.')
            outcome = step['result']
            command = outcome['command_result']
            keys = {'MIRROR_CREATED': {'mirror_id'}, 'DISK_INITIALIZED': {'disk_id'},
                    'PARTITION_CREATED': {'partition_id', 'volume_id'}, 'FORMAT_COMPLETED': set(),
                    'IO_VERIFIED': {'io_verified', 'io_sha256'}}[stage]
            _require(outcome['status'] == 'VERIFIED' and isinstance(command, dict) and set(command) == keys,
                     'a stage outcome is uncertain or contains unexpected identity changes.')
            if stage == 'DISK_INITIALIZED':
                _require(token(command['disk_id']) == token(ids['disk_id']), 'disk identity changed during initialization.')
            if stage == 'IO_VERIFIED':
                _require(command['io_verified'] is True and isinstance(command['io_sha256'], str)
                         and bool(command['io_sha256']), 'final NTFS read/write verification is missing.')
            ids.update(command)
            verify_observation(plan, dict(identities=ids), outcome['postcondition'], stage)
            if stage == 'MIRROR_CREATED':
                ids['disk_id'] = outcome['postcondition']['disk']['id']
        _require(_same(ids, d['identities']), 'final identities disagree with verified mutation results.')
        verify_observation(plan, d, d['observed'], 'FINAL_VERIFIED')
        return source
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise ProductionError('Mode-change receipt is incomplete or malformed; human review is required.') from error
