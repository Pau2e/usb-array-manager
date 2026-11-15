"""Human-confirmed attachment of an immutable, successfully deployed array."""
import json
from dataclasses import dataclass

from usb_array_manager.services.application_logging import logged_operation, operation_metadata, safety_event, log_exception
from usb_array_manager.services.host_preparation import host_key, now
from usb_array_manager.services.mutation_receipts import MutationJournal, controlled_mutation, mutation_step, mutation_result
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
from usb_array_manager.services.production_vhdx import digest, ProductionError, token
from usb_array_manager.services.state_file import StateFile, observe_state_files
from usb_array_manager.services.storage_deployment import verify_observation


@dataclass(frozen=True)
class RecoveryReview:
    payload_json: str

    @property
    def payload(self):
        return json.loads(self.payload_json)

    @property
    def phrase(self):
        return "RECOVER EXISTING ARRAY " + self.payload['deployment_id'][:8].upper()

    def describe(self):
        p = self.payload
        return '\n'.join([
            'Reattach ONLY the exact existing detached production VHDXs.',
            'Preserve already proven attachments, the existing pool, mirror, partition and NTFS volume.',
            'No creation, replacement, formatting, repair, detach or drive-letter reassignment.',
            'Pool: ' + p['identities']['pool_id'], 'Mirror: ' + p['identities']['mirror_id'],
            'Volume: ' + p['identities']['volume_id'],
            *[f"Slot {s}: {r['attachment']} — {r['path']}" for s, r in p['slots'].items()],
            'Any uncertain attachment intent requires human reconciliation; no automatic replay.',
        ])


