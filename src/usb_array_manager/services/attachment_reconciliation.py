"""PC-only resolution of an interrupted normal recovery with all originals present."""
import json
import re

from usb_array_manager.services.application_logging import operation_metadata
from usb_array_manager.services.mode_change_receipts import proven_deployment_receipt
from usb_array_manager.services.mutation_receipts import MutationJournal
from usb_array_manager.services.production_vhdx import ProductionError, digest, token
from usb_array_manager.services.storage_layout import layout_for_plan

OPERATION = 'ArrayRecoveryService.reconcile_attachments'
COMMAND = 'RECONCILE_ATTACHMENT_PC_HISTORY'
NORMAL_RECOVERY = 'ArrayRecoveryService.recover'
CONTINUATION = 'ArrayRecoveryService.continue_recovery'
SLOTS = {'1', '2', '3', '4'}


def require(condition, message):
    if not condition:
        raise ProductionError(message)


def pending_operation_ids(source):
    """Stopped receipts one reconciliation resolves; older sources name only one."""
    return source.get('pending_operation_ids', [source['operation_id']])


def _reboot_parent(previous, operations, deployment):
    """A stopped reattachment after reboot must bind its exact verified source."""
    from usb_array_manager.services.recovery_continuation import stopped_attachment_source

    parent = previous['continued_from']
    require(isinstance(parent, dict) and parent.get('after_reboot') is True
            and previous['authorized'].get('continuation') == parent
            and digest(previous['deployment_snapshot']) == digest(deployment)
            and stopped_attachment_source(previous['previous_recovery'], operations, deployment) == parent,
            'The stopped reattachment after reboot is not bound to its verified source.')
    return parent


def original_proof(member, proof):
    return (proof['attached'] is True and proof['path'] == member['path']
            and type(proof['logical_bytes']) is int and proof['logical_bytes'] == member['logical_bytes']
            and token(proof['image_id']) == token(member['expected_image_id'])
            and token(proof['physical_unique_id']) == token(member['virtual_identity']['physical_unique_id']))


def slot_states(rows, members, attached):
    return set(rows) == SLOTS and all(
        row['path'] == members[slot]['path']
        and row['usb'] == row['file'] == 'PRESENT' and row['identity'] == 'PROVEN'
        and row['attachment'] == ('ATTACHED' if slot in attached else 'DETACHED')
        for slot, row in rows.items())


