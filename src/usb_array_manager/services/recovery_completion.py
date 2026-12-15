"""Evidence-only reconciliation after every original attachment was verified."""
import json
import re

from usb_array_manager.services.production_vhdx import ProductionError, digest, token
from usb_array_manager.services.recovery_continuation import (
    verified_prefix, require_recovery_job_profile, terminal_reattachment_without_letter,
)
from usb_array_manager.services.storage_layout import layout_for_plan
from usb_array_manager.services.mode_change_receipts import proven_deployment_receipt

OPERATION = 'ArrayRecoveryService.restore_access'
FINAL_STOPS = {
    'Existing pool/mirror/NTFS could not be proven after attachment.',
    'Existing Windows storage job has not reached a proven successful terminal state.',
    'Existing volume is healthy but has no drive letter; review restoring access.',
}


def _final_stop_matches(message, plan):
    if layout_for_plan(plan).resiliency == 'Simple':
        return message in ((FINAL_STOPS - {'Existing pool/mirror/NTFS could not be proven after attachment.'})
                           | {'Existing pool/Simple virtual disk/NTFS could not be proven after attachment.'})
    return message in FINAL_STOPS


def _same_proofs(expected, current):
    from usb_array_manager.services.array_recovery import ArrayRecoveryService
    return (isinstance(current, dict) and set(current) == set(expected)
            and all(ArrayRecoveryService._same_attachment(p, current[s]) for s, p in expected.items()))


def access_only_source(previous, operations, deployment, observed):
    """Bind a clean letter-only action to proven deployment and current members.

    This never resolves an interrupted mutation. Its receipt anchors remain
    nonempty even though there are no pending operations to reconcile.
    """
    from usb_array_manager.services.storage_deployment import verify_observation
    try:
        identifier = deployment['operation_id']
        root = proven_deployment_receipt(deployment, operations)
        plan = dict(deployment['authorized'], other_pools=observed['backend_plan']['other_pools'])
        proof = observed['member_proof']
        valid = (
            deployment['status'] == 'COMPLETE' and deployment['stage'] == 'FINAL_VERIFIED'
            and root['status'] == 'SUCCEEDED' and digest(root['postcondition']) == digest(deployment)
            and observed['status'] in {'ACCESS REQUIRED', 'RECOVERED'}
            and not observed['blockers'] and not observed['history_blockers']
            and observed['source']['deployment_digest'] == digest(deployment)
            and observed['backend_plan'] == plan and observed['identities'] == deployment['identities']
            and observed['deployment_id'] == plan['deployment_id']
            and isinstance(observed['boot_time'], str) and bool(observed['boot_time'])
            and set(proof) == set(observed['slots']) == {'1', '2', '3', '4'})
        for slot, member in plan['members'].items():
            row, current = observed['slots'][slot], proof[slot]
            valid = valid and (
                row['usb'] == row['file'] == 'PRESENT' and row['identity'] == 'PROVEN'
                and row['attachment'] == 'ATTACHED' and row['path'] == member['path']
                and current['attached'] is True and current['path'] == member['path']
                and current['logical_bytes'] == member['logical_bytes']
                and token(current['image_id']) == token(member['expected_image_id'])
                and token(current['physical_unique_id']) == token(member['virtual_identity']['physical_unique_id']))
        for field in ('image_id', 'physical_unique_id', 'physical_object_id', 'physical_device_id', 'device_path'):
            values = [token(p[field]) for p in proof.values()]
            valid = valid and all(values) and len(set(values)) == 4
        verify_observation(plan, dict(deployment, member_proof=proof), observed['live'],
                           'FINAL_VERIFIED', require_drive_letter=False)
        receipts = {identifier: digest(root)}
        if previous is not None:
            record = operations[previous['operation_id']]
            if previous['status'] in {'MUTATING', 'RECOVERY REQUIRED'}:
                from usb_array_manager.services.attachment_reconciliation import reconciliation_for
                identifier, reconciliation = reconciliation_for(previous, operations, deployment)
                receipts[identifier] = digest(reconciliation)
            else:
                valid = valid and (
                    (previous['status'] == 'RECOVERED' or terminal_reattachment_without_letter(previous, operations))
                    and record['status'] == 'SUCCEEDED'
                    and record['operation_type'] in {'ArrayRecoveryService.recover', 'ArrayRecoveryService.continue_recovery', OPERATION}
                    and digest(record['postcondition']) == digest(previous))
            receipts[previous['operation_id']] = digest(record)
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError('Clean volume access requires a proven deployment, terminal history and four healthy original attachments.')
    return dict(access_only=True, pending_operation_ids=[], receipt_digests=receipts,
                recovery_digest=digest(previous), deployment_digest=digest(deployment),
                deployment_receipt_digest=digest(root), boot_time=observed['boot_time'],
                source=observed['source'], preserved=proof)


