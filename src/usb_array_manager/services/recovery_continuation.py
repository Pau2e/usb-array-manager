"""Fresh confirmation after an entirely verified stopped attachment prefix."""
import json

from usb_array_manager.services.production_vhdx import ProductionError, digest, token
from usb_array_manager.services.storage_layout import layout_for_plan

OPERATION = 'ArrayRecoveryService.continue_recovery'
STOP = 'Topology or storage jobs block recovery attachment.'


def verified_prefix(previous, operations, deployment):
    from usb_array_manager.services.array_recovery import RecoveryReview, ArrayRecoveryService
    try:
        record = operations[previous['operation_id']]
        auth = previous['authorized']
        steps = record['steps']
        detached = [s for s in sorted(auth['slots']) if auth['slots'][s]['attachment'] == 'DETACHED']
        done = previous['actions']
        root = operations[deployment['operation_id']]
        expected_plan = dict(deployment['authorized'], other_pools=auth['backend_plan']['other_pools'])
        valid = (
            previous['status'] == 'RECOVERY REQUIRED' and previous['exception'] == STOP
            and record['operation_type'] == 'ArrayRecoveryService.recover'
            and record['status'] == 'NEEDS_REVIEW' and record.get('ended_at')
            and record['exception'] == STOP and record['postcondition'] is None
            and record['session_id'] == previous['session_id']
            and root['status'] == 'SUCCEEDED' and digest(root['postcondition']) == digest(deployment)
            and root['operation_type'] in {'StorageDeploymentService.deploy', 'StorageDeploymentService.continue_deployment',
                                           'StorageDeploymentService.revise_deployment', 'StorageDeploymentService.finalize_deployment'}
            and auth['backend_plan'] == expected_plan and auth['identities'] == deployment['identities']
            and auth['deployment_id'] == deployment['authorized']['deployment_id']
            and set(auth['slots']) == {'1','2','3','4'}
            and all(auth['slots'][s]['path'] == expected_plan['members'][s]['path'] for s in auth['slots'])
            and previous['source']['deployment_digest'] == digest(deployment)
            and previous['source'] == auth['source']
            and deployment['status'] == 'COMPLETE' and deployment['stage'] == 'FINAL_VERIFIED'
            and ArrayRecoveryService._binding(auth) == auth['binding']
            and json.loads(record['authorized_identity_snapshot']['review']['payload_json']) == auth
            and record['authorized_identity_snapshot']['phrase'] == RecoveryReview(json.dumps(auth)).phrase
            and digest(record['recovery_evidence']['recovery']) == digest(previous)
            and 1 <= len(done) == len(detached) - 1 <= 3 and len(steps) == len(done)
            and [a['slot'] for a in done] == detached[:len(done)]
            and [s['command'] for s in steps] == ['RECOVER_ATTACH_SLOT_' + s for s in detached[:len(done)]]
        )
        prefix = dict(auth['member_proof'])
        for action, step in zip(done, steps):
            proof = step['final_identity_proof']
            valid = valid and (
                step['result']['status'] == 'VERIFIED'
                and step['result']['command_result'] == dict(slot=action['slot'], attached=True)
                and step['result']['postcondition'] == action['proof']
                and proof['source'] == auth['source'] and proof['boot_time'] == auth['boot_time']
                and proof['slots'][action['slot']]['attachment'] == 'DETACHED'
                and set(proof['member_proof']) == set(prefix)
                and all(ArrayRecoveryService._same_attachment(p, proof['member_proof'][s]) for s, p in prefix.items()))
            prefix[action['slot']] = action['proof']
        for slot, proof in prefix.items():
            member = expected_plan['members'][slot]
            valid = valid and (token(proof['physical_unique_id']) == token(member['virtual_identity']['physical_unique_id'])
                               and token(proof['image_id']) == token(member['expected_image_id'])
                               and proof['path'] == member['path'] and proof['logical_bytes'] == member['logical_bytes'])
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError('Continuation requires the exact fully verified prefix, unchanged receipt and no unverified later intent.')
    source = dict(operation_id=previous['operation_id'], receipt_digest=digest(record), recovery_digest=digest(previous),
                deployment_digest=digest(deployment), deployment_receipt_digest=digest(root),
                boot_time=auth['boot_time'], preserved=prefix, remaining=detached[len(done):])
    if 'log_prepared' in auth:
        source['log_prepared'] = auth['log_prepared']
    return source