def interrupted_source(previous, operations, deployment):
    """Check every original intent without inferring the result of a dispatch."""
    from usb_array_manager.services.array_recovery import ArrayRecoveryService, RecoveryReview
    from usb_array_manager.services.recovery_completion import _same_proofs
    from usb_array_manager.services.recovery_continuation import require_recovery_job_profile

    try:
        identifier = previous['operation_id']
        record = operations[identifier]
        # A reattachment after reboot that stopped on a final-inventory timeout
        # is resolved here too, never by another continuation.
        reboot = record['operation_type'] == CONTINUATION
        parent = _reboot_parent(previous, operations, deployment) if reboot else None
        root = proven_deployment_receipt(deployment, operations)
        auth = previous['authorized']
        plan = deployment['authorized']
        members = plan['members']
        attached = dict(auth['member_proof'])
        detached = sorted(SLOTS - attached.keys())
        steps = record['steps']
        actions = previous['actions']
        require(
            layout_for_plan(plan).resiliency == 'Simple'
            and record['operation_type'] in {NORMAL_RECOVERY, CONTINUATION}
            and record['status'] in {'MUTATING', 'NEEDS_REVIEW'} and record['postcondition'] is None
            and record['authorization_result'] == 'VALIDATED_BY_PRODUCTION_SERVICE'
            and all(record[k] == previous[k] for k in ('operation_id', 'session_id', 'app_version', 'git_revision'))
            and previous['source'] == auth['source']
            and auth['source']['deployment_digest'] == digest(deployment)
            and auth['backend_plan'] == dict(plan, other_pools=auth['backend_plan']['other_pools'])
            and auth['identities'] == deployment['identities']
            and auth['deployment_id'] == plan['deployment_id']
            and isinstance(auth['boot_time'], str) and auth['boot_time']
            and auth['status'] == 'READY TO REATTACH' and not auth['blockers'] and not auth['history_blockers']
            and not any(k in auth for k in ('completion', 'attachment_reconciliation'))
            and ('continuation' in auth) == reboot
            and auth['binding'] == ArrayRecoveryService._binding(auth)
            and digest(json.loads(record['authorized_identity_snapshot']['review']['payload_json'])) == digest(auth)
            and record['authorized_identity_snapshot']['phrase'] == RecoveryReview(json.dumps(auth)).phrase
            and slot_states(auth['slots'], members, attached)
            and detached and len(steps) == len(detached)
            and [a['slot'] for a in actions] == detached[:len(actions)]
            and len(detached) - 1 <= len(actions) <= len(detached),
            'The stopped operation is not an exact normal Simple attachment chain.')
        if reboot:
            require_recovery_job_profile(plan, auth['recovery_jobs'])
            require(auth['continuation'] == parent and not attached and auth['pool_present'] is False
                    and auth['boot_time'] != parent['boot_time'] and 'log_prepared' not in auth,
                    'The stopped reattachment did not start from four detached originals on a new boot.')
        if record['status'] == 'NEEDS_REVIEW':
            require(previous['status'] == 'RECOVERY REQUIRED' and record['ended_at']
                    and record['exception'] == previous['exception']
                    and digest(record['recovery_evidence']['recovery']) == digest(previous),
                    'The failed receipt does not match saved recovery history.')
        else:
            require(previous['status'] == 'MUTATING', 'Interrupted recovery state does not match its intent.')

        for slot, proof in attached.items():
            require(original_proof(members[slot], proof), 'An original preserved member is unproven.')
        for index, (slot, step) in enumerate(zip(detached, steps)):
            pre = step['final_identity_proof']
            require(step['command'] == 'RECOVER_ATTACH_SLOT_' + slot
                    and all(pre[k] == auth[k] for k in ('source', 'boot_time', 'backend_plan', 'identities'))
                    and slot_states(pre['slots'], members, attached) and _same_proofs(attached, pre['member_proof'])
                    and not pre['blockers'] and not pre['history_blockers'],
                    'An attachment intent has unexpected targets, topology or preconditions.')
            proof = actions[index]['proof'] if index < len(actions) else None
            result = step['result']
            if result is None:
                require(index == len(steps) - 1, 'Only the final attachment intent may lack an outcome.')
            else:
                require(proof is not None and digest(result) == digest(dict(
                    status='VERIFIED', command_result=dict(slot=slot, attached=True), postcondition=proof)),
                    'An attachment outcome conflicts with the original action.')
            if index < len(actions):
                require(original_proof(members[slot], proof), 'An attachment outcome names a different member.')
                attached[slot] = proof

        receipts = {identifier: digest(record)}
        if 'log_prepared' in auth:
            matches = [
                (key, log) for key, log in operations.items()
                if log['operation_type'] == 'ArrayRecoveryService.recover_logs' and log['status'] == 'SUCCEEDED'
                and log['postcondition']['source']['deployment_digest'] == digest(deployment)
                and log['postcondition']['boot_time'] == auth['boot_time']
                and {a['slot']: a['result'] for a in log['postcondition']['actions']} == auth['log_prepared']
            ]
            require(len(matches) == 1, 'Original VHDX log preparation history is unproven.')
            key, log = matches[0]
            receipts[key] = digest(log)
        source = dict(operation_id=identifier, receipt_digests=receipts, recovery_digest=digest(previous),
                      deployment_digest=digest(deployment), deployment_receipt_digest=digest(root))
        if reboot:
            # The original stopped recovery stays pending until its continuation
            # succeeds, so this record resolves both receipts together.
            receipts.update(parent['receipt_digests'])
            source['pending_operation_ids'] = [parent['operation_id'], identifier]
        return source
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ProductionError('Interrupted attachment evidence is incomplete.') from error


