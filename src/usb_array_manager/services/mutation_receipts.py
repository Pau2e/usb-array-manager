"""Durable intent and outcomes for the existing human-confirmed service paths."""

import contextvars
import functools
import json
import traceback
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from pathlib import Path

from usb_array_manager.services.application_logging import (
    log_event,
    operation_context,
    operation_metadata,
    safety_event,
)
from usb_array_manager.services.state_file import ProcessFileLock, StateError, StateFile

_active = contextvars.ContextVar("mutation_receipt", default=None)
TERMINAL = {"SUCCEEDED", "ABORTED"}


def now():
    return datetime.now(UTC).isoformat()


def _pending_recovery(command):
    return (
        f"Intent recorded for {command}. Outcome unverified. "
        "Inspect the target before resuming an interrupted operation."
    )


class MutationJournal:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        data = StateFile(self.path).read({"schema_version": 1, "operations": {}})
        if (
            type(data.get("schema_version")) is not int
            or data.get("schema_version") != 1
            or not isinstance(data.get("operations"), dict)
        ):
            raise StateError("Mutation journal cannot be trusted")
        for identifier, record in data["operations"].items():
            if (
                not isinstance(record, dict)
                or record.get("operation_id") != identifier
                or record.get("status")
                not in TERMINAL | {"PRECHECK", "MUTATING", "NEEDS_REVIEW"}
                or not isinstance(record.get("steps"), list)
                or not {
                    "session_id",
                    "app_version",
                    "git_revision",
                    "operation_type",
                    "target_slot",
                    "authorized_identity_snapshot",
                    "started_at",
                    "updated_at",
                    "recovery",
                    "postcondition",
                    "traceback",
                    "exception",
                }
                <= record.keys()
                or (
                    record.get("status") == "SUCCEEDED"
                    and record.get("postcondition") is None
                )
            ):
                raise StateError("Invalid mutation receipt")
            for step in record["steps"]:
                if (
                    not isinstance(step, dict)
                    or not {
                        "timestamp",
                        "command",
                        "final_identity_proof",
                        "preconditions",
                        "result",
                    }
                    <= step.keys()
                ):
                    raise StateError("Incomplete pre-mutation proof")
        return data

    def summary(self):
        operations = self.load()["operations"]
        from usb_array_manager.services.deployment_log_recovery import (
            LogRecoveryStore, OPERATION, validate_log_recovery_receipt,
        )
        from usb_array_manager.services.storage_deployment import StorageDeploymentService
        marker = LogRecoveryStore(self.path.parent).load()["marker"]
        if marker is not None and marker["operation_id"] not in operations:
            raise StateError("Source log recovery marker has no original operation receipt.")
        for record in operations.values():
            if record["operation_type"] == OPERATION and record["status"] == "SUCCEEDED":
                try:
                    d = record["postcondition"]["previous_deployment"]
                    source = StorageDeploymentService.revision_source(d, operations)
                    if validate_log_recovery_receipt(d, operations, source, marker) is None:
                        raise StateError("A completed source recovery requires its original intent marker.")
                except (KeyError, TypeError, ValueError, RuntimeError) as error:
                    raise StateError("Source log recovery receipt/marker is untrusted.") from error
        resolved = resolved_continuations(operations)
        from usb_array_manager.services.mode_change_reconciliation import resolved_reconciliations
        resolved.update(resolved_reconciliations(operations))
        resolved.update(resolved_revisions(operations, log_marker=marker))
        from usb_array_manager.services.deployment_finalization import resolved_finalizations
        resolved.update(resolved_finalizations(operations, log_marker=marker))
        from usb_array_manager.services.recovery_continuation import resolved_recovery_continuations
        resolved.update(resolved_recovery_continuations(operations))
        from usb_array_manager.services.recovery_completion import validated_recovery_completions
        access_completions = validated_recovery_completions(operations)
        resolved.update({pending: identifier for identifier, source in access_completions.items()
                         for pending in source['pending_operation_ids']})
        from usb_array_manager.services.attachment_reconciliation import (
            OPERATION as attachment_reconciliation, resolved_attachment_reconciliations,
        )
        reconciled_attachments = resolved_attachment_reconciliations(operations)
        resolved.update({source: record for source, record in reconciled_attachments.items() if source not in resolved})
        # A reconciliation is trusted only if it resolves every stopped receipt it names.
        claimed = {}
        for source, record in reconciled_attachments.items():
            claimed.setdefault(record, []).append(source)
        verified_attachment_records = {record for record, sources in claimed.items()
                                       if all(resolved[source] == record for source in sources)}
        # Earlier MUTATING records retained their PRECHECK text. Present the
        # durable intent to diagnostics without rewriting historical evidence.
        raw_operations = dict(operations)
        for identifier, record in operations.items():
            if (
                record["status"] == "MUTATING"
                and record["recovery"] == "No storage command dispatched"
                and record["steps"]
            ):
                operations[identifier] = {
                    **record,
                    "recovery": _pending_recovery(record["steps"][-1]["command"]),
                }
        pending = [
            r for identifier, r in operations.items()
            if r["status"] not in TERMINAL and identifier not in resolved
        ]
        from usb_array_manager.services.array_log_recovery import validate_history
        for record in validate_history(self.path.parent, raw_operations, resolved):
            if not any(r['operation_id'] == record['operation_id'] for r in pending):
                pending.append(dict(record,evidence_error='Existing-array VHDX log recovery is incomplete.'))
        if marker is not None and operations[marker["operation_id"]]["status"] != "SUCCEEDED":
            record = operations[marker["operation_id"]]
            if not any(r["operation_id"] == record["operation_id"] for r in pending):
                pending.append(dict(record, evidence_error="Source recovery intent requires review of its original outcome."))
        for identifier, record in operations.items():
            if (record['operation_type'] == attachment_reconciliation and record['status'] == 'SUCCEEDED'
                    and identifier not in verified_attachment_records):
                pending.append(dict(record, evidence_error='Attachment PC reconciliation evidence is untrusted.'))
            if record['operation_type'] == 'StorageModeChangeService.reconcile' and record['status'] == 'SUCCEEDED':
                from usb_array_manager.services.mode_change_reconciliation import validate_reconciliation
                try:
                    source_id = validate_reconciliation(record, raw_operations)
                    if resolved.get(source_id) != identifier:
                        raise StateError('Conflicting PC reconciliation receipts.')
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    pending.append(dict(record, evidence_error='Old-array PC reconciliation evidence is untrusted.'))
            if record['operation_type'] == 'StorageModeChangeService.change' and record['status'] == 'SUCCEEDED':
                from usb_array_manager.services.mode_change_receipts import validate_mode_change_receipt
                try:
                    validate_mode_change_receipt(record['postcondition'], raw_operations)
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    pending.append(dict(record, evidence_error='Array layout-change receipt or archived generation is untrusted.'))
            if record['operation_type'] == 'ArrayRecoveryService.restore_access' and record['status'] == 'SUCCEEDED':
                source = access_completions.get(identifier)
                if source is None or any(resolved.get(i) != identifier for i in source['pending_operation_ids']):
                    pending.append(dict(record, evidence_error='Access completion history is missing or untrusted.'))
            if record['operation_type'] == 'ArrayRecoveryService.continue_recovery' and record['status'] == 'SUCCEEDED':
                outcome = record['postcondition']
                source = outcome.get('continued_from') if isinstance(outcome, dict) else None
                source_id = source.get('operation_id') if isinstance(source, dict) else None
                if resolved.get(source_id) != identifier:
                    pending.append(dict(record, evidence_error='Recovery continuation history is missing or untrusted.'))
            if record.get("operation_type") not in {"StorageDeploymentService.continue_deployment", "StorageDeploymentService.revise_deployment", "StorageDeploymentService.finalize_deployment"} or record["status"] != "SUCCEEDED":
                continue
            result = record.get("postcondition")
            source = (result.get("finalized_from") or result.get("revised_from") or result.get("continued_from")) if isinstance(result, dict) else None
            source_id = source.get("operation_id") if isinstance(source, dict) else None
            if resolved.get(source_id) != identifier:
                pending.append(dict(record, evidence_error="Continuation source receipt is missing or untrusted."))
        return {
            "status": "NEEDS_REVIEW" if pending else "CLEAR",
            "pending": pending,
            "operations": operations,
            "resolved_operations": resolved,
            "log_recovery_marker": marker,
        }


