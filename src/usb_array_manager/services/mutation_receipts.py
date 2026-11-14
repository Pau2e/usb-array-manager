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
        # Earlier MUTATING records retained their PRECHECK text. Present the
        # durable intent to diagnostics without rewriting historical evidence.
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
        pending = [r for r in operations.values() if r["status"] not in TERMINAL]
        return {
            "status": "NEEDS_REVIEW" if pending else "CLEAR",
            "pending": pending,
            "operations": operations,
        }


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
        if deployment_path.exists() and function.__qualname__ != "StorageDeploymentService.deploy":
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