def verify_current(deployment, operations, observed):
    from usb_array_manager.services.recovery_completion import access_only_source

    # Reuse the exact healthy NTFS and current member validator. There is no
    # access action here and no prior receipt is treated as an attach success.
    access_only_source(None, operations, deployment, observed)
    require(observed['pool_present'] is True and observed['storage_jobs_quiet'] is True
            and observed['status'] == ('RECOVERED' if observed['live']['volume']['letter'] else 'ACCESS REQUIRED')
            and observed['live']['mirror']['interleave'] == deployment['observed']['mirror']['interleave'],
            'Reconciliation requires the exact healthy NTFS volume and quiet storage jobs.')


def collect(service, runner, *, inspection=None):
    reader = MutationJournal(service.path.parent / 'mutation_operations.json')
    raw = reader.load()
    operations = raw['operations']
    journal = reader.summary()
    state = service.load()
    previous = state['recovery']
    deployment = service.deployment.store.load()['deployment']
    source = interrupted_source(previous, operations, deployment)
    current = operation_metadata()['operation_id']
    pending = [r for r in journal['pending'] if r['operation_id'] != current]
    require(sorted(r['operation_id'] for r in pending) == sorted(pending_operation_ids(source))
            and not any(r.get('evidence_error') for r in pending),
            'Reconciliation requires exactly the current stopped recovery and no other pending mutation.')
    require(service.preparation.elevated() is True and runner.no_storage_jobs() is True,
            'Administrator rights and quiet storage jobs are required for PC reconciliation.')
    if inspection is None:
        observed = service._observe(runner, source)
    else:
        # The read-only inspection already queried Windows. Only project away
        # history blockers after validating the sole pending receipt above.
        hardware_blockers = [b for b in inspection['blockers'] if b not in inspection['history_blockers']]
        volume = (inspection['live'] or {}).get('volume') or {}
        status = 'RECOVERED' if volume.get('letter') else 'ACCESS REQUIRED'
        observed = dict(inspection, status=status, blockers=hardware_blockers, history_blockers=[])
    observed['storage_jobs_quiet'] = runner.no_storage_jobs() is True
    verify_current(deployment, operations, observed)
    require(observed['recovery_revision'] == state._revision
            and observed['source'] == previous['source']
            and observed['backend_plan'] == previous['authorized']['backend_plan']
            and reader.load()._revision == raw._revision,
            'Recovery state, deployment, topology or journal changed during inspection.')
    observed['attachment_reconciliation'] = source
    # Exclude this operation, which gains its own durable intent during commit.
    observed['prior_journal_digest'] = digest({k: v for k, v in operations.items() if k != current})
    return observed


def review_binding(observation):
    # Free space can change without changing the reviewed identity or health.
    volume = {k: v for k, v in observation['live']['volume'].items() if k != 'free'}
    return digest(dict(observation, live=dict(observation['live'], volume=volume)))