def resolved_continuations(operations):
    """A verified continuation can resolve an exact unchanged historical receipt."""
    from usb_array_manager.services.production_vhdx import digest
    from usb_array_manager.services.storage_deployment import DeploymentReview, StorageDeploymentService, verify_observation

    resolved = {}
    for identifier, record in operations.items():
        if record.get("operation_type") != "StorageDeploymentService.continue_deployment" or record["status"] != "SUCCEEDED":
            continue
        result = record.get("postcondition")
        if not isinstance(result, dict):
            continue
        source = result.get("continued_from") or {}
        original = operations.get(source.get("operation_id"))
        previous = result.get("previous_deployment")
        try:
            authorized = json.loads(record["authorized_identity_snapshot"]["review"]["payload_json"])
            StorageDeploymentService._validate_plan(authorized, allow_legacy_size=True)
            verify_observation(authorized, result, result['observed'], 'FINAL_VERIFIED')
            binding = authorized["continuation"]
            valid = (
                result["status"] == "COMPLETE" and result["stage"] == "FINAL_VERIFIED"
                and result["io_verified"] is True and result["operation_id"] == identifier
                and original["status"] == "NEEDS_REVIEW"
                and original["operation_type"] == "StorageDeploymentService.deploy"
                and digest(original) == source["receipt_digest"] == binding["receipt_digest"]
                and digest(previous) == source["deployment_digest"] == binding["deployment_digest"]
                and previous["operation_id"] == source["operation_id"] == binding["operation_id"]
                and previous["stage"] == "POOL_CREATED" and previous["pending_stage"] is None
                and set(binding) == {"operation_id", "receipt_digest", "deployment_digest", "pool_id", "boot_time", "state_revision", "observed_digest"}
                and authorized == result["authorized"]
                and authorized['geometry'] == previous['authorized']['geometry']
                and record["authorized_identity_snapshot"]["phrase"] ==
                DeploymentReview(json.dumps(authorized)).phrase
                and [s["command"] for s in record["steps"]] == [
                    "MIRROR_CREATED", "DISK_INITIALIZED", "PARTITION_CREATED",
                    "FORMAT_COMPLETED", "IO_VERIFIED",
                ]
                and all(s["result"]["status"] == "VERIFIED" for s in record["steps"])
            )
        except (KeyError, TypeError, ValueError, RuntimeError):
            valid = False
        if valid:
            resolved[source["operation_id"]] = identifier
    return resolved


