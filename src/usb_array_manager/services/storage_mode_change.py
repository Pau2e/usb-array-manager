"""Separately authorized erasure of one proven volume, retaining its owned pool."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import traceback

from usb_array_manager.services.application_logging import logged_callback, logged_operation, operation_metadata
from usb_array_manager.services.array_recovery import ArrayRecoveryService
from usb_array_manager.services.host_preparation import now
from usb_array_manager.services.mutation_receipts import (
    MutationJournal, controlled_mutation, mutation_result, require_current_receipt_revision,
)
from usb_array_manager.services.production_planning import gib
from usb_array_manager.services.production_vhdx import ProductionError, digest, token
from usb_array_manager.services.state_file import StateFile
from usb_array_manager.services.storage_deployment import StorageDeploymentService, verify_observation
from usb_array_manager.services.storage_layout import layout_for_mode, layout_for_plan

OPERATION = 'StorageModeChangeService.change'
REMOVE_STAGE = 'REMOVE_EXISTING_VIRTUAL_DISK'
CODE_FILES = (
    'storage_mode_change.py', 'mode_change_receipts.py', 'storage_mode_change_windows.py',
    'storage_layout.py', 'storage_deployment.py', 'storage_deployment_windows.py',
    'mutation_receipts.py', 'array_recovery.py', 'recovery_completion.py',
    'recovery_continuation.py', 'recovery_volume_access.py', 'production_windows.py',
    'vhdx_write_target.py',
    'mode_change_reconciliation.py',
)


def code_hashes():
    root = Path(__file__).parent
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in CODE_FILES}


def _copy(value):
    return json.loads(json.dumps(value))


@dataclass(frozen=True)
class ModeChangeReview:
    payload_json: str

    @property
    def payload(self):
        return json.loads(self.payload_json)

    @property
    def phrase(self):
        return 'Confirm'

    def describe(self):
        p = self.payload
        old, plan = p['previous_deployment'], p['target_plan']
        source, target = layout_for_plan(old['authorized']), layout_for_plan(plan)
        lines = [
            'ERASE EXISTING ARRAY VOLUME AND CREATE A NEW EMPTY VOLUME.',
            'ALL files on this NTFS volume will be lost. Copy needed files elsewhere before confirming.',
            f'Layout: {source.label} → {target.label}',
            f'New geometry: {target.resiliency} / {target.copies} copies / {target.columns} columns / Fixed.',
            f'New planned capacity: {gib(plan["size"])} before NTFS overhead.',
            'RAID0 / Simple has no redundancy.' if target.resiliency == 'Simple' else
            'RAID10-like: Windows controls placement; fixed mirror pairs are not promised.',
            'Existing pool retained: ' + old['identities']['pool_id'],
            'Virtual disk to REMOVE: ' + old['identities']['mirror_id'],
            'Partition to REMOVE: ' + old['identities']['partition_id'],
            'NTFS volume to REMOVE: ' + old['identities']['volume_id'],
            'Current displayed letter: ' + p.get('current_letter', '?') if 'current_letter' in p else
            'Display letters never select the target. The new empty volume may receive a different letter.',
            'The four physical USB hosts and production VHDX files are retained.',
            'Close programs, Explorer windows and games using this volume. A busy volume blocks erasure.',
            'Windows capacity and geometry are checked again after removal; failure leaves RECOVERY REQUIRED.',
            'No automatic destruction, retry, rollback, pool recreation or recovery resume follows a failure.',
            'This is an erase-and-create operation, not an in-place conversion or file migration.',
        ]
        for slot, member in sorted(plan['members'].items()):
            lines += [f'Slot {slot}: physical identity {member["host_key"]["physical"]}',
                      '  Existing VHDX: ' + member['path'],
                      '  VHDX ID: ' + member['expected_image_id'],
                      '  Storage UniqueId: ' + member['virtual_identity']['physical_unique_id']]
        return '\n'.join(lines)


@dataclass(frozen=True)
class ModeChangeConfirmation:
    review: ModeChangeReview
    phrase: str

    def check(self):
        if not isinstance(self.review, ModeChangeReview) or self.phrase != 'Confirm':
            raise ProductionError('Type exactly Confirm after reviewing the array erasure plan.')


class StorageModeChangeService:
    def __init__(self, deployment, *, recovery=None, runner_factory=None):
        from usb_array_manager.services.storage_mode_change_windows import WindowsModeChangeRunner
        self.deployment = deployment
        self.preparation = deployment.preparation
        self.manifest = deployment.store
        self.recovery = recovery or ArrayRecoveryService(deployment)
        self.runner_factory = runner_factory or WindowsModeChangeRunner

    def _journal(self):
        return MutationJournal(self.preparation.store.path.parent / 'mutation_operations.json')

    def _prior_receipts(self):
        current = operation_metadata()['operation_id']
        return {i: digest(r) for i, r in self._journal().load()['operations'].items() if i != current}

    def _collect(self, runner):
        from usb_array_manager.services.mode_change_receipts import proven_deployment_receipt
        if self.preparation.elevated() is not True:
            raise ProductionError('Administrator rights are required for array mode change.')
        self.deployment._pending()
        observed = self.recovery._observe(runner)
        if observed['status'] != 'RECOVERED' or observed['blockers'] or len(observed['member_proof']) != 4:
            raise ProductionError('Mode change requires the exact fully recovered healthy four-member array.')
        data, recovery = self.deployment.store.load(), self.recovery.load()
        old, previous = data['deployment'], recovery['recovery']
        operations = self._journal().load()['operations']
        receipt = proven_deployment_receipt(old, operations)
        if previous is not None:
            prior = operations.get(previous['operation_id']) or {}
            if (previous['status'] != 'RECOVERED' or prior.get('status') != 'SUCCEEDED'
                    or digest(prior.get('postcondition')) != digest(previous)
                    or previous['source']['deployment_digest'] != digest(old)):
                raise ProductionError('Prior recovery must have a successful receipt for this exact array generation.')
        if runner.no_storage_jobs() is not True:
            raise ProductionError('Active or unknown storage jobs block changing layout.')
        live = runner.mode_change_snapshot(observed['backend_plan'], dict(old, member_proof=observed['member_proof']))
        verify_observation(observed['backend_plan'], old, live, 'FINAL_VERIFIED')
        return data, recovery, observed, live, receipt

    @staticmethod
    def _target(old, observed, mode, reviewed_at):
        layout = layout_for_mode(mode)
        if layout == layout_for_plan(old['authorized']):
            raise ProductionError('Select a different layout; the current array must not be erased for the same mode.')
        plan = _copy(observed['backend_plan'])
        for key in ('continuation', 'revision', 'finalization'):
            plan.pop(key, None)
        plan.update(geometry=layout.geometry, mirror_name=layout.name_prefix + plan['deployment_id'],
                    size=layout.conservative_size(plan['members']), reviewed_at=reviewed_at,
                    fingerprints=observed['source']['fingerprints'])
        StorageDeploymentService._validate_plan(plan)
        return plan

    @logged_operation
    def review(self, log=lambda _: None, *, mode):
        layout_for_mode(mode)
        with self.preparation.store.exclusive():
            runner = self.runner_factory()
            try:
                data, state, observed, live, receipt = self._collect(runner)
                old, previous = data['deployment'], state['recovery']
                source = dict(deployment_digest=digest(old), deployment_receipt_digest=digest(receipt),
                              recovery_digest=digest(previous), state_revision=data['_state_revision'],
                              recovery_revision=state._revision, receipt_digests=self._prior_receipts())
                payload = dict(source=source, previous_deployment=old, previous_recovery=previous,
                               target_plan=self._target(old, observed, mode, now()),
                               member_proof=observed['member_proof'], boot_time=observed['boot_time'],
                               code_hashes=code_hashes(), observed_digest=digest(live))
                log('Exact existing array and erase-and-create target reviewed; no storage changed.')
                return ModeChangeReview(json.dumps(payload, sort_keys=True))
            finally:
                runner.close()

    def _validate_review(self, approved, runner):
        if set(approved) != {'source', 'previous_deployment', 'previous_recovery', 'target_plan',
                             'member_proof', 'boot_time', 'code_hashes', 'observed_digest'}:
            raise ProductionError('Mode-change authorization is malformed.')
        data, state, observed, live, receipt = self._collect(runner)
        old, previous = data['deployment'], state['recovery']
        current_source = dict(deployment_digest=digest(old), deployment_receipt_digest=digest(receipt),
                              recovery_digest=digest(previous), state_revision=data['_state_revision'],
                              recovery_revision=state._revision, receipt_digests=self._prior_receipts())
        expected = self._target(old, observed, approved['target_plan']['geometry']['resiliency'],
                                approved['target_plan']['reviewed_at'])
        if (digest(current_source) != digest(approved['source'])
                or digest(old) != digest(approved['previous_deployment'])
                or digest(previous) != digest(approved['previous_recovery'])
                or digest(expected) != digest(approved['target_plan'])
                or digest(observed['member_proof']) != digest(approved['member_proof'])
                or observed['boot_time'] != approved['boot_time']
                or code_hashes() != approved['code_hashes'] or digest(live) != approved['observed_digest']):
            raise ProductionError('Array, source state, storage jobs or mode-change plan changed after review.')
        return data, state, observed

    @logged_operation
    def review_reconciliation(self, log=lambda _: None):
        from usb_array_manager.services.mode_change_reconciliation import ModeChangeReconciler
        return ModeChangeReconciler(self).review(logged_callback('Old-array reconciliation review', log))

    @logged_operation
    @controlled_mutation
    def reconcile(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.mode_change_reconciliation import ModeChangeReconciler
        return ModeChangeReconciler(self).execute(confirmation, logged_callback('Old-array PC reconciliation', log))

    @logged_operation
    @controlled_mutation
    def change(self, confirmation, log=lambda _: None):
        if not isinstance(confirmation, ModeChangeConfirmation):
            raise ProductionError('A separate human-confirmed array erasure plan is required.')
        confirmation.check()
        approved = confirmation.review.payload
        log = logged_callback('Array layout change', log)
        with self.preparation.store.exclusive():
            runner, started = self.runner_factory(), False
            try:
                data, state, observed = self._validate_review(approved, runner)
                old, plan = approved['previous_deployment'], approved['target_plan']
                d = dict(operation_metadata(), authorized=plan, status='RECOVERY REQUIRED', stage='PRECHECK',
                         pending_stage=None, identities=_copy(old['identities']), observed=None,
                         started_at=now(), updated_at=now(), events=[], attached_slots=['1','2','3','4'],
                         io_verified=False, exception=None, traceback=None,
                         member_proof=approved['member_proof'], previous_deployment=old,
                         previous_recovery=approved['previous_recovery'], mode_changed_from=approved['source'],
                         mode_change_authorization=approved, recovery_retired=False)
                data['deployment'] = d
                self.deployment._save(data, 'Human authorized erasing the exact existing NTFS volume and changing layout.', log)
                started = True
                self.deployment._intent(data, REMOVE_STAGE, approved, log)
                self.deployment._revalidate(plan, runner)
                runner.prove_images(plan['members'], d['member_proof'])
                old_live = runner.mode_change_snapshot(observed['backend_plan'], dict(old, member_proof=d['member_proof']))
                if digest(old_live) != approved['observed_digest']:
                    raise ProductionError('Existing array changed immediately before erasure.')
                require_current_receipt_revision()
                removed = runner.remove_existing(observed['backend_plan'], dict(old, member_proof=d['member_proof']))
                self._verify_removed(approved, removed)
                mutation_result(removed, removed['snapshot'])
                d.update(stage='POOL_CREATED', pending_stage=None, identities=dict(pool_id=old['identities']['pool_id']),
                         observed=removed['snapshot'], status='DEPLOYMENT INCOMPLETE')
                self.deployment._save(data, 'Old volume removed; same exact four-member pool verified. No pool recreation.', log)
                # Retain the complete old recovery in the active generation and its receipt.
                state['recovery'] = None
                StateFile(self.recovery.path).commit(state)
                d['recovery_retired'] = True
                d['retired_recovery_revision'] = state._revision
                self.deployment._save(data, 'Previous recovery generation archived; new volume stages require verification.', log)
                return self.deployment._run_remaining(data, runner, plan, log)
            except BaseException as error:
                if started:
                    d.update(status='RECOVERY REQUIRED', exception=str(error),
                             traceback=''.join(traceback.format_exception(error)))
                    try:
                        self.deployment._save(data, 'Layout change incomplete. Preserve all evidence; no automatic retry or rollback.', log)
                    except OSError:
                        pass
                raise
            finally:
                runner.close()

    @staticmethod
    def _verify_removed(approved, result):
        old, plan = approved['previous_deployment'], approved['target_plan']
        lock = result.get('volume_lock', {}) if isinstance(result, dict) else {}
        if (not isinstance(result, dict)
                or set(result) != {'removed_virtual_id', 'removed_volume_id', 'old_objects_absent', 'volume_lock', 'snapshot'}
                or result.get('old_objects_absent') is not True
                or token(result.get('removed_virtual_id')) != token(old['identities']['mirror_id'])
                or token(result.get('removed_volume_id')) != token(old['identities']['volume_id'])
                or digest(lock) != digest(dict(volume_id=old['identities']['volume_id'], acquired=True,
                                             flushed=True, dismounted=True, disk_offline=True))):
            raise ProductionError('Removal and exclusive-volume-lock postconditions are unproven.')
        current = dict(identities=dict(pool_id=old['identities']['pool_id']))
        verify_observation(plan, current, result['snapshot'], 'POOL_CREATED')
        if any(result['snapshot'].get(k) is not None for k in ('mirror', 'disk', 'volume')) or result['snapshot'].get('partitions') != []:
            raise ProductionError('Existing child objects are still present after removal.')


def revalidate_mode_change_context(deployment, runner):
    """Called by the existing stage engine before every subsequent native write."""
    from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
    data = deployment.store.load()
    d = data['deployment']
    if not d or 'mode_change_authorization' not in d:
        return
    approved = d['mode_change_authorization']
    current = operation_metadata()['operation_id']
    journal = MutationJournal(deployment.preparation.store.path.parent / 'mutation_operations.json')
    operations = journal.load()['operations']
    own = operations.get(current, {})
    if (data._revision != getattr(deployment, '_mode_change_state_revision', None)
            or d['operation_id'] != current or own.get('operation_type') != OPERATION
            or digest({i: digest(r) for i, r in operations.items() if i != current}) != digest(approved['source']['receipt_digests'])
            or digest(d['authorized']) != digest(approved['target_plan'])
            or digest(d['previous_deployment']) != approved['source']['deployment_digest']
            or digest(d['previous_recovery']) != approved['source']['recovery_digest']
            or runner.boot_time() != approved['boot_time'] or code_hashes() != approved['code_hashes']
            or runner.no_storage_jobs() is not True):
        raise ProductionError('Mode-change context changed; preserve the incomplete generation for human review.')
    old_ids = d['previous_deployment']['identities']
    if d['stage'] != 'PRECHECK' and any(
            key in d['identities'] and token(d['identities'][key]) == token(old_ids[key])
            for key in ('mirror_id', 'disk_id', 'partition_id', 'volume_id')):
        raise ProductionError('A supposedly new storage object reused an old identity; further writes are forbidden.')
    state = ArrayRecoveryService(deployment).load()
    expected = d.get('retired_recovery_revision') if d.get('recovery_retired') else approved['source']['recovery_revision']
    if state._revision != expected or (d.get('recovery_retired') and state['recovery'] is not None):
        raise ProductionError('Recovery generation changed during layout change.')
    ProbeCleanupGate(deployment.preparation.store).require_clear()
    require_current_receipt_revision()
