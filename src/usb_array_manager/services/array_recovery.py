"""Human-confirmed attachment of an immutable, successfully deployed array."""
import json
import subprocess
import time
from dataclasses import dataclass

from usb_array_manager.services.application_logging import logged_operation, operation_metadata, safety_event, log_exception
from usb_array_manager.services.host_preparation import host_key, now
from usb_array_manager.services.mutation_receipts import MutationJournal, controlled_mutation, mutation_step, mutation_result
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
from usb_array_manager.services.production_vhdx import digest, ProductionError, token
from usb_array_manager.services.state_file import StateFile, observe_state_files
from usb_array_manager.services.storage_deployment import verify_observation
from usb_array_manager.services.storage_layout import layout_for_plan
from usb_array_manager.services.mode_change_receipts import proven_deployment_receipt
from usb_array_manager.services.windows_cim import DeviceDetectionError


@dataclass(frozen=True)
class RecoveryReview:
    payload_json: str

    @property
    def payload(self):
        return json.loads(self.payload_json)

    @property
    def phrase(self):
        if self.payload.get('attachment_reconciliation'):
            return 'RECONCILE ATTACHMENT RECORDS ' + self.payload['deployment_id'][:8].upper()
        if self.payload.get('completion'):
            return 'RESTORE ARRAY ACCESS ' + self.payload['deployment_id'][:8].upper()
        if (self.payload.get('continuation') or {}).get('after_reboot'):
            return 'REATTACH EXISTING ARRAY AFTER REBOOT ' + self.payload['deployment_id'][:8].upper()
        if self.payload.get('continuation'):
            return 'CONTINUE EXISTING ARRAY ' + self.payload['deployment_id'][:8].upper()
        return "RECOVER EXISTING ARRAY " + self.payload['deployment_id'][:8].upper()

    def describe(self):
        p = self.payload
        simple = (p.get('backend_plan') or {}).get('geometry', {}).get('resiliency') == 'Simple'
        object_name = 'Simple virtual disk' if simple else 'Mirror'
        lines = [
            'Reattach ONLY the exact existing detached production VHDXs.',
            ('Preserve already proven attachments, the existing pool, Simple virtual disk, partition and NTFS volume.'
             if simple else 'Preserve already proven attachments, the existing pool, mirror, partition and NTFS volume.'),
            'No creation, replacement, formatting, repair, detach or drive-letter reassignment.',
            'Pool: ' + p['identities']['pool_id'], object_name + ': ' + p['identities']['mirror_id'],
            'Volume: ' + p['identities']['volume_id'],
            *[f"Slot {s}: {r['attachment']} — {r['path']}" for s, r in p['slots'].items()],
            'Any uncertain attachment intent requires human reconciliation; no automatic replay.',
        ]
        if simple:
            lines.append('Simple stripe has one data copy and no drive-failure protection. All four original members are required.')
        if p.get('continuation'):
            if p['continuation'].get('after_reboot'):
                lines += ['The previous boot verified each attach before the final inventory timed out.',
                          'This boot verified that all four original files are detached. Review all four fresh attachments.']
            else:
                lines += ['Preserve verified slots: ' + ', '.join(p['continuation']['preserved']),
                          'Attach ONLY remaining original slots: ' + ', '.join(p['continuation']['remaining'])]
            lines += (['Storage jobs must be quiet. The suspended mirror-repair exception never applies to Simple.'] if simple else [
                      'Windows has a suspended job belonging to this exact mirror, or storage is quiet.',
                      'Attaching the original member may let Windows resume its existing background synchronization.'])
            lines += [
                      'No Repair, Resume-StorageJob, cancellation or other job mutation command is issued.']
        if p.get('attachment_reconciliation'):
            source = p['attachment_reconciliation']
            plan = p['backend_plan']
            geometry = plan['geometry']
            lines = ['Reconcile interrupted attachment history in PC records.',
                     'All four original attachments and the existing Healthy/OK NTFS volume are proven.',
                     f"Layout: {plan['size'] / 1024**3:g} GiB {geometry['provisioning']} {geometry['resiliency']}, "
                     f"{geometry['columns']} columns / {geometry['copies']} copy.",
                     'Storage jobs are quiet.',
                     'Current drive letter: ' + (p['live']['volume']['letter'] or '(none)'),
                     'Interrupted operation: ' + source['operation_id'],
                     *(['Also resolves the original stopped recovery: ' + source['pending_operation_ids'][0]]
                       if 'pending_operation_ids' in source else []),
                     'Pool: ' + p['identities']['pool_id'], object_name + ': ' + p['identities']['mirror_id'],
                     'Volume: ' + p['identities']['volume_id'],
                     *[f"Slot {s}: {r['attachment']} — {r['path']}" for s, r in p['slots'].items()],
                     'This review authorizes a journal record only. The original receipt is retained.',
                     'Restoring the drive letter requires a separate review.']
        if p.get('completion'):
            access = p['volume_access']
            lines = ['Restore access to the exact healthy existing NTFS volume.',
                     'All four original attachments are already proven; no attach is dispatched.',
                     'Pool: ' + p['identities']['pool_id'], object_name + ': ' + p['identities']['mirror_id'],
                     'Volume: ' + p['identities']['volume_id'],
                     'Current letter: ' + (access['current_letter'] or '(none)'),
                     'Reviewed access letter: ' + access['target_letter'] + ':',
                     'An occupied letter is never taken from another volume.',
                     'No create, format, repair, detach or deletion. Original receipts are retained.',
                     'Final mounted-volume verification and a successful operation receipt are required.']
            if simple:
                lines.append('Simple stripe has one data copy and no drive-failure protection.')
        return '\n'.join(lines)