def resolved_revisions(operations, *, log_marker=None):
    from usb_array_manager.services.storage_deployment import StorageDeploymentService, DeploymentReview, verify_observation

    resolved = {}
    for identifier, record in operations.items():
        if record["operation_type"] != "StorageDeploymentService.revise_deployment" or record["status"] != "SUCCEEDED":
            continue
        try:
            result = record["postcondition"]
            source = StorageDeploymentService.revision_with_attachments(result["previous_deployment"], operations, log_marker=log_marker)
            binding = result["authorized"]["revision"]
            auth = json.loads(record["authorized_identity_snapshot"]["review"]["payload_json"])
            verify_observation(auth, result, result["observed"], "FINAL_VERIFIED")
            verify_observation(auth, result, record["steps"][-1]["result"]["postcondition"], "IO_VERIFIED")
            valid = (
                result["status"] == "COMPLETE" and result["stage"] == "FINAL_VERIFIED"
                and result["io_verified"] is True and result["operation_id"] == identifier
                and auth == result["authorized"] and auth["size"] == 48 * 1024**3
                and record["authorized_identity_snapshot"]["phrase"] == DeploymentReview(json.dumps(auth)).phrase
                and set(binding) == set(source) | {"boot_time", "state_revision", "observed_digest"}
                and all(binding.get(k) == v for k, v in source.items())
                and result["revised_from"] == {k: source[k] for k in ("operation_id", "receipt_digest", "deployment_digest", "ancestors")}
                and [s["command"] for s in record["steps"]] == [
                    "MIRROR_CREATED", "DISK_INITIALIZED", "PARTITION_CREATED", "FORMAT_COMPLETED", "IO_VERIFIED"]
                and all(s["result"]["status"] == "VERIFIED" and s["final_identity_proof"]["authorized"] == auth for s in record["steps"])
            )
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
            valid = False
        if valid:
            for entry in [source] + source["ancestors"]:
                resolved[entry["operation_id"]] = identifier
            prefix = (source.get("attachment") or {}).get("prefix")
            if prefix:
                resolved[prefix["operation_id"]] = identifier
    return resolved


class Receipt:
    def __init__(self, journal, data, record):
        self.journal, self.data, self.record = journal, data, record

    def save(self):
        self.record["updated_at"] = now()
        StateFile(self.journal.path).commit(self.data)
        log_event(
            "Controlled write",
            f"Receipt {self.record['operation_id']}: {self.record['status']}",
        )
        safety_event(
            "mutation_receipt",
            slot=self.record["target_slot"],
            result=self.record["status"],
            details=self.record,
        )

    def step(self, command, proof, *, result=None):
        # Save intent BEFORE native dispatch. A crash leaves MUTATING evidence.
        self.record["status"] = "MUTATING"
        self.record["recovery"] = _pending_recovery(command)
        self.record["authorization_result"] = "VALIDATED_BY_PRODUCTION_SERVICE"
        self.record["steps"].append(
            {
                "timestamp": now(),
                "command": command,
                "preconditions": "Existing service identity, authorization, cleanup and state guards passed",
                "final_identity_proof": json.loads(json.dumps(proof)),
                "result": result,
            }
        )
        self.save()


def mutation_step(command, proof, *, result=None):
    receipt = _active.get()
    if receipt is None:
        raise StateError("A durable authorized operation is required before mutation")
    receipt.step(command, proof, result=result)


