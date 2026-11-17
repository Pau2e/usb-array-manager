"""Human-confirmed PC-state reconciliation when the exact old array still exists.

No attach, offline, online, delete, format or other storage mutation is available
here. Unknown or later replacement stages require a different human review.
"""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from usb_array_manager.services.application_logging import operation_metadata
from usb_array_manager.services.array_recovery import ArrayRecoveryService
from usb_array_manager.services.mode_change_receipts import (
    AUTH_KEYS, CODE_MODULES, LEGACY_CODE_MODULES, LEGACY_CONTROLLER_HASHES, _proofs, proven_deployment_receipt,
)
from usb_array_manager.services.mutation_receipts import MutationJournal, mutation_step, mutation_result
from usb_array_manager.services.production_vhdx import ProductionError, digest
from usb_array_manager.services.storage_deployment import StorageDeploymentService, verify_observation

OPERATION = 'StorageModeChangeService.reconcile'
KIND = 'RECONCILE_UNCHANGED_OLD_ARRAY'
COMMAND = 'RECONCILE_OLD_ARRAY_PC_STATE'


def _same(a, b):
    return digest(a) == digest(b)


def interrupted_source(d, operations, recovery):
    """Validate the sole initial uncertain intent; never infer its outcome."""
    try:
        r = operations[d['operation_id']]
        auth = d['mode_change_authorization']
        old = d['previous_deployment']
        original = proven_deployment_receipt(old, operations)
        step, = r['steps']
        StorageDeploymentService._validate_plan(auth['target_plan'])
        codes = auth['code_hashes']
        known_codes = (set(codes) == set(CODE_MODULES) or (
            set(codes) == set(LEGACY_CODE_MODULES)
            and codes.get('storage_mode_change.py') in LEGACY_CONTROLLER_HASHES))
        valid = (
            d['status'] == 'RECOVERY REQUIRED' and d['stage'] == 'PRECHECK'
            and d['pending_stage'] == 'REMOVE_EXISTING_VIRTUAL_DISK'
            and d['io_verified'] is False and d.get('recovery_retired') is False
            and d.get('observed') is None and _same(d['identities'], old['identities'])
            and r['operation_type'] == 'StorageModeChangeService.change'
            and r['status'] in {'MUTATING', 'NEEDS_REVIEW'} and r['postcondition'] is None
            and step['command'] == 'REMOVE_EXISTING_VIRTUAL_DISK' and step['result'] is None
            and _same(step['final_identity_proof'], auth)
            and set(auth) == AUTH_KEYS and known_codes
            and all(type(v) is str and re.fullmatch('[0-9a-f]{64}', v) for v in codes.values())
            and _same(json.loads(r['authorized_identity_snapshot']['review']['payload_json']), auth)
            and r['authorized_identity_snapshot']['phrase'] == 'Confirm'
            and _same(d['authorized'], auth['target_plan'])
            and _same(d['member_proof'], auth['member_proof'])
            and _same(old, auth['previous_deployment'])
            and _same(d['previous_recovery'], auth['previous_recovery'])
            and _same(recovery, auth['previous_recovery'])
            and _same(d['mode_changed_from'], auth['source'])
            and auth['source']['deployment_digest'] == digest(old)
            and auth['source']['deployment_receipt_digest'] == digest(original)
            and auth['source']['recovery_digest'] == digest(recovery)
            and all(i in operations and digest(operations[i]) == checksum
                    for i, checksum in auth['source']['receipt_digests'].items())
        )
        if r['status'] == 'NEEDS_REVIEW':
            valid = valid and bool(r.get('ended_at')) and _same(r['recovery_evidence']['deployment'], d)
        if recovery is not None:
            rr = operations[recovery['operation_id']]
            valid = valid and (recovery['status'] == 'RECOVERED' and rr['status'] == 'SUCCEEDED'
                               and rr['operation_type'] in {'ArrayRecoveryService.recover', 'ArrayRecoveryService.continue_recovery',
                                                            'ArrayRecoveryService.restore_access'}
                               and _same(rr['postcondition'], recovery)
                               and recovery['source']['deployment_digest'] == digest(old))
        if not valid:
            raise ProductionError('Stopped layout-change source is not an exact initial uncertain intent.')
        return dict(change_operation_id=d['operation_id'], change_receipt_digest=digest(r),
                    interrupted_deployment_digest=digest(d), old_deployment_digest=digest(old),
                    old_receipt_digest=digest(original), recovery_digest=digest(recovery))
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ProductionError('Stopped layout-change evidence is incomplete; preserve it for human review.') from error


def reconciliation_hashes():
    from usb_array_manager.services.storage_mode_change import code_hashes
    return dict(code_hashes(), **{Path(__file__).name: hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})