@dataclass(frozen=True)
class RecoveryConfirmation:
    review: RecoveryReview
    phrase: str

    def check(self):
        if self.phrase != self.review.phrase:
            raise ProductionError('Exact existing-array recovery confirmation is required.')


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

    def load(self):
        data = StateFile(self.path).read({'schema_version': 1, 'recovery': None})
        if type(data.get('schema_version')) is not int or data['schema_version'] != 1 or 'recovery' not in data:
            raise ProductionError('Untrusted array recovery state.')
        r = data['recovery']
        if r is not None and (not isinstance(r, dict) or not {'operation_id', 'status', 'source', 'actions'} <= r.keys()
                              or r['status'] not in {'MUTATING', 'RECOVERED', 'RECOVERY REQUIRED'}
                              or not isinstance(r['source'], dict) or not isinstance(r['actions'], list)):
            raise ProductionError('Incomplete array recovery evidence.')
        return data

    def _anchor(self):
        data = self.deployment.store.load()
        d = data['deployment']
        journal = MutationJournal(self.preparation.store.path.parent / 'mutation_operations.json').summary()
        receipt = journal['operations'].get(d['operation_id']) if d else None
        if (not d or d['status'] != 'COMPLETE' or d['stage'] != 'FINAL_VERIFIED'
                or not receipt or receipt['status'] != 'SUCCEEDED' or digest(receipt['postcondition']) != digest(d)):
            raise ProductionError('Recovery requires the original proven successful deployment receipt.')
        current = operation_metadata()['operation_id']
        blockers = ['An interrupted or untrusted mutation requires human review before recovery.'] if any(
            r['operation_id'] != current for r in journal['pending']) else []
        if digest(self.production.manifest.load()) != d['authorized']['manifest_digest']:
            raise ProductionError('Production manifest changed since deployment.')
        state = self.load()
        old = state['recovery']
        if old and old['operation_id'] != current:
            record = journal['operations'].get(old['operation_id'])
            if (old['status'] != 'RECOVERED' or not record or record['status'] != 'SUCCEEDED'
                    or digest(record['postcondition']) != digest(old)):
                blockers.append('Previous recovery has no proven successful terminal receipt; human review required.')
        ProbeCleanupGate(self.preparation.store).require_clear()
        return data, d, blockers, state._revision

    def _observe(self, runner):
        data, d, history_blockers, recovery_revision = self._anchor()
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
                verify_observation(plan, current, live, 'FINAL_VERIFIED')
                status = 'RECOVERED'
            except ProductionError as error:
                status = 'DEGRADED'
                blockers.append(str(error))
        else:
            status = 'READY TO REATTACH'
        if history_blockers:
            blockers.extend(history_blockers)
            status = 'RECOVERY REQUIRED'
        result = dict(status=status, slots=rows, member_proof=proof, live=live, blockers=blockers,
                      deployment_id=plan['deployment_id'], identities=d['identities'], backend_plan=plan,
                      source=dict(deployment_digest=digest(d), state_revision=data['_state_revision'],
                                  fingerprints=self.deployment._fingerprints()),
                      boot_time=runner.boot_time(), pool_present=bool(target), recovery_revision=recovery_revision)
        return result

    @logged_operation
    def inspect(self, log=lambda _: None):
        with observe_state_files():
            runner = self.deployment.runner_factory()
            try:
                result = self._observe(runner)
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
    @controlled_mutation
    def recover(self, confirmation, log=lambda _: None):
        if not isinstance(confirmation, RecoveryConfirmation):
            raise ProductionError('Separate human recovery confirmation is required.')
        confirmation.check()
        approved = confirmation.review.payload
        with self.preparation.store.exclusive():
            runner = self.deployment.runner_factory()
            state = self.load()
            started = False
            try:
                current = self._observe(runner)
                if (current['status'] != 'READY TO REATTACH' or self._binding(current) != approved['binding']
                        or self._binding(approved) != approved['binding']):
                    raise ProductionError('Recovery identity, state, boot or topology changed after confirmation.')
                if self.preparation.elevated() is not True:
                    raise ProductionError('Administrator rights are required for recovery attachment.')
                if runner.no_storage_jobs() is not True:
                    raise ProductionError('Active or unknown storage jobs block recovery attachment.')
                r = dict(operation_metadata(), status='MUTATING', source=approved['source'], authorized=approved,
                         actions=[], updated_at=now())
                state['recovery'] = r
                StateFile(self.path).commit(state)
                started = True
                seen_pool = approved['pool_present']
                for slot in sorted(approved['slots']):
                    if approved['slots'][slot]['attachment'] == 'ATTACHED':
                        continue
                    fresh = self._observe(runner)
                    if seen_pool and not fresh['pool_present']:
                        raise ProductionError('The proven existing pool disappeared during recovery; preserve partial results.')
                    seen_pool = seen_pool or fresh['pool_present']
                    if fresh['source'] != approved['source'] or fresh['boot_time'] != approved['boot_time'] or fresh['blockers']:
                        raise ProductionError('Recovery source or member proof changed before attachment.')
                    if fresh['backend_plan'] != approved['backend_plan'] or runner.no_storage_jobs() is not True:
                        raise ProductionError('Topology or storage jobs block recovery attachment.')
                    for previous in r['actions']:
                        if not self._same_attachment(fresh['member_proof'].get(previous['slot']), previous['proof']):
                            raise ProductionError('An already recovered attachment changed or disappeared.')
                    for existing in approved['member_proof']:
                        if not self._same_attachment(fresh['member_proof'].get(existing), approved['member_proof'][existing]):
                            raise ProductionError('A previously attached member changed after confirmation.')
                    if fresh['slots'][slot]['attachment'] != 'DETACHED':
                        raise ProductionError('Unowned intervening attachment; no adoption.')
                    mutation_step('RECOVER_ATTACH_SLOT_' + slot, fresh)
                    # Re-observe immediately after durable intent, before native dispatch.
                    again = self._observe(runner)
                    if self._binding(again) != self._binding(fresh) or runner.no_storage_jobs() is not True:
                        raise ProductionError('Recovery target changed immediately before native attachment.')
                    member = approved['backend_plan']['members'][slot]
                    runner.attach(member, permanent=True)
                    proof = runner.capture_attachment(member, self.deployment.store.load()['deployment']['member_proof'][slot])
                    r['actions'].append(dict(slot=slot, proof=proof))
                    StateFile(self.path).commit(state)
                    mutation_result(dict(slot=slot, attached=True), proof)
                    log('Slot ' + slot + ': existing production attachment verified.')
                final = self._observe(runner)
                if final['status'] != 'RECOVERED' or final['source'] != approved['source']:
                    raise ProductionError('Existing pool/mirror/NTFS could not be proven after attachment.')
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