@dataclass(frozen=True)
class RecoveryConfirmation:
    review: RecoveryReview
    phrase: str

    def check(self):
        if self.phrase != self.review.phrase:
            raise ProductionError('Exact existing-array recovery confirmation is required.')


@dataclass(frozen=True)
class AttachmentReconciliationConfirmation(RecoveryConfirmation):
    acknowledged: bool


class ArrayRecoveryService:
    def __init__(self, deployment):
        self.deployment = deployment
        self.production = deployment.production
        self.preparation = deployment.preparation
        self.path = self.preparation.store.path.parent / 'array_recovery.json'
        self.manifest = self

    @staticmethod
    def _host_matches(current, expected):
        # Physical reconciliation has already proved the strong USB identities.
        # A USB port location is corroboration, not a persistent member selector.
        def stable(key):
            value = dict(key)
            value['physical'] = {k: v for k, v in key['physical'].items() if k != 'location_paths'}
            return value
        return stable(current) == stable(expected)

    @staticmethod
    def _recovery_attach_jobs(runner, plan, identities):
        if layout_for_plan(plan).resiliency == 'Simple':
            if runner.no_storage_jobs() is not True:
                raise ProductionError('Active or unknown storage jobs block Simple recovery attachment.')
            return dict(mode='QUIET', jobs=[])
        return runner.recovery_attach_jobs(plan, identities)

    def load(self):
        data = StateFile(self.path).read({'schema_version': 1, 'recovery': None})
        if type(data.get('schema_version')) is not int or data['schema_version'] != 1 or 'recovery' not in data:
            raise ProductionError('Untrusted array recovery state.')
        r = data['recovery']
        if r is not None and (not isinstance(r, dict) or not {'operation_id', 'status', 'source', 'actions'} <= r.keys()
                              or r['status'] not in {'MUTATING', 'RECOVERED', 'RECOVERY REQUIRED', 'LOGS RECOVERED', 'ACCESS REQUIRED'}
                              or not isinstance(r['source'], dict) or not isinstance(r['actions'], list)):
            raise ProductionError('Incomplete array recovery evidence.')
        return data

    def _anchor(self, allowed=None):
        data = self.deployment.store.load()
        d = data['deployment']
        journal_reader = MutationJournal(self.preparation.store.path.parent / 'mutation_operations.json')
        journal = journal_reader.summary()
        receipt = journal['operations'].get(d['operation_id']) if d else None
        if (not d or d['status'] != 'COMPLETE' or d['stage'] != 'FINAL_VERIFIED'
                or not receipt or receipt['status'] != 'SUCCEEDED' or digest(receipt['postcondition']) != digest(d)):
            raise ProductionError('Recovery requires the original proven successful deployment receipt.')
        # Summary may project legacy pending messages for display. Generation
        # bindings always refer to the original stored receipt bytes/values.
        raw_operations = journal_reader.load()['operations']
        proven_deployment_receipt(d, raw_operations)
        current = operation_metadata()['operation_id']
        if allowed:
            receipts = allowed.get('receipt_digests') or {allowed['operation_id']: allowed['receipt_digest']}
            if digest(d) != allowed['deployment_digest'] or any(
                    identifier not in raw_operations or digest(raw_operations[identifier]) != checksum
                    for identifier, checksum in receipts.items()):
                raise ProductionError('Authorized recovery continuation history changed.')
            if digest(receipt) != allowed['deployment_receipt_digest']:
                raise ProductionError('Original deployment receipt changed after continuation review.')
        blockers = ['An interrupted or untrusted mutation requires human review before recovery.'] if any(
            r['operation_id'] != current and not (allowed and not r.get('evidence_error')
                and r['operation_id'] in receipts
                and digest(raw_operations[r['operation_id']]) == receipts[r['operation_id']]) for r in journal['pending']) else []
        if digest(self.production.manifest.load()) != d['authorized']['manifest_digest']:
            raise ProductionError('Production manifest changed since deployment.')
        state = self.load()
        old = state['recovery']
        if old and old['operation_id'] != current:
            if old['source'].get('deployment_digest') != digest(d):
                blockers.append('Previous recovery evidence belongs to a different array generation; human review required.')
            record = journal['operations'].get(old['operation_id'])
            permitted = allowed and old['operation_id'] in receipts and digest(old) == allowed['recovery_digest']
            terminal = old['status'] == 'RECOVERED' or (old['status'] == 'LOGS RECOVERED'
                       and record and record['operation_type'] == 'ArrayRecoveryService.recover_logs')
            if old['status'] == 'ACCESS REQUIRED' and record and record['operation_type'] == 'ArrayRecoveryService.continue_recovery':
                source = old.get('continued_from')
                terminal = (isinstance(source, dict) and source.get('after_reboot') is True
                            and journal['resolved_operations'].get(source.get('operation_id')) == old['operation_id'])
            from usb_array_manager.services.attachment_reconciliation import OPERATION as RECONCILIATION
            resolver = journal['operations'].get(journal['resolved_operations'].get(old['operation_id']))
            reconciled = (resolver and resolver['operation_type'] == RECONCILIATION
                          and digest(resolver['postcondition']['previous_recovery']) == digest(old)
                          and digest(resolver['postcondition']['deployment_snapshot']) == digest(d))
            if not permitted and not reconciled and (not terminal or not record or record['status'] != 'SUCCEEDED'
                    or digest(record['postcondition']) != digest(old)):
                blockers.append('Previous recovery has no proven successful terminal receipt; human review required.')
        ProbeCleanupGate(self.preparation.store).require_clear()
        return data, d, blockers, state._revision

    def _observe(self, runner, allowed=None):
        data, d, history_blockers, recovery_revision = self._anchor(allowed)
        previous = self.load()['recovery']
        log_prepared = None
        if previous and previous['status'] == 'LOGS RECOVERED':
            log_prepared = {a['slot']: a['result'] for a in previous['actions']}
            for slot, proof in log_prepared.items():
                runner.verify_recovered(d['authorized']['members'][slot],proof)
        plan = json.loads(json.dumps(d['authorized']))
        devices = self.production.detector()
        rows, proof, blockers, hosts = {}, {}, [], []
        for slot, member in sorted(plan['members'].items()):
            row = dict(usb='UNPROVEN', file='UNPROVEN', attachment='UNKNOWN', identity='UNPROVEN', path=member['path'])
            rows[slot] = row
            try:
                host = self.preparation.inspect(int(slot), devices, ntfs=True)
                row['usb'] = 'PRESENT'
                if not self._host_matches(host_key(host), member['host_key']) or host.host_volumes[0].identity != member['host_volume']:
                    raise ProductionError('Physical USB or host Volume GUID differs from the deployed member.')
                hosts.append(host)
                if not runner.file_exists(member['path']):
                    row['file'] = 'MISSING'
                    raise ProductionError('Owned production VHDX missing; replacement creation is forbidden.')
                runner.assert_owned(member)
                row.update(file='PRESENT', identity='PROVEN')
                if runner.is_attached(member['path']):
                    proof[slot] = runner.rediscover_attachment(member, d['member_proof'][slot])
                    row['attachment'] = 'ATTACHED'
                else:
                    row['attachment'] = 'DETACHED'
            except (OSError, RuntimeError, ValueError) as error:
                row['error'] = str(error)
                blockers.append(f'Slot {slot}: {error}')
                if row['usb'] == 'UNPROVEN':
                    row['usb'] = 'MISSING OR IDENTITY CONFLICT'
        for field in ('image_id', 'physical_unique_id', 'physical_object_id', 'physical_device_id', 'device_path'):
            values = [token(p.get(field)) for p in proof.values()]
            if any(not value for value in values) or len(set(values)) != len(values):
                raise ProductionError('Duplicate or missing current attachment identity: ' + field)
        if hosts:
            runner.validate_hosts(hosts, self.preparation.protected)
        environment = runner.environment()
        expected = {token(m['virtual_identity']['physical_unique_id']) for m in plan['members'].values()}
        others, target = [], []
        for pool in environment['pools']:
            if token(pool['id']) == token(d['identities']['pool_id']):
                target.append(pool)
            else:
                if expected & set(map(token, pool['member_ids'])):
                    raise ProductionError('An expected member belongs to an unrelated pool.')
                others.append(pool)
        if len(target) > 1:
            raise ProductionError('Ambiguous existing pool identity.')
        plan['other_pools'] = others
        if token(environment['subsystem_id']) != token(plan['subsystem_id']):
            raise ProductionError('Recorded storage subsystem identity changed.')
        live = runner.validate_recovery_pool(plan, d, proof) if target else dict(pool=None, mirror=None, volume=None)
        if blockers:
            status = 'MEMBER MISSING' if any(r['usb'] != 'PRESENT' or r['file'] == 'MISSING' for r in rows.values()) else 'BLOCKED'
        elif len(proof) == 4:
            current = dict(d, member_proof=proof)
            try:
                live = runner.snapshot(plan, current)
                verify_observation(plan, current, live, 'FINAL_VERIFIED', require_drive_letter=False)
                status = 'RECOVERED' if live['volume']['letter'] else 'ACCESS REQUIRED'
            except ProductionError as error:
                status = 'DEGRADED'
                blockers.append(str(error))
        else:
            status = 'READY TO REATTACH'
        if history_blockers:
            blockers.extend(history_blockers)
            status = 'RECOVERY REQUIRED'
        result = dict(status=status, slots=rows, member_proof=proof, live=live, blockers=blockers, history_blockers=history_blockers,
                      deployment_id=plan['deployment_id'], identities=d['identities'], backend_plan=plan,
                      source=dict(deployment_digest=digest(d), state_revision=data['_state_revision'],
                                  fingerprints=self.deployment._fingerprints()),
                      boot_time=runner.boot_time(), pool_present=bool(target), recovery_revision=recovery_revision)
        if log_prepared is not None:
            result['log_prepared'] = log_prepared
        return result

    @logged_operation
    def inspect(self, log=lambda _: None):
        with observe_state_files():
            runner = self.deployment.runner_factory()
            try:
                result = self._observe(runner)
                if result['status'] == 'RECOVERY REQUIRED':
                    try:
                        from usb_array_manager.services.recovery_continuation import source_for_service
                        source = source_for_service(self)
                        eligible = dict(result, status='READY TO REATTACH',
                                        blockers=[b for b in result['blockers'] if b not in result['history_blockers']])
                        self._check_prefix(eligible, source)
                        result['continuation_jobs'] = self._recovery_attach_jobs(runner, result['backend_plan'], result['identities'])
                        result['continuation_ready'] = True
                        result['continuation_remaining'] = source['remaining']
                        result['reattach_after_reboot'] = source.get('after_reboot') is True
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
                        result['continuation_blocker'] = str(error)
                if result['status'] in {'RECOVERY REQUIRED', 'ACCESS REQUIRED'}:
                    try:
                        from usb_array_manager.services.recovery_volume_access import access_snapshot
                        source = (self._access_only_source(result) if result['status'] == 'ACCESS REQUIRED'
                                  else self._completion_source())
                        eligible = dict(result, status=('RECOVERED' if ((result.get('live') or {}).get('volume') or {}).get('letter')
                                                       else 'ACCESS REQUIRED'),
                                        blockers=[b for b in result['blockers'] if b not in result['history_blockers']])
                        self._check_completion(eligible, source)
                        d = dict(self.deployment.store.load()['deployment'], member_proof=result['member_proof'])
                        result['volume_access'] = access_snapshot(runner, result['backend_plan'], d, live=result['live'])
                        if not result['volume_access']['available'] or runner.no_storage_jobs() is not True:
                            raise ProductionError('The original access letter is occupied or storage jobs are not quiet.')
                        result['access_ready'] = True
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
                        result['access_blocker'] = str(error)
                if (result['status'] == 'RECOVERY REQUIRED' and not result.get('access_ready')
                        and len(result['member_proof']) == 4):
                    try:
                        from usb_array_manager.services.attachment_reconciliation import collect
                        collect(self, runner, inspection=result)
                        result['attachment_reconciliation_ready'] = True
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
                        result['attachment_reconciliation_blocker'] = str(error)
                if result['status'] == 'BLOCKED' and len(result['slots']) == 4 and all(
                        'nonzero log GUID' in r.get('error','') for r in result['slots'].values()):
                    try:
                        from usb_array_manager.services.array_log_recovery import ArrayLogRecovery
                        plan=ArrayLogRecovery(self).candidate()
                        result['log_recovery_ready']=True
                        result['log_recovery_boot']=plan['boot_time']
                    except (OSError,RuntimeError,ValueError,KeyError,TypeError) as error:
                        result['log_recovery_blocker']=str(error)
                safety_event('array_recovery_observation', result=result['status'], details=result)
                return result
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
                log_exception('Array recovery inspection', 'Existing array proof is unavailable.', error)
                return dict(status='RECOVERY REQUIRED', slots={}, blockers=[str(error)], live=None)
            finally:
                runner.close()

    @staticmethod
    def _binding(observed):
        # Free-space changes and display letters do not change ownership.
        value = {k: observed[k] for k in ('slots', 'member_proof', 'source', 'boot_time', 'pool_present', 'backend_plan', 'identities', 'recovery_revision')}
        if 'log_prepared' in observed:
            value['log_prepared'] = observed['log_prepared']
        return digest(value)

    @staticmethod
    def _same_attachment(left, right):
        # CanPool is an eligibility observation, not ownership. It can become
        # false as Windows rediscovers the existing pool after our own attach.
        return (isinstance(left, dict) and isinstance(right, dict)
                and {k: v for k, v in left.items() if k != 'can_pool'} ==
                    {k: v for k, v in right.items() if k != 'can_pool'})

    @logged_operation
    def review(self, log=lambda _: None):
        with self.preparation.store.exclusive():
            result = self.inspect(log)
            if result['status'] != 'READY TO REATTACH' or result['blockers']:
                raise ProductionError('Recovery review blocked: ' + '; '.join(result['blockers'] or [result['status']]))
            result['binding'] = self._binding(result)
            return RecoveryReview(json.dumps(result, sort_keys=True))

    @logged_operation
    def review_logs(self, log=lambda _: None):
        from usb_array_manager.services.array_log_recovery import ArrayLogRecovery
        return ArrayLogRecovery(self).review(log)

    @logged_operation
    @controlled_mutation
    def recover_logs(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.array_log_recovery import ArrayLogRecovery
        return ArrayLogRecovery(self).execute(confirmation,log)

    @logged_operation
    @controlled_mutation
    def recover(self, confirmation, log=lambda _: None):
        if isinstance(confirmation, RecoveryConfirmation) and (
                confirmation.review.payload.get('continuation') or confirmation.review.payload.get('completion')):
            raise ProductionError('Use the separately confirmed continuation service.')
        return self._execute(confirmation, log)

    @logged_operation
    def review_continuation(self, log=lambda _: None):
        from usb_array_manager.services.recovery_continuation import source_for_service
        with self.preparation.store.exclusive():
            source = source_for_service(self)
            runner = self.deployment.runner_factory()
            try:
                result = self._observe(runner, source)
                self._check_prefix(result, source)
                result['continuation'] = source
                if 'log_prepared' in source:
                    result['log_prepared'] = source['log_prepared']
                    for slot in source['remaining']:
                        runner.verify_recovered(result['backend_plan']['members'][slot],source['log_prepared'][slot])
                result['recovery_jobs'] = self._recovery_attach_jobs(runner, result['backend_plan'], result['identities'])
                result['binding'] = self._binding(result)
                return RecoveryReview(json.dumps(result, sort_keys=True))
            finally:
                runner.close()

    @staticmethod
    def _check_prefix(observed, source):
        if source.get('after_reboot'):
            from usb_array_manager.services.attachment_reconciliation import slot_states
            if (observed['status'] != 'READY TO REATTACH' or observed['blockers'] or observed['member_proof']
                    or not isinstance(observed['boot_time'], str) or not observed['boot_time']
                    or observed['boot_time'] == source['boot_time'] or observed['pool_present'] is not False
                    or not slot_states(observed['slots'], observed['backend_plan']['members'], {})):
                raise ProductionError('Reattachment after reboot requires a new boot, four proven detached original members and no exposed existing pool.')
            return
        if (observed['status'] != 'READY TO REATTACH' or observed['blockers']
                or observed['boot_time'] != source['boot_time']
                or set(observed['member_proof']) != set(source['preserved'])
                or any(not ArrayRecoveryService._same_attachment(p, observed['member_proof'][s])
                       for s, p in source['preserved'].items())
                or [s for s in sorted(observed['slots']) if observed['slots'][s]['attachment'] == 'DETACHED'] != source['remaining']):
            raise ProductionError('The verified attached prefix or remaining original members changed.')

    @logged_operation
    @controlled_mutation
    def continue_recovery(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.recovery_continuation import source_for_service
        if (not isinstance(confirmation, RecoveryConfirmation) or not confirmation.review.payload.get('continuation')
                or confirmation.review.payload.get('completion')):
            raise ProductionError('A separate typed partial-recovery continuation is required.')
        source = source_for_service(self)
        if confirmation.review.payload['continuation'] != source:
            raise ProductionError('Continuation source changed after review.')
        return self._execute(confirmation, log, allowed=source)

    def _observe_after_attach(self, runner, allowed, log):
        """Read-only inventory after attachment: one recheck per query timeout, never a repeated attach."""
        try:
            return self._observe(runner, allowed)
        except DeviceDetectionError as error:
            if not isinstance(error.__cause__, subprocess.TimeoutExpired):
                raise
            log('Final Windows inventory timed out. Rechecking read-only once; no attachment is repeated.')
            return self._observe(runner, allowed)

    def _execute(self, confirmation, log, *, allowed=None):
        if not isinstance(confirmation, RecoveryConfirmation):
            raise ProductionError('Separate human recovery confirmation is required.')
        confirmation.check()
        approved = confirmation.review.payload
        with self.preparation.store.exclusive():
            runner = self.deployment.runner_factory()
            state = self.load()
            started = False
            try:
                log('Revalidating the original array; no new attachment has been dispatched.')
                current = self._observe(runner, allowed)
                if allowed and 'log_prepared' in allowed:
                    current['log_prepared'] = allowed['log_prepared']
                if (current['status'] != 'READY TO REATTACH' or self._binding(current) != approved['binding']
                        or self._binding(approved) != approved['binding']):
                    raise ProductionError('Recovery identity, state, boot or topology changed after confirmation.')
                if self.preparation.elevated() is not True:
                    raise ProductionError('Administrator rights are required for recovery attachment.')
                if allowed:
                    self._check_prefix(current, allowed)
                    if self._recovery_attach_jobs(runner, approved['backend_plan'], approved['identities']) != approved['recovery_jobs']:
                        raise ProductionError('Authorized suspended job state changed after confirmation.')
                elif runner.no_storage_jobs() is not True:
                    raise ProductionError('Active or unknown storage jobs block recovery attachment.')
                r = dict(operation_metadata(), status='MUTATING', source=approved['source'], authorized=approved,
                         actions=[], updated_at=now())
                if allowed:
                    r.update(continued_from=allowed, previous_recovery=json.loads(json.dumps(state['recovery'])),
                             deployment_snapshot=json.loads(json.dumps(self.deployment.store.load()['deployment'])))
                state['recovery'] = r
                StateFile(self.path).commit(state)
                started = True
                after_reboot = allowed and allowed.get('after_reboot')
                seen_pool = approved['pool_present']
                for slot in sorted(approved['slots']):
                    if approved['slots'][slot]['attachment'] == 'ATTACHED':
                        continue
                    log('Slot ' + slot + ': checking original file, preserved members, pool and storage jobs.')
                    fresh = self._observe(runner, allowed)
                    if fresh['recovery_revision'] != state._revision:
                        raise ProductionError('Recovery state changed before attachment intent.')
                    if seen_pool and not fresh['pool_present']:
                        raise ProductionError('The proven existing pool disappeared during recovery; preserve partial results.')
                    seen_pool = seen_pool or fresh['pool_present']
                    if fresh['source'] != approved['source'] or fresh['boot_time'] != approved['boot_time'] or fresh['blockers']:
                        raise ProductionError('Recovery source or member proof changed before attachment.')
                    if after_reboot and set(fresh['member_proof']) != {a['slot'] for a in r['actions']}:
                        raise ProductionError('An intervening attachment appeared after reboot review; no adoption.')
                    jobs_match = (self._recovery_attach_jobs(runner, approved['backend_plan'], approved['identities']) == approved['recovery_jobs']
                                  if allowed else runner.no_storage_jobs() is True)
                    if fresh['backend_plan'] != approved['backend_plan'] or not jobs_match:
                        raise ProductionError('Topology or storage jobs block recovery attachment.')
                    for previous in r['actions']:
                        if not self._same_attachment(fresh['member_proof'].get(previous['slot']), previous['proof']):
                            raise ProductionError('An already recovered attachment changed or disappeared.')
                    for existing in approved['member_proof']:
                        if not self._same_attachment(fresh['member_proof'].get(existing), approved['member_proof'][existing]):
                            raise ProductionError('A previously attached member changed after confirmation.')
                    if fresh['slots'][slot]['attachment'] != 'DETACHED':
                        raise ProductionError('Unowned intervening attachment; no adoption.')
                    if 'log_prepared' in approved:
                        runner.verify_recovered(approved['backend_plan']['members'][slot],approved['log_prepared'][slot])
                    mutation_step('RECOVER_ATTACH_SLOT_' + slot, fresh)
                    log('Slot ' + slot + ': durable intent saved; final target and job revalidation before attach.')
                    # Re-observe immediately after durable intent, before native dispatch.
                    again = self._observe(runner, allowed)
                    jobs_match = (self._recovery_attach_jobs(runner, approved['backend_plan'], approved['identities']) == approved['recovery_jobs']
                                  if allowed else runner.no_storage_jobs() is True)
                    if self._binding(again) != self._binding(fresh) or not jobs_match:
                        raise ProductionError('Recovery target changed immediately before native attachment.')
                    member = approved['backend_plan']['members'][slot]
                    if 'log_prepared' in approved:
                        runner.verify_recovered(member,approved['log_prepared'][slot])
                    runner.attach(member, permanent=True)
                    proof = runner.capture_attachment(member, self.deployment.store.load()['deployment']['member_proof'][slot])
                    r['actions'].append(dict(slot=slot, proof=proof))
                    StateFile(self.path).commit(state)
                    mutation_result(dict(slot=slot, attached=True), proof)
                    log('Slot ' + slot + ': existing production attachment verified.')
                final = self._observe_after_attach(runner, allowed, log)
                ready_states = {'RECOVERED', 'ACCESS REQUIRED'} if after_reboot else {'RECOVERED'}
                if allowed:
                    # Bounded observation only. Windows owns its background job;
                    # no repair/resume/cancel command is sent by this application.
                    for attempt in range(6):
                        if final['status'] in ready_states and runner.no_storage_jobs() is True:
                            break
                        if len(final['member_proof']) != 4 or final['source'] != approved['source']:
                            raise ProductionError('Original member proof changed while awaiting final recovery verification.')
                        log('Waiting for Windows background synchronization; read-only verification ' + str(attempt + 1) + '/6.')
                        time.sleep(1)
                        final = self._observe_after_attach(runner, allowed, log)
                    if runner.no_storage_jobs() is not True:
                        raise ProductionError('Existing Windows storage job has not reached a proven successful terminal state.')
                    if any(not self._same_attachment(p, final['member_proof'].get(s)) for s, p in allowed['preserved'].items()) or any(
                            not self._same_attachment(a['proof'], final['member_proof'].get(a['slot'])) for a in r['actions']):
                        raise ProductionError('A proven attachment changed during final recovery verification.')
                    final['storage_jobs_quiet'] = True
                r['last_observation'] = final
                if final['status'] == 'ACCESS REQUIRED' and not after_reboot:
                    raise ProductionError('Existing volume is healthy but has no drive letter; review restoring access.')
                if (final['status'] not in ready_states or final['source'] != approved['source']
                        or final['boot_time'] != approved['boot_time'] or (after_reboot and (
                            final['backend_plan'] != approved['backend_plan'] or final['pool_present'] is not True
                            or final['live']['mirror']['interleave'] != r['deployment_snapshot']['observed']['mirror']['interleave']))):
                    raise ProductionError('Existing pool/Simple virtual disk/NTFS could not be proven after attachment.'
                                          if layout_for_plan(approved['backend_plan']).resiliency == 'Simple'
                                          else 'Existing pool/mirror/NTFS could not be proven after attachment.')
                r.update(status=final['status'], result=final, updated_at=now())
                StateFile(self.path).commit(state)
                return json.loads(json.dumps(r))
            except BaseException as error:
                if started:
                    state['recovery'].update(status='RECOVERY REQUIRED', exception=str(error), updated_at=now())
                    StateFile(self.path).commit(state)
                raise
            finally:
                runner.close()

    @logged_operation
    def review_attachment_reconciliation(self, log=lambda _: None):
        from usb_array_manager.services.attachment_reconciliation import collect

        with self.preparation.store.exclusive():
            runner = self.deployment.runner_factory()
            try:
                return RecoveryReview(json.dumps(collect(self, runner), sort_keys=True))
            finally:
                runner.close()

    @logged_operation
    @controlled_mutation
    def reconcile_attachments(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.attachment_reconciliation import COMMAND, collect, review_binding
        from usb_array_manager.services.mutation_receipts import require_current_receipt_revision

        if (not isinstance(confirmation, AttachmentReconciliationConfirmation)
                or confirmation.acknowledged is not True
                or not confirmation.review.payload.get('attachment_reconciliation')):
            raise ProductionError('A separate acknowledged attachment records review is required.')
        confirmation.check()
        approved = confirmation.review.payload

        def revalidate(runner):
            current = collect(self, runner)
            if review_binding(current) != review_binding(approved):
                raise ProductionError('Attachment reconciliation evidence changed after review.')

        with self.preparation.store.exclusive():
            runner = self.deployment.runner_factory()
            try:
                revalidate(runner)
                mutation_step(COMMAND, approved)
                revalidate(runner)
                previous = self.load()['recovery']
                deployment = self.deployment.store.load()['deployment']
                source = approved['attachment_reconciliation']
                if digest(previous) != source['recovery_digest'] or digest(deployment) != source['deployment_digest']:
                    raise ProductionError('Historical attachment records changed before reconciliation.')
                require_current_receipt_revision()
                result = dict(operation_metadata(), status='RECONCILED', storage_changed=False,
                              previous_recovery=previous, deployment_snapshot=deployment)
                mutation_result(dict(storage_changed=False), result)
                log('Interrupted attachment history reconciled in the PC journal.')
                return result
            finally:
                runner.close()

    def _completion_source(self):
        from usb_array_manager.services.recovery_completion import completion_source
        reader = MutationJournal(self.preparation.store.path.parent / 'mutation_operations.json')
        journal = reader.summary()
        source = completion_source(self.load()['recovery'], reader.load()['operations'], self.deployment.store.load()['deployment'])
        permitted = set(source['pending_operation_ids']) | {operation_metadata()['operation_id']}
        if any(r['operation_id'] not in permitted for r in journal['pending']):
            raise ProductionError('An unrelated incomplete mutation blocks access restoration.')
        return source

    def _access_only_source(self, observed):
        from usb_array_manager.services.recovery_completion import access_only_source
        reader = MutationJournal(self.preparation.store.path.parent / 'mutation_operations.json')
        journal = reader.summary()
        if any(r['operation_id'] != operation_metadata()['operation_id'] for r in journal['pending']):
            raise ProductionError('An incomplete mutation blocks clean volume access restoration.')
        return access_only_source(self.load()['recovery'], reader.load()['operations'],
                                  self.deployment.store.load()['deployment'], observed)

    def _access_source(self, runner, *, access_only=False):
        observed = self._observe(runner)
        if access_only or (observed['status'] == 'ACCESS REQUIRED' and not observed['blockers']):
            return self._access_only_source(observed), observed
        source = self._completion_source()
        return source, self._observe(runner, source)

    @staticmethod
    def _check_completion(observed, source):
        if (observed['status'] not in {'RECOVERED', 'ACCESS REQUIRED'} or observed['blockers']
                or observed['source'] != source['source'] or observed['boot_time'] != source['boot_time']
                or set(observed['member_proof']) != {'1','2','3','4'}
                or any(not ArrayRecoveryService._same_attachment(p, observed['member_proof'].get(s))
                       for s, p in source['preserved'].items())):
            raise ProductionError('All four verified original attachments and healthy existing volume are required.')

    @staticmethod
    def _access_binding(access):
        return {k: v for k, v in access.items() if k != 'live'}

    @logged_operation
    def review_access(self, log=lambda _: None):
        from usb_array_manager.services.recovery_volume_access import access_snapshot
        with self.preparation.store.exclusive():
            runner = self.deployment.runner_factory()
            try:
                source, observed = self._access_source(runner)
                self._check_completion(observed, source)
                d = dict(self.deployment.store.load()['deployment'], member_proof=observed['member_proof'])
                access = access_snapshot(runner, observed['backend_plan'], d, live=observed['live'])
                if not access['available'] or runner.no_storage_jobs() is not True:
                    raise ProductionError('The original access letter is occupied or storage jobs are not quiet.')
                observed.update(completion=source, volume_access=access)
                observed['binding'] = self._binding(observed)
                return RecoveryReview(json.dumps(observed, sort_keys=True))
            finally:
                runner.close()

    @logged_operation
    @controlled_mutation
    def restore_access(self, confirmation, log=lambda _: None):
        from usb_array_manager.services.recovery_volume_access import access_snapshot, restore_letter
        if not isinstance(confirmation, RecoveryConfirmation) or not confirmation.review.payload.get('completion'):
            raise ProductionError('Separate existing-volume access confirmation is required.')
        confirmation.check()
        approved = confirmation.review.payload
        with self.preparation.store.exclusive():
            runner = self.deployment.runner_factory()
            state = self.load()
            started = False
            try:
                source, observed = self._access_source(runner, access_only=approved['completion'].get('access_only') is True)
                # JSON type changes must invalidate intent: Python considers True == 1.
                if digest(source) != digest(approved['completion']):
                    raise ProductionError('Access restoration source changed after review.')
                self._check_completion(observed, source)
                if self._binding(observed) != approved['binding'] or self._binding(approved) != approved['binding']:
                    raise ProductionError('Existing volume identity, boot, topology or state changed after access review.')
                d = dict(self.deployment.store.load()['deployment'], member_proof=observed['member_proof'])
                access = access_snapshot(runner, observed['backend_plan'], d, live=observed['live'])
                if self._access_binding(access) != self._access_binding(approved['volume_access']) or not access['available']:
                    raise ProductionError('Reviewed access letter changed or became occupied.')
                if self.preparation.elevated() is not True or runner.no_storage_jobs() is not True:
                    raise ProductionError('Administrator rights and quiet storage jobs are required to restore access.')
                r = dict(operation_metadata(), status='MUTATING', source=approved['source'], authorized=approved,
                         completed_from=source, previous_recovery=json.loads(json.dumps(state['recovery'])),
                         deployment_snapshot=self.deployment.store.load()['deployment'], actions=[], updated_at=now())
                state['recovery'] = r
                StateFile(self.path).commit(state)
                started = True
                fresh = self._observe(runner, source)
                self._check_completion(fresh, source)
                if fresh['recovery_revision'] != state._revision or fresh['backend_plan'] != approved['backend_plan']:
                    raise ProductionError('Recovery state or topology changed before access intent.')
                pending = not access['current_letter']
                if pending:
                    fresh_access = access_snapshot(runner, fresh['backend_plan'], d, live=fresh['live'])
                    if self._access_binding(fresh_access) != self._access_binding(access):
                        raise ProductionError('Access letter changed immediately before intent.')
                    mutation_step('RESTORE_EXISTING_VOLUME_LETTER_' + access['target_letter'], fresh)
                    again = self._observe(runner, source)
                    if (self._binding(again) != self._binding(fresh) or runner.no_storage_jobs() is not True
                            or again['live']['volume']['letter'] != fresh['live']['volume']['letter']):
                        raise ProductionError('Existing-volume proof changed immediately before restoring its letter.')
                    log('Restoring ' + access['target_letter'] + ': to the exact existing NTFS volume; no attachment or formatting.')
                    restored = restore_letter(runner, approved['backend_plan'], d, access['target_letter'])
                    if not isinstance(restored, dict) or restored.get('changed') is not True:
                        raise ProductionError('An intervening access change cannot be adopted as this operation.')
                final = self._observe(runner, source)
                self._check_completion(final, source)
                if (final['status'] != 'RECOVERED' or runner.no_storage_jobs() is not True
                        or final['backend_plan'] != approved['backend_plan'] or final['recovery_revision'] != state._revision):
                    raise ProductionError('The existing mounted healthy array is still unproven after restoring access.')
                verify_observation(final['backend_plan'], d, final['live'], 'FINAL_VERIFIED')
                if final['live']['volume']['letter'].upper() != access['target_letter'].upper():
                    raise ProductionError('Windows did not expose the exact reviewed volume letter.')
                final['storage_jobs_quiet'] = True
                if pending:
                    command_result = dict(letter=access['target_letter'], volume_id=approved['identities']['volume_id'])
                    r['actions'].append(dict(command_result, proof=final['live']))
                    StateFile(self.path).commit(state)
                    mutation_result(command_result, final['live'])
                r.update(status='RECOVERED', result=final, updated_at=now())
                StateFile(self.path).commit(state)
                return json.loads(json.dumps(r))
            except BaseException as error:
                if started:
                    state['recovery'].update(status='RECOVERY REQUIRED', exception=str(error), updated_at=now())
                    StateFile(self.path).commit(state)
                raise
            finally:
                runner.close()

    @logged_operation
    def prepare_disconnect(self, log=lambda _: None):
        result = self.inspect(log)
        result['disconnect'] = dict(executable=False, storage_mutations=0, reason=(
            'Preparation only. Exclusive final-volume lock/dismount and persistent native detach ownership '
            'must be proven in a later human-authorized execution path. Keep the USB members connected.'))
        return result