class _OldArrayView(ArrayRecoveryService):
    """Use the existing observer with a strictly validated historical anchor."""
    def _anchor(self, allowed=None):
        data = self.deployment.store.load()
        state = self.load()
        journal = MutationJournal(self.preparation.store.path.parent / 'mutation_operations.json')
        operations = journal.load()['operations']
        failed = data['deployment']
        source = interrupted_source(failed, operations, state['recovery'])
        current = operation_metadata()['operation_id']
        pending_ids = {r['operation_id'] for r in journal.summary()['pending']}
        if source['change_operation_id'] not in pending_ids:
            raise ProductionError('The stopped operation has already been reconciled; reload the current state.')
        if pending_ids - {current, source['change_operation_id']}:
            raise ProductionError('Other unresolved operations block old-array reconciliation.')
        from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
        ProbeCleanupGate(self.preparation.store).require_clear()
        old = failed['previous_deployment']
        if digest(self.production.manifest.load()) != old['authorized']['manifest_digest']:
            raise ProductionError('Production manifest changed; old-array reconciliation is blocked.')
        projected = dict(data, deployment=old)  # Memory only; cannot commit this projection.
        return projected, old, [], state._revision


@dataclass(frozen=True)
class ModeReconcileReview:
    payload_json: str

    @property
    def payload(self):
        return json.loads(self.payload_json)

    @property
    def phrase(self):
        return 'Confirm'

    def describe(self):
        p = self.payload
        old = p['previous_deployment']
        return '\n'.join([
            'RECONCILE PC RECORDS ONLY — KEEP THE EXISTING OLD ARRAY.',
            'The exact original pool, virtual disk, partition and healthy NTFS volume are proven present.',
            'No storage command, erasure, format, attachment or online/offline action is authorized.',
            'The failed operation and its original evidence will be retained, not deleted or rewritten.',
            'Stopped operation: ' + p['source']['change_operation_id'],
            'Existing pool: ' + old['identities']['pool_id'],
            'Existing virtual disk: ' + old['identities']['mirror_id'],
            'Existing NTFS volume: ' + old['identities']['volume_id'],
            'Current displayed letter: ' + p['observation']['live']['volume']['letter'],
            'This proves identity and health, not a checksum of every user file.',
            'After reconciliation, review and confirm any layout change separately.',
        ])


@dataclass(frozen=True)
class ModeReconcileConfirmation:
    review: ModeReconcileReview
    phrase: str

    def check(self):
        if not isinstance(self.review, ModeReconcileReview) or self.phrase != 'Confirm':
            raise ProductionError('A separate Confirm is required for PC-only old-array reconciliation.')


class ModeChangeReconciler:
    def __init__(self, service):
        self.service = service
        self.deployment = service.deployment
        self.view = _OldArrayView(self.deployment)

    def _collect(self, runner, reviewed_at):
        if self.service.preparation.elevated() is not True:
            raise ProductionError('Administrator rights are required to prove the existing array.')
        if runner.no_storage_jobs() is not True:
            raise ProductionError('Active or unknown storage jobs block old-array reconciliation.')
        observed = self.view._observe(runner)
        if observed['status'] != 'RECOVERED' or observed['blockers'] or len(observed['member_proof']) != 4:
            raise ProductionError('PC-only reconciliation requires every original member and the exact healthy old volume.')
        data = self.deployment.store.load()
        state = self.view.load()
        operations = self.service._journal().load()['operations']
        failed = data['deployment']
        old = failed['previous_deployment']
        source = interrupted_source(failed, operations, state['recovery'])
        current = dict(old, member_proof=observed['member_proof'])
        live = runner.mode_change_snapshot(observed['backend_plan'], current)
        verify_observation(observed['backend_plan'], current, live, 'FINAL_VERIFIED')
        if runner.no_storage_jobs() is not True:
            raise ProductionError('Storage jobs changed during old-array reconciliation.')
        observed['live'] = live
        source.update(state_revision=data._revision, recovery_revision=state._revision,
                      receipt_digests=self.service._prior_receipts())
        payload = dict(kind=KIND, source=source, interrupted_deployment=failed, previous_deployment=old,
                       previous_recovery=state['recovery'], observation=observed,
                       code_hashes=reconciliation_hashes(), reviewed_at=reviewed_at)
        return data, payload

    def review(self, log):
        from usb_array_manager.services.host_preparation import now
        with self.service.preparation.store.exclusive():
            runner = self.service.runner_factory()
            try:
                _, payload = self._collect(runner, now())
                log('Exact unchanged old array verified. PC-only reconciliation awaits human confirmation.')
                return ModeReconcileReview(json.dumps(payload, sort_keys=True))
            finally:
                runner.close()

    def execute(self, confirmation, log):
        if not isinstance(confirmation, ModeReconcileConfirmation):
            raise ProductionError('A separate PC-only reconciliation confirmation is required.')
        confirmation.check()
        approved = confirmation.review.payload
        with self.service.preparation.store.exclusive():
            runner = self.service.runner_factory()
            try:
                data, current = self._collect(runner, approved['reviewed_at'])
                if not _same(current, approved):
                    raise ProductionError('Old-array evidence changed after the reconciliation review.')
                mutation_step(COMMAND, approved)
                # Even the PC-only commit is revalidated after its durable intent.
                data, current = self._collect(runner, approved['reviewed_at'])
                if not _same(current, approved):
                    raise ProductionError('Old-array evidence changed before the PC-state update.')
                from usb_array_manager.services.mutation_receipts import require_current_receipt_revision
                require_current_receipt_revision()
                data['deployment'] = approved['previous_deployment']
                self.deployment.store.save(data)  # Restore exact old object; preserve its original receipt.
                if not _same(self.deployment.store.load()['deployment'], approved['previous_deployment']):
                    raise ProductionError('PC-state restoration is not proven.')
                result = dict(operation_metadata(), status='RECONCILED', storage_changed=False,
                              authorized=approved, reconciled_from=approved['source'],
                              restored_deployment=approved['previous_deployment'],
                              interrupted_deployment=approved['interrupted_deployment'],
                              previous_recovery=approved['previous_recovery'], observation=approved['observation'])
                mutation_result(dict(storage_changed=False, restored_deployment_digest=digest(data['deployment'])), result)
                log('PC-only old-array reconciliation verified. No storage changed; review a layout change separately.')
                return result
            finally:
                runner.close()