def validate_attach_jobs(jobs, plan, identities):
    """This exception authorizes original-file attach only, never a pool write."""
    if layout_for_plan(plan).resiliency != 'Mirror':
        raise ProductionError('The suspended mirror-repair exception is forbidden for Simple recovery.')
    if not isinstance(jobs, list) or len(jobs) != 1:
        raise ProductionError('Recovery requires quiet storage or one exact suspended owned repair job.')
    j = jobs[0]
    try:
        mirror, = j['mirrors']
        valid = (
            isinstance(j['id'], str) and bool(j['id'].strip())
            and isinstance(j['object_id'], str) and bool(j['object_id'].strip())
            and j['name'] == plan['mirror_name'] + '-Repair'
            and j['state'] == 'Suspended' and j['operational'] == ['OK']
            and type(j['percent']) is int and j['percent'] == 0
            and type(j['error']) is int and j['error'] == 40000
            and j['description'] in (None, '') and j['background'] is True
            and type(j['processed']) is int and j['processed'] == 0
            and type(j['total']) is int and j['total'] > 0
            and token(mirror['id']) == token(identities['mirror_id'])
            and list(map(token, mirror['pool_ids'])) == [token(identities['pool_id'])]
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        valid = False
    if not valid:
        raise ProductionError('Storage job is not the exact suspended background repair of this existing mirror.')
    return dict(mode='OWN_SUSPENDED_REPAIR', jobs=jobs)


def require_recovery_job_profile(plan, jobs):
    """An archived Simple continuation must prove quiet jobs, never mirror repair."""
    if layout_for_plan(plan).resiliency == 'Simple' and jobs != dict(mode='QUIET', jobs=[]):
        raise ProductionError('Simple recovery requires quiet jobs; mirror repair evidence cannot authorize it.')


def source_for_service(service):
    from usb_array_manager.services.mutation_receipts import MutationJournal
    from usb_array_manager.services.application_logging import operation_metadata
    journal = MutationJournal(service.preparation.store.path.parent / 'mutation_operations.json').summary()
    operations = journal['operations']
    if any(r['operation_type'] == OPERATION and r['steps'] and r['status'] != 'SUCCEEDED'
           and r['operation_id'] not in journal['resolved_operations'] for r in operations.values()):
        raise ProductionError('A continuation intent already exists; reconcile its outcome before further attachment.')
    previous = service.load()['recovery']
    if not isinstance(previous, dict):
        raise ProductionError('No stopped recovery exists to continue.')
    deployment = service.deployment.store.load()['deployment']
    if any(r['operation_id'] not in {previous['operation_id'], operation_metadata()['operation_id']} for r in journal['pending']):
        raise ProductionError('An unrelated incomplete mutation blocks recovery continuation.')
    return verified_prefix(previous, operations, deployment)


def resolved_recovery_continuations(operations):
    from usb_array_manager.services.array_recovery import RecoveryReview, ArrayRecoveryService
    from usb_array_manager.services.storage_deployment import verify_observation
    resolved = {}
    for identifier, record in operations.items():
        if record['operation_type'] != OPERATION or record['status'] != 'SUCCEEDED':
            continue
        try:
            result = record['postcondition']
            previous, deployment = result['previous_recovery'], result['deployment_snapshot']
            source = verified_prefix(previous, operations, deployment)
            auth = json.loads(record['authorized_identity_snapshot']['review']['payload_json'])
            require_recovery_job_profile(auth['backend_plan'], auth['recovery_jobs'])
            final = result['result']
            d = dict(deployment, member_proof=final['member_proof'])
            verify_observation(final['backend_plan'], d, final['live'], 'FINAL_VERIFIED')
            valid = (
                result['status'] == final['status'] == 'RECOVERED' and not final['blockers']
                and final.get('storage_jobs_quiet') is True
                and final['backend_plan'] == auth['backend_plan'] and final['identities'] == auth['identities']
                and result['operation_id'] == identifier and record.get('ended_at')
                and auth == result['authorized'] and auth['continuation'] == result['continued_from'] == source
                and auth['source'] == final['source'] and auth['boot_time'] == final['boot_time'] == source['boot_time']
                and auth['binding'] == ArrayRecoveryService._binding(auth)
                and record['authorized_identity_snapshot']['phrase'] == RecoveryReview(json.dumps(auth)).phrase
                and [s['command'] for s in record['steps']] == ['RECOVER_ATTACH_SLOT_' + s for s in source['remaining']]
                and [a['slot'] for a in result['actions']] == source['remaining']
                and all(ArrayRecoveryService._same_attachment(p, final['member_proof'][s]) for s, p in source['preserved'].items())
                and all(s['result']['status'] == 'VERIFIED'
                        and s['result']['command_result'] == dict(slot=a['slot'], attached=True)
                        and s['result']['postcondition'] == a['proof']
                        and ArrayRecoveryService._same_attachment(a['proof'], final['member_proof'][a['slot']])
                        and s['final_identity_proof']['source'] == auth['source']
                        and s['final_identity_proof']['boot_time'] == auth['boot_time']
                        and s['final_identity_proof']['slots'][a['slot']]['attachment'] == 'DETACHED'
                        and set(s['final_identity_proof']['member_proof']) == set(source['preserved'])
                        and all(ArrayRecoveryService._same_attachment(p, s['final_identity_proof']['member_proof'][k])
                                for k, p in source['preserved'].items())
                        for a, s in zip(result['actions'], record['steps']))
            )
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
            valid = False
        if valid:
            resolved[source['operation_id']] = identifier
    return resolved