def completion_source(previous, operations, deployment):
    """Accept a fully verified last attach, never an unknown attachment outcome."""
    from usb_array_manager.services.array_recovery import ArrayRecoveryService, RecoveryReview
    if isinstance(previous, dict) and operations.get(previous.get('operation_id'), {}).get('operation_type') == 'ArrayRecoveryService.recover':
        return _normal_completion_source(previous, operations, deployment)
    try:
        source = verified_prefix(previous['previous_recovery'], operations, deployment)
        record = operations[previous['operation_id']]
        auth = previous['authorized']
        require_recovery_job_profile(auth['backend_plan'], auth['recovery_jobs'])
        remaining, = source['remaining']
        action, = previous['actions']
        step, = record['steps']
        pre = step['final_identity_proof']
        expected_plan = dict(deployment['authorized'], other_pools=auth['backend_plan']['other_pools'])
        valid = (
            previous['status'] == 'RECOVERY REQUIRED' and _final_stop_matches(previous['exception'], auth['backend_plan'])
            and record['operation_type'] == 'ArrayRecoveryService.continue_recovery'
            and record['status'] == 'NEEDS_REVIEW' and bool(record.get('ended_at'))
            and record['exception'] == previous['exception'] and record['postcondition'] is None
            and all(record[k] == previous[k] for k in ('session_id', 'app_version', 'git_revision'))
            and digest(record['recovery_evidence']['recovery']) == digest(previous)
            and previous['continued_from'] == auth['continuation'] == source
            and previous['source'] == auth['source']
            and auth['source']['deployment_digest'] == digest(deployment)
            and auth['boot_time'] == source['boot_time']
            and auth['backend_plan'] == expected_plan and auth['identities'] == deployment['identities']
            and auth['deployment_id'] == expected_plan['deployment_id']
            and auth['binding'] == ArrayRecoveryService._binding(auth)
            and json.loads(record['authorized_identity_snapshot']['review']['payload_json']) == auth
            and record['authorized_identity_snapshot']['phrase'] == RecoveryReview(json.dumps(auth)).phrase
            and _same_proofs(source['preserved'], auth['member_proof'])
            and set(auth['slots']) == {'1', '2', '3', '4'}
            and all(auth['slots'][s]['path'] == expected_plan['members'][s]['path']
                    and auth['slots'][s]['attachment'] == ('DETACHED' if s == remaining else 'ATTACHED')
                    for s in auth['slots'])
            and action['slot'] == remaining and step['command'] == 'RECOVER_ATTACH_SLOT_' + remaining
            and step['result']['status'] == 'VERIFIED'
            and step['result']['command_result'] == dict(slot=remaining, attached=True)
            and step['result']['postcondition'] == action['proof']
            and pre['source'] == auth['source'] and pre['boot_time'] == auth['boot_time']
            and pre['backend_plan'] == auth['backend_plan'] and pre['identities'] == auth['identities']
            and pre['slots'][remaining]['attachment'] == 'DETACHED'
            and _same_proofs(source['preserved'], pre['member_proof'])
        )
        preserved = dict(source['preserved'], **{remaining: action['proof']})
        valid = valid and set(preserved) == {'1', '2', '3', '4'}
        for s, proof in preserved.items():
            member = expected_plan['members'][s]
            valid = valid and (
                proof['attached'] is True and proof['path'] == member['path']
                and proof['logical_bytes'] == member['logical_bytes']
                and token(proof['image_id']) == token(member['expected_image_id'])
                and token(proof['physical_unique_id']) == token(member['virtual_identity']['physical_unique_id']))
        for field in ('image_id', 'physical_unique_id', 'physical_object_id', 'physical_device_id', 'device_path'):
            values = [token(p[field]) for p in preserved.values()]
            valid = valid and all(values) and len(set(values)) == 4
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError('Access restoration requires every original attach to have a matching verified receipt; uncertain intents remain blocked.')
    identifiers = [source['operation_id'], previous['operation_id']]
    return dict(pending_operation_ids=identifiers,
                receipt_digests={i: digest(operations[i]) for i in identifiers},
                recovery_digest=digest(previous), deployment_digest=digest(deployment),
                deployment_receipt_digest=source['deployment_receipt_digest'],
                boot_time=auth['boot_time'], source=auth['source'], preserved=preserved)