def validate_reconciliation(record, operations):
    """Pure receipt validation; no live query or journal-summary recursion."""
    try:
        p = json.loads(record['authorized_identity_snapshot']['review']['payload_json'])
        result = record['postcondition']
        old = p['previous_deployment']
        source = interrupted_source(p['interrupted_deployment'], operations, p['previous_recovery'])
        expected = {k: p['source'][k] for k in source}
        receipts = p['source']['receipt_digests']
        step, = record['steps']
        observed = p['observation']
        valid = (
            record['operation_type'] == OPERATION and record['status'] == 'SUCCEEDED' and bool(record.get('ended_at'))
            and record['authorized_identity_snapshot']['phrase'] == 'Confirm' and p['kind'] == KIND
            and _same(source, expected) and record['operation_id'] not in receipts
            and all(i in operations and digest(operations[i]) == checksum for i, checksum in receipts.items())
            and source['change_operation_id'] in receipts
            and set(p) == {'kind', 'source', 'interrupted_deployment', 'previous_deployment', 'previous_recovery',
                           'observation', 'code_hashes', 'reviewed_at'}
            and set(p['source']) == set(source) | {'state_revision', 'recovery_revision', 'receipt_digests'}
            and isinstance(p['source']['state_revision'], str) and bool(p['source']['state_revision'])
            and (p['source']['recovery_revision'] is None or isinstance(p['source']['recovery_revision'], str))
            and set(p['code_hashes']) == set(CODE_MODULES) | {Path(__file__).name}
            and all(type(v) is str and re.fullmatch('[0-9a-f]{64}', v) for v in p['code_hashes'].values())
            and _same(p['interrupted_deployment']['previous_deployment'], old)
            and observed['status'] == 'RECOVERED' and not observed['blockers'] and not observed['history_blockers']
            and _same(observed['identities'], old['identities']) and len(observed['member_proof']) == 4
            and observed['source']['deployment_digest'] == digest(old)
            and _same(observed['backend_plan'], dict(old['authorized'], other_pools=observed['backend_plan']['other_pools']))
            and result['status'] == 'RECONCILED' and result['storage_changed'] is False
            and _same(result['authorized'], p) and _same(result['reconciled_from'], p['source'])
            and _same(result['restored_deployment'], old)
            and _same(result['interrupted_deployment'], p['interrupted_deployment'])
            and _same(result['previous_recovery'], p['previous_recovery']) and _same(result['observation'], observed)
            and all(result[k] == record[k] for k in ('operation_id', 'session_id', 'app_version', 'git_revision'))
            and step['command'] == COMMAND and _same(step['final_identity_proof'], p)
            and step['result']['status'] == 'VERIFIED' and _same(step['result']['postcondition'], result)
            and _same(step['result']['command_result'], dict(storage_changed=False, restored_deployment_digest=digest(old)))
        )
        _proofs(observed['backend_plan'], observed['member_proof'])
        verify_observation(observed['backend_plan'], old, observed['live'], 'FINAL_VERIFIED')
        if not valid:
            raise ProductionError('PC-only reconciliation receipt is untrusted.')
        return source['change_operation_id']
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ProductionError('PC-only reconciliation receipt is incomplete.') from error


def resolved_reconciliations(operations):
    candidates = {}
    for identifier, record in operations.items():
        if record.get('operation_type') == OPERATION and record.get('status') == 'SUCCEEDED':
            try:
                source = validate_reconciliation(record, operations)
                candidates.setdefault(source, []).append(identifier)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                continue
    return {source: rows[0] for source, rows in candidates.items() if len(rows) == 1}