def mutation_result(command_result, postcondition):
    """Correlate a verified stage with its already-durable pre-dispatch intent."""
    receipt = _active.get()
    if receipt is None or not receipt.record["steps"]:
        raise StateError("A durable mutation intent is required before recording its result.")
    receipt.record["steps"][-1]["result"] = json.loads(json.dumps(
        dict(command_result=command_result, postcondition=postcondition, status="VERIFIED")
    ))
    receipt.record["recovery"] = (
        "Last stage verified; the operation still requires a successful terminal receipt."
    )
    receipt.save()


def require_current_receipt_revision():
    """Reject a foreign journal write before dispatching a recorded mutation."""
    receipt = _active.get()
    if receipt is None or receipt.journal.load()._revision != receipt.data._revision:
        raise StateError('Mutation receipt revision changed before dispatch; preserve the recorded intent.')


def controlled_mutation(function):
    """Observe existing confirmations and checks without synthesizing authorization."""

    @functools.wraps(function)
    def run(service, *args, **kwargs):
        preparation = getattr(service, "preparation", service)
        journal = MutationJournal(
            preparation.store.path.parent / "mutation_operations.json"
        )
        authorization = (
            args[0] if args else kwargs.get("confirmation", kwargs.get("phrase"))
        )
        snapshot = (
            asdict(authorization)
            if is_dataclass(authorization)
            else {
                "phrase": authorization,
                "expected_manifest_digest": kwargs.get("expected_manifest_digest"),
                "expected_generation": args[1]
                if len(args) > 1
                else kwargs.get("expected_generation"),
            }
        )
        slot = getattr(getattr(authorization, "target", None), "slot", None)
        deployment_path = preparation.store.path.parent / "storage_deployment.json"
        if deployment_path.exists() and function.__qualname__ not in {
            "StorageDeploymentService.deploy", "StorageDeploymentService.continue_deployment", "StorageDeploymentService.revise_deployment", "StorageDeploymentService.reattach_members", "StorageDeploymentService.resume_attachments", "StorageDeploymentService.recover_logs", "StorageDeploymentService.finalize_deployment",
            "ArrayRecoveryService.recover",
            "ArrayRecoveryService.continue_recovery",
            "ArrayRecoveryService.restore_access",
            "ArrayRecoveryService.reconcile_attachments",
            "ArrayRecoveryService.recover_logs",
            "StorageModeChangeService.change",
            "StorageModeChangeService.reconcile",
        }:
            raise StateError(
                "Storage deployment evidence exists. Review deployment before changing host or production members."
            )
        with (
            operation_context(function.__qualname__, slot=slot) as identifier,
            ProcessFileLock(journal.path.with_suffix(".operation.lock")),
        ):
            data = journal.load()
            if identifier in data["operations"]:
                raise StateError("Operation ID already has a receipt; review before starting another operation.")
            # Host formatting cannot proceed after any unproven earlier write.
            # Production resume/verification retains its exact owned-manifest gates.
            if any(
                r["status"] not in TERMINAL
                and (
                    function.__name__ == "prepare"
                    or r["operation_type"] == "HostPreparationService.prepare"
                )
                for r in data["operations"].values()
            ):
                from usb_array_manager.services.host_preparation import (
                    PreparationError,
                )

                raise PreparationError(
                    "An interrupted mutation requires manual review before formatting"
                )
            record = dict(
                operation_metadata(),
                operation_id=identifier,
                operation_type=function.__qualname__,
                target_slot=slot,
                authorized_identity_snapshot=snapshot,
                started_at=now(),
                status="PRECHECK",
                steps=[],
                postcondition=None,
                recovery="No storage command dispatched",
                exception=None,
                traceback=None,
            )
            data["operations"][identifier] = record
            receipt = Receipt(journal, data, record)
            receipt.save()
            context = _active.set(receipt)
            try:
                result = function(service, *args, **kwargs)
                record.update(
                    status="SUCCEEDED",
                    postcondition=asdict(result) if is_dataclass(result) else result,
                    recovery="Postconditions verified by production service",
                    ended_at=now(),
                )
                receipt.save()
                return result
            except BaseException as error:
                record.update(
                    status="NEEDS_REVIEW" if record["steps"] else "ABORTED",
                    recovery="Manual review required; retain all artifacts"
                    if record["steps"]
                    else "No storage command dispatched",
                    ended_at=now(),
                    exception=str(error),
                    traceback="".join(traceback.format_exception(error)),
                )
                try:
                    record["recovery_evidence"] = (
                        service.manifest.load()
                        if hasattr(service, "manifest")
                        else preparation.store.load()
                    )
                except (OSError, ValueError, RuntimeError) as observation_error:
                    record["recovery_evidence"] = {
                        "unavailable": str(observation_error)
                    }
                try:
                    receipt.save()
                except OSError:
                    # Preserve the original error. The last durable intent remains pending.
                    pass
                raise
            finally:
                _active.reset(context)

    return run
