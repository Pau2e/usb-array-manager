"""Explicit Windows log replay for a previously completed, detached array."""
import json
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from usb_array_manager.services.application_logging import operation_metadata, safety_event
from usb_array_manager.services.attachment_reconciliation import terminal_recovery_parent
from usb_array_manager.services.deployment_log_recovery import (
    LogRecoveryReview, LogRecoveryConfirmation, validate_copy_proof, validate_replayed,
)
from usb_array_manager.services.host_preparation import host_key, now
from usb_array_manager.services.production_vhdx import digest, ProductionError, token
from usb_array_manager.services.mutation_receipts import mutation_step, mutation_result, require_current_receipt_revision
from usb_array_manager.services.state_file import StateFile, StateError

OPERATION = 'ArrayRecoveryService.recover_logs'
KIND = 'EXISTING_ARRAY_VHDX_LOG_REPLAY'


@dataclass(frozen=True)
class ArrayLogReview(LogRecoveryReview):
    @property
    def phrase(self):
        return 'RECOVER ARRAY VHDX LOGS ' + self.payload['backend_plan']['deployment_id'][:8].upper()

    def describe(self):
        return super().describe().replace(
            'After log recovery, review reattaching the four original members separately; the 48 GiB mirror plan needs its own later confirmation.',
            'After log recovery, inspect and separately authorize reattaching the exact existing array. '
            'The original pool, mirror and NTFS volume must be rediscovered; never recreate them.')


class ArrayLogHistory:
    def __init__(self, directory):
        self.path = Path(directory) / 'array_vhdx_logs.json'

    def load(self):
        data = StateFile(self.path).read(dict(schema_version=1, operations={}))
        if type(data.get('schema_version')) is not int or data['schema_version'] != 1 or not isinstance(data.get('operations'), dict):
            raise StateError('Untrusted existing-array log recovery history.')
        for identifier, r in data['operations'].items():
            if (not isinstance(r, dict) or r.get('operation_id') != identifier or r.get('kind') != KIND
                    or r.get('status') not in {'MUTATING','RECOVERY REQUIRED','LOGS RECOVERED'}
                    or not {'source','authorized','actions','deployment_snapshot','previous_recovery'} <= r.keys()):
                raise StateError('Incomplete existing-array log recovery intent.')
        return data


def _parent_binding(previous, operations, deployment):
    if previous is None:
        return None, digest(None)
    identifier, record = terminal_recovery_parent(previous, operations, deployment, allow_logs=True)
    return identifier, digest(record)


def validate_history(directory, operations, resolved):
    """Pure receipt/marker checks; never open a production file or replay logs."""
    saved = ArrayLogHistory(directory).load()['operations']
    for identifier, r in operations.items():
        if r.get('operation_type') == OPERATION and (r['steps'] or r['status'] == 'SUCCEEDED') and identifier not in saved:
            raise StateError('Existing-array log recovery intent history is missing; preserve sources and review.')
    pending = []
    for identifier, marker in saved.items():
        record = operations.get(identifier)
        if not record or record.get('operation_type') != OPERATION:
            raise StateError('Existing-array log recovery marker has no original receipt.')
        if record['status'] != 'SUCCEEDED':
            pending.append(record)
            continue
        try:
            p = marker['authorized'];d = marker['deployment_snapshot'];source = p['source']
            root = operations[d['operation_id']]
            valid = (marker['status'] == 'LOGS RECOVERED' and digest(record['postcondition']) == digest(marker)
                     and all(marker[k] == record[k] for k in ('operation_id','session_id','app_version','git_revision'))
                     and d['status'] == 'COMPLETE' and d['stage'] == 'FINAL_VERIFIED'
                     and root['status'] == 'SUCCEEDED' and digest(root['postcondition']) == digest(d)
                     and source['deployment_digest'] == digest(d) and source['deployment_receipt_digest'] == digest(root)
                     and marker['source'] == source and marker['boot_time'] == p['boot_time']
                     and p['kind'] == KIND and p['backend_plan'] == d['authorized']
                     and digest(marker['previous_recovery']) == source['previous_recovery_digest']
                     and set(p['proofs']) == {'1','2','3','4'}
                     and json.loads(record['authorized_identity_snapshot']['review']['payload_json']) == p
                     and record['authorized_identity_snapshot']['phrase'] == ArrayLogReview(json.dumps(p)).phrase
                     and [a['slot'] for a in marker['actions']] == ['1','2','3','4']
                     and [s['command'] for s in record['steps']] == ['ARRAY_REPLAY_LOG_SLOT_'+str(i) for i in range(1,5)])
            previous = marker['previous_recovery']
            parent_id, parent_digest = _parent_binding(previous, operations, d)
            valid = valid and (parent_id, parent_digest) == (
                source['previous_operation_id'], source['previous_receipt_digest'])
            if previous is not None and parent_id != previous['operation_id']:
                valid = valid and resolved.get(previous['operation_id']) == parent_id
            prior={}
            for a, step in zip(marker['actions'], record['steps']):
                member = p['backend_plan']['members'][a['slot']]
                validate_copy_proof(member, p['proofs'][a['slot']])
                validate_replayed(member, p['proofs'][a['slot']], a['result'])
                valid = valid and (step['final_identity_proof']['authorized'] == p
                                   and step['final_identity_proof']['slot'] == a['slot']
                                   and step['final_identity_proof']['recovered'] == prior
                                   and step['result']['status'] == 'VERIFIED'
                                   and step['result']['command_result'] == dict(slot=a['slot'],action='Windows information-only open with writable backing store')
                                   and step['result']['postcondition'] == a['result'])
                prior[a['slot']]=a['result']
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
            valid = False
        if not valid:
            raise StateError('Existing-array log recovery terminal evidence is untrusted.')
    return pending