def _normal_completion_source(previous, operations, deployment):
    from usb_array_manager.services.array_recovery import ArrayRecoveryService, RecoveryReview
    try:
        record = operations[previous['operation_id']]
        root = proven_deployment_receipt(deployment, operations)
        auth = previous['authorized']
        expected_plan = dict(deployment['authorized'], other_pools=auth['backend_plan']['other_pools'])
        remaining = [s for s in sorted(auth['slots']) if auth['slots'][s]['attachment'] == 'DETACHED']
        attached = {s for s in auth['slots'] if auth['slots'][s]['attachment'] == 'ATTACHED'}
        valid = (
            previous['status'] == 'RECOVERY REQUIRED' and _final_stop_matches(previous['exception'], auth['backend_plan'])
            and record['status'] == 'NEEDS_REVIEW' and bool(record.get('ended_at'))
            and record['exception'] == previous['exception'] and record['postcondition'] is None
            and record['operation_type'] == 'ArrayRecoveryService.recover'
            and all(record[k] == previous[k] for k in ('session_id', 'app_version', 'git_revision'))
            and digest(record['recovery_evidence']['recovery']) == digest(previous)
            and previous['source'] == auth['source']
            and root['status'] == 'SUCCEEDED' and digest(root['postcondition']) == digest(deployment)
            and deployment['status'] == 'COMPLETE' and deployment['stage'] == 'FINAL_VERIFIED'
            and auth['source']['deployment_digest'] == digest(deployment)
            and auth['backend_plan'] == expected_plan and auth['identities'] == deployment['identities']
            and auth['deployment_id'] == expected_plan['deployment_id'] and not auth.get('continuation')
            and auth['binding'] == ArrayRecoveryService._binding(auth)
            and json.loads(record['authorized_identity_snapshot']['review']['payload_json']) == auth
            and record['authorized_identity_snapshot']['phrase'] == RecoveryReview(json.dumps(auth)).phrase
            and set(auth['slots']) == {'1', '2', '3', '4'} and set(auth['member_proof']) == attached
            and len(remaining) >= 1 and len(previous['actions']) == len(record['steps']) == len(remaining)
            and [a['slot'] for a in previous['actions']] == remaining
            and all(auth['slots'][s]['path'] == expected_plan['members'][s]['path'] for s in auth['slots']))
        preserved = dict(auth['member_proof'])
        for action, step in zip(previous['actions'], record['steps']):
            slot = action['slot']
            pre = step['final_identity_proof']
            valid = valid and (
                step['command'] == 'RECOVER_ATTACH_SLOT_' + slot and step['result']['status'] == 'VERIFIED'
                and step['result']['command_result'] == dict(slot=slot, attached=True)
                and step['result']['postcondition'] == action['proof']
                and pre['source'] == auth['source'] and pre['boot_time'] == auth['boot_time']
                and pre['backend_plan'] == auth['backend_plan'] and pre['identities'] == auth['identities']
                and pre['slots'][slot]['attachment'] == 'DETACHED'
                and _same_proofs(preserved, pre['member_proof']))
            preserved[slot] = action['proof']
        valid = valid and set(preserved) == {'1', '2', '3', '4'}
        for s, proof in preserved.items():
            member = expected_plan['members'][s]
            valid = valid and (
                proof['attached'] is True and proof['path'] == member['path']
                and proof['logical_bytes'] == member['logical_bytes']
                and token(proof['image_id']) == token(member['expected_image_id'])
                and token(proof['physical_unique_id']) == token(member['virtual_identity']['physical_unique_id']))
        for field in ('image_id', 'physical_unique_id', 'physical_object_id', 'physical_device_id', 'device_path'):
            values = [token(p[field]) for p in preserved.values()]
            valid = valid and all(values) and len(set(values)) == 4
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError('Access restoration requires all normal-recovery attachment intents to have verified outcomes.')
    return dict(pending_operation_ids=[previous['operation_id']],
                receipt_digests={previous['operation_id']: digest(record)},
                recovery_digest=digest(previous), deployment_digest=digest(deployment),
                deployment_receipt_digest=digest(root), boot_time=auth['boot_time'],
                source=auth['source'], preserved=preserved)