def validate_receipt(record, operations, deployment):
    """Return the exact historical operation resolved by a terminal PC receipt."""
    from usb_array_manager.services.array_recovery import RecoveryReview

    try:
        snapshot = record['authorized_identity_snapshot']
        approved = json.loads(snapshot['review']['payload_json'])
        result = record['postcondition']
        source = interrupted_source(result['previous_recovery'], operations, deployment)
        step, = record['steps']
        require(
            record['operation_type'] == OPERATION and record['status'] == 'SUCCEEDED' and record['ended_at']
            and record['authorization_result'] == 'VALIDATED_BY_PRODUCTION_SERVICE'
            and snapshot['acknowledged'] is True and snapshot['phrase'] == RecoveryReview(json.dumps(approved)).phrase
            and approved['attachment_reconciliation'] == source
            and source['operation_id'] != record['operation_id']
            and approved['source'] == result['previous_recovery']['source']
            and approved['backend_plan'] == result['previous_recovery']['authorized']['backend_plan']
            and isinstance(approved['recovery_revision'], str) and approved['recovery_revision']
            and re.fullmatch('[0-9a-f]{64}', approved['prior_journal_digest'])
            and result['status'] == 'RECONCILED' and result['storage_changed'] is False
            and all(result[k] == record[k] for k in ('operation_id', 'session_id', 'app_version', 'git_revision'))
            and digest(result['deployment_snapshot']) == digest(deployment)
            and step['command'] == COMMAND and digest(step['final_identity_proof']) == digest(approved)
            and digest(step['result']) == digest(dict(status='VERIFIED', postcondition=result,
                                                     command_result=dict(storage_changed=False))),
            'Attachment reconciliation receipt is untrusted.')
        verify_current(deployment, operations, approved)
        return source
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ProductionError('Attachment reconciliation receipt is incomplete.') from error


def resolved_attachment_reconciliations(operations):
    """Map each stopped receipt to the one terminal reconciliation that resolves it."""
    candidates = {}
    for identifier, record in operations.items():
        if record['operation_type'] == OPERATION and record['status'] == 'SUCCEEDED':
            try:
                source = validate_receipt(record, operations, record['postcondition']['deployment_snapshot'])
            except (RuntimeError, ValueError, TypeError, KeyError):
                continue
            for pending in pending_operation_ids(source):
                candidates.setdefault(pending, []).append(identifier)
    # A receipt that conflicts on any stopped operation resolves none of them.
    conflicted = {r for receipts in candidates.values() if len(receipts) > 1 for r in receipts}
    return {pending: receipts[0] for pending, receipts in candidates.items() if receipts[0] not in conflicted}


def reconciliation_for(previous, operations, deployment):
    """Find a unique terminal proof bound to this exact previous state."""
    matches = [
        (identifier, record) for identifier, record in operations.items()
        if record['operation_type'] == OPERATION and record['status'] == 'SUCCEEDED'
        and isinstance(record['postcondition'], dict)
        and isinstance(record['postcondition'].get('previous_recovery'), dict)
        and record['postcondition']['previous_recovery'].get('operation_id') == previous['operation_id']
    ]
    require(len(matches) == 1, 'No unique terminal attachment reconciliation was proven.')
    identifier, record = matches[0]
    source = validate_receipt(record, operations, deployment)
    require(source['recovery_digest'] == digest(previous), 'Reconciled recovery history has changed.')
    return identifier, record


def terminal_recovery_parent(previous, operations, deployment, *, allow_logs=False):
    """Return the terminal receipt that proves the exact saved recovery state."""
    require(previous['source']['deployment_digest'] == digest(deployment),
            'Prior recovery belongs to a different array generation.')
    if previous['status'] in {'MUTATING', 'RECOVERY REQUIRED'}:
        return reconciliation_for(previous, operations, deployment)
    identifier = previous['operation_id']
    record = operations.get(identifier)
    require(isinstance(record, dict), 'Prior recovery must have a successful receipt for this exact array generation.')
    if allow_logs and previous['status'] == 'LOGS RECOVERED':
        valid_type = record['operation_type'] == 'ArrayRecoveryService.recover_logs'
    elif previous['status'] == 'ACCESS REQUIRED':
        from usb_array_manager.services.recovery_continuation import terminal_reattachment_without_letter
        valid_type = (record['operation_type'] == 'ArrayRecoveryService.continue_recovery'
                      and terminal_reattachment_without_letter(previous, operations))
    else:
        valid_type = previous['status'] == 'RECOVERED' and record['operation_type'] in {
            NORMAL_RECOVERY, 'ArrayRecoveryService.continue_recovery', 'ArrayRecoveryService.restore_access',
        }
    require(valid_type and record['status'] == 'SUCCEEDED' and digest(record['postcondition']) == digest(previous),
            'Prior recovery must have a successful receipt for this exact array generation.')
    return identifier, record