class ArrayLogRecovery:
    def __init__(self, service):
        self.service = service
        self.history = ArrayLogHistory(service.path.parent)

    def _runner(self):
        from usb_array_manager.services.vhdx_log_recovery_windows import WindowsLogRecoveryRunner
        return getattr(self.service, 'log_recovery_runner_factory', WindowsLogRecoveryRunner)()

    @staticmethod
    def _safe_environment(environment,d):
        expected={token(m['virtual_identity']['physical_unique_id']) for m in d['authorized']['members'].values()}
        if (token(environment['subsystem_id']) != token(d['authorized']['subsystem_id'])
                or any(token(p['id']) == token(d['identities']['pool_id']) or expected & set(map(token,p['member_ids']))
                       for p in environment['pools'])):
            raise ProductionError('Expected existing pool/members are already exposed; log replay is blocked.')

    def _source(self):
        from usb_array_manager.services.mutation_receipts import MutationJournal
        s = self.service
        data, d, blockers, revision = s._anchor()
        if blockers:
            raise ProductionError('Unresolved earlier mutations block VHDX log preparation: ' + '; '.join(blockers))
        operations = MutationJournal(s.path.parent/'mutation_operations.json').load()['operations']
        state = s.load()
        if state._revision != revision:
            raise ProductionError('Array recovery state changed during log preparation.')
        previous = state['recovery']
        parent_id, parent_digest = _parent_binding(previous, operations, d)
        return dict(deployment_digest=digest(d), deployment_receipt_digest=digest(operations[d['operation_id']]),
                    deployment_revision=data['_state_revision'], fingerprints=s.deployment._fingerprints(),
                    recovery_revision=revision, previous_recovery_digest=digest(previous),
                    previous_operation_id=parent_id, previous_receipt_digest=parent_digest), d, previous

    def _check(self, plan, runner, recovered, *, started=None):
        s = self.service
        if started is None:
            source, d, _ = self._source()
            if source != plan['source']:
                raise ProductionError('Array history/state changed after log preparation.')
        else:
            require_current_receipt_revision()
            data, d, blockers, revision = s._anchor()
            state,history = started
            if (blockers or revision != state._revision or self.history.load()._revision != history._revision
                    or data['_state_revision'] != plan['source']['deployment_revision']):
                raise ProductionError('Array recovery state changed during log replay.')
            if digest(d) != plan['source']['deployment_digest'] or s.deployment._fingerprints() != plan['source']['fingerprints']:
                raise ProductionError('Original array deployment context changed during log replay.')
            from usb_array_manager.services.mutation_receipts import MutationJournal
            operations = MutationJournal(s.path.parent/'mutation_operations.json').load()['operations']
            previous = state['recovery']['previous_recovery']
            parent_id, parent_digest = _parent_binding(previous, operations, d)
            if (digest(operations.get(d['operation_id'])) != plan['source']['deployment_receipt_digest']
                    or digest(previous) != plan['source']['previous_recovery_digest']
                    or parent_id != plan['source']['previous_operation_id']
                    or parent_digest != plan['source']['previous_receipt_digest']):
                raise ProductionError('Original array receipt history changed during log replay.')
        if (d['authorized'] != plan['backend_plan'] or runner.boot_time() != plan['boot_time']
                or runner.environment() != plan['environment'] or runner.no_storage_jobs() is not True):
            raise ProductionError('Boot, deployment configuration, topology or jobs block VHDX log recovery.')
        self._safe_environment(plan['environment'],d)
        devices = s.production.detector();hosts=[]
        for slot, m in sorted(plan['backend_plan']['members'].items()):
            host = s.preparation.inspect(int(slot), devices, ntfs=True)
            if not s._host_matches(host_key(host), m['host_key']) or host.host_volumes[0].identity != m['host_volume']:
                raise ProductionError('Exact original physical USB/host Volume GUID is unproven.')
            hosts.append(host)
            if runner.is_detached_recovery(m) is not True:
                raise ProductionError('All virtual disks must be detached; no automatic detach is allowed.')
            if slot in recovered:
                runner.verify_recovered(m, recovered[slot])
            elif slot in plan['proofs']:
                validate_copy_proof(m, plan['proofs'][slot]);runner.verify_recovery_source(m, plan['proofs'][slot])
            else:
                proof = runner.inspect_log_source(m)
                if proof['file_key'] != m['ownership']['file_key'] or proof['headers']['status'] != 'NONZERO_LOG_GUID':
                    raise ProductionError('Original dirty VHDX file/header identity is unproven.')
        runner.validate_hosts(hosts, s.preparation.protected)
        return d

    def candidate(self):
        # Discovery never writes state or opens an original with write access.
        source,d,_ = self._source();runner=self._runner()
        try:
            environment = runner.environment()
            self._safe_environment(environment,d)
            p = dict(kind=KIND, source=source, backend_plan=d['authorized'], boot_time=runner.boot_time(),
                     environment=environment, proofs={})
            self._check(p,runner,{})
            return p
        finally:runner.close()

    def review(self, log):
        s=self.service
        with s.preparation.store.exclusive():
            p=self.candidate();runner=self._runner()
            try:
                needed=sum(runner.inspect_log_source(m)['physical_bytes'] for m in p['backend_plan']['members'].values())*2
                if shutil.disk_usage(s.path.parent).free < needed+512*1024**2:
                    raise ProductionError('Insufficient local space for four reference backups and four disposable trials.')
                folder=s.path.parent/'backups'/('log-recovery-'+uuid.uuid4().hex)
                folder.mkdir(parents=True,exist_ok=False);p['backup_directory']=str(folder)
                for slot,m in sorted(p['backend_plan']['members'].items()):
                    self._check(p,runner,{})
                    log('Slot '+slot+'/4: copying original bytes to local reference/trial files; native replay on the disposable trial only.')
                    proof=runner.prepare_copy_proof(m,folder);validate_copy_proof(m,proof);p['proofs'][slot]=proof
                    safety_event('array_log_copy_verified',slot=int(slot),result='DISPOSABLE_COPY_ONLY',details=proof)
                self._check(p,runner,{})
                return ArrayLogReview(json.dumps(p,sort_keys=True))
            finally:runner.close()

    def execute(self, confirmation, log):
        if not isinstance(confirmation,LogRecoveryConfirmation) or not isinstance(confirmation.review,ArrayLogReview):
            raise ProductionError('Separate existing-array log recovery confirmation is required.')
        confirmation.check();p=confirmation.review.payload;s=self.service
        folder=Path(p.get('backup_directory',''))
        if (p.get('kind') != KIND or set(p.get('proofs',{})) != {'1','2','3','4'}
                or folder.parent != s.path.parent/'backups' or not re.fullmatch('log-recovery-[0-9a-f]{32}',folder.name)
                or any(v['backup_dir'] != str(folder) for v in p['proofs'].values())):
            raise ProductionError('Four exact local reference/trial proofs are required.')
        with s.preparation.store.exclusive():
            runner=self._runner();recovered={};started=False
            state=s.load();history=self.history.load()
            try:
                d=self._check(p,runner,{})
                if s.preparation.elevated() is not True:
                    raise ProductionError('Administrator authorization is required for original VHDX log replay.')
                runner.pin_recovery_set(p['backend_plan']['members'],p['proofs']);self._check(p,runner,{})
                r=dict(operation_metadata(),kind=KIND,status='MUTATING',source=p['source'],authorized=p,boot_time=p['boot_time'],
                       actions=[],deployment_snapshot=d,previous_recovery=json.loads(json.dumps(state['recovery'])),updated_at=now())
                identifier=r['operation_id']
                if identifier in history['operations']:raise ProductionError('Existing log replay intent cannot be retried.')
                history['operations'][identifier]=r;state['recovery']=r
                def save():
                    StateFile(self.history.path).commit(history);StateFile(s.path).commit(state)
                save();started=True
                for slot,m in sorted(p['backend_plan']['members'].items()):
                    log('Slot '+slot+'/4: revalidating all pinned sources, local proofs, boot and durable receipts before log replay.')
                    self._check(p,runner,recovered,started=(state,history))
                    mutation_step('ARRAY_REPLAY_LOG_SLOT_'+slot,dict(authorized=p,slot=slot,recovered=dict(recovered)))
                    self._check(p,runner,recovered,started=(state,history))
                    log('Slot '+slot+'/4: human-authorized Windows log replay on the exact existing VHDX only.')
                    result=runner.replay_log(m,p['proofs'][slot]);validate_replayed(m,p['proofs'][slot],result)
                    recovered[slot]=result;r['actions'].append(dict(slot=slot,result=result));r['updated_at']=now();save()
                    mutation_result(dict(slot=slot,action='Windows information-only open with writable backing store'),result)
                self._check(p,runner,recovered,started=(state,history))
                r.update(status='LOGS RECOVERED',updated_at=now());save()
                return json.loads(json.dumps(r))
            except BaseException as error:
                if started:
                    r.update(status='RECOVERY REQUIRED',exception=str(error),updated_at=now());save()
                raise
            finally:runner.close()