def validated_recovery_completions(operations):
    """Validate access receipts, including clean actions with no history to resolve."""
    from usb_array_manager.services.array_recovery import ArrayRecoveryService, RecoveryReview
    from usb_array_manager.services.storage_deployment import verify_observation
    validated = {}
    for identifier, record in operations.items():
        if record.get('operation_type') != OPERATION or record.get('status') != 'SUCCEEDED':
            continue
        try:
            result = record['postcondition']
            deployment = result['deployment_snapshot']
            auth = json.loads(record['authorized_identity_snapshot']['review']['payload_json'])
            if auth['completion'].get('access_only') is True:
                source = access_only_source(result['previous_recovery'], operations, deployment, auth)
            else:
                source = completion_source(result['previous_recovery'], operations, deployment)
            final = result['result']
            access = auth['volume_access']
            letter = access['target_letter']
            volume_id = deployment['identities']['volume_id']
            verify_observation(final['backend_plan'], dict(deployment, member_proof=final['member_proof']),
                               final['live'], 'FINAL_VERIFIED')
            valid = (
                result['status'] == final['status'] == 'RECOVERED' and not final['blockers']
                and final.get('storage_jobs_quiet') is True
                and record.get('ended_at') and result['operation_id'] == identifier
                and all(record[k] == result[k] for k in ('session_id', 'app_version', 'git_revision'))
                and digest(auth) == digest(result['authorized'])
                and digest(auth['completion']) == digest(result['completed_from']) == digest(source)
                and auth['source'] == final['source'] == source['source']
                and auth['boot_time'] == final['boot_time'] == source['boot_time']
                and auth['backend_plan'] == final['backend_plan']
                and auth['identities'] == final['identities'] == deployment['identities']
                and auth['binding'] == ArrayRecoveryService._binding(auth)
                and record['authorized_identity_snapshot']['phrase'] == RecoveryReview(json.dumps(auth)).phrase
                and _same_proofs(source['preserved'], auth['member_proof'])
                and _same_proofs(source['preserved'], final['member_proof'])
                and isinstance(letter, str) and re.fullmatch('[A-Z]', letter) is not None
                and final['live']['volume']['letter'].upper() == letter
                and set(auth['slots']) == set(final['slots']) == {'1', '2', '3', '4'}
                and all(auth['slots'][s]['attachment'] == final['slots'][s]['attachment'] == 'ATTACHED'
                        and auth['slots'][s]['path'] == auth['backend_plan']['members'][s]['path'] for s in auth['slots']))
            if access['current_letter']:
                valid = valid and access['current_letter'].upper() == letter and not record['steps'] and not result['actions']
            else:
                action, = result['actions']
                step, = record['steps']
                pre = step['final_identity_proof']
                command_result = dict(letter=letter, volume_id=volume_id)
                valid = valid and (
                    access['available'] is True
                    and action == dict(command_result, proof=final['live'])
                    and step['command'] == 'RESTORE_EXISTING_VOLUME_LETTER_' + letter
                    and step['result']['status'] == 'VERIFIED'
                    and step['result']['command_result'] == command_result
                    and step['result']['postcondition'] == final['live']
                    and pre['source'] == auth['source'] and pre['boot_time'] == auth['boot_time']
                    and pre['backend_plan'] == auth['backend_plan'] and pre['identities'] == auth['identities']
                    and _same_proofs(source['preserved'], pre['member_proof'])
                    and pre['live']['volume']['letter'] == ''
                    and token(pre['live']['volume']['id']) == token(volume_id)
                    and all(pre['slots'][s]['attachment'] == 'ATTACHED' for s in auth['slots']))
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
            valid = False
        if valid:
            validated[identifier] = source
    return validated


def resolved_recovery_completions(operations):
    """Only validated mounted final proof resolves an exact pending source record."""
    return {pending: identifier for identifier, source in validated_recovery_completions(operations).items()
            for pending in source['pending_operation_ids']}
