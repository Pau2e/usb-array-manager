"""Structured observations from the same read-only services used by the desktop UI."""

from collections import Counter
from dataclasses import asdict
from pathlib import Path

from usb_array_manager.services.mutation_receipts import MutationJournal
from usb_array_manager.services.benchmark_store import BenchmarkStore
from usb_array_manager.services.host_health import (
    _evidence,
    dirty_format_exception,
    healthy_volume,
    physical_health_allows,
)
from usb_array_manager.services.host_preparation import (
    HostPreparationService,
    PreparationStore,
)
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
from usb_array_manager.services.production_planning import with_preparation_readiness
from usb_array_manager.services.production_vhdx import (
    ProductionManifest,
    ProductionVhdxService,
)
from usb_array_manager.services.raid10_plan_store import Raid10PlanStore
from usb_array_manager.services.raid_backend import (
    VhdxStorageSpacesBackend,
    WindowsStorageSpacesBackend,
)
from usb_array_manager.services.slot_store import (
    SlotStore,
    default_slot_config_path,
    legacy_slot_config_path,
)
from usb_array_manager.services.state_file import observe_state_files
from usb_array_manager.services.windows_cim import detect_usb_storage_devices
from usb_array_manager.ui.inventory_refresh import observe_production_files
from usb_array_manager.services.storage_deployment import StorageDeploymentService

DIAGNOSTIC_COMMANDS = ("inventory", "identity", "health", "cleanup", "backend", "state", "summary", "operations", "deployment", "vhdx-headers", "recovery", "disconnect-plan")


def _error(error):
    return {"type": type(error).__name__, "message": str(error)}


def _cleanup_record(record):
    result = record.get("result") or {}
    return {
        "record_id": record["id"], "slot": record["source"].get("slot"), "state": record["state"],
        "started": record.get("started"), "operation": record.get("kind") or
        ("performance" if record.get("performance") else "probe"),
        "result": result.get("status"), "cleanup": result.get("cleanup_status"),
        "resolution": record.get("resolution"), "leftover_path": result.get("leftover_path"),
    }


class RuntimeDiagnostics:
    """Each command has one Windows inventory and a per-file snapshot of PC state."""

    def __init__(self, state_dir: Path | None = None):
        self.state_dir = Path(state_dir) if state_dir is not None else default_slot_config_path().parent
        slot_file = self.state_dir / "slots.json"
        # Before the GUI's first migration, inspect the existing legacy document in place.
        if state_dir is None and not slot_file.exists() and legacy_slot_config_path().is_file():
            slot_file = legacy_slot_config_path()
        self.slots = SlotStore(slot_file)
        self.preparation = HostPreparationService(
            self.slots, PreparationStore(self.state_dir / "host_preparation.json"),
        )
        self.cleanup_gate = ProbeCleanupGate(self.preparation.store)
        self.plan_store = Raid10PlanStore(self.state_dir / "raid10_plan.json")
        self.benchmarks = BenchmarkStore(self.state_dir / "benchmark_results.json")
        self.manifest = ProductionManifest(self.state_dir / "production_vhdx.json")
        self.backend = VhdxStorageSpacesBackend()
        self.production = ProductionVhdxService(self.preparation, self.backend, self.plan_store.load, self.manifest)
        self.deployment = StorageDeploymentService(self.production, plan_store=self.plan_store)

    def run(self, command: str) -> dict:
        if command not in DIAGNOSTIC_COMMANDS:
            raise ValueError(f"Unknown read-only diagnostic: {command}")
        with observe_state_files():
            if command == "operations":
                return MutationJournal(self.state_dir / "mutation_operations.json").summary()
            if command == "state":
                return self._state()
            if command == "cleanup":
                return self._cleanup()
            if command == "deployment":
                return self.deployment.inspect()
            if command == "vhdx-headers":
                return self.deployment.inspect_headers()
            if command in {"recovery", "disconnect-plan"}:
                from usb_array_manager.services.array_recovery import ArrayRecoveryService
                recovery = ArrayRecoveryService(self.deployment)
                return recovery.inspect() if command == "recovery" else recovery.prepare_disconnect()
            devices = detect_usb_storage_devices()
            if command == "inventory":
                return {"devices": [asdict(d) for d in devices], "count": len(devices), "source": "live_windows"}
            if command == "identity":
                return self._identity(devices)
            if command == "health":
                return self._health(devices)
            if command == "backend":
                return self._backend(devices)
            return self._summary(devices)

    def _identity(self, devices):
        reserved = self.slots.reserved_slots()
        result = []
        for slot in range(1, 5):
            if slot not in reserved:
                result.append({"slot": slot, "result": "UNASSIGNED"})
                continue
            try:
                proof = self.preparation.identity_reconciliation(slot, devices)
                result.append({
                    "slot": slot, "result": proof.result, "reason": proof.reason,
                    "reference_source": proof.saved_record.get("reference_source"),
                    "candidates": [
                        {"device_path": candidate.device.device_path, "proven": candidate.proven,
                         "policy": candidate.policy, "matched": candidate.matched, "conflicts": candidate.conflicts,
                         "missing": candidate.missing, "reasons": candidate.reasons,
                         "saved": candidate.saved, "current": candidate.current}
                        for candidate in proof.comparisons
                    ],
                })
            except (OSError, ValueError, RuntimeError) as error:
                result.append({"slot": slot, "result": "UNAVAILABLE", "error": _error(error)})
        return {"slots": result, "ambiguous_slots": sorted(self.slots.ambiguous_slots(devices))}

    def _health(self, devices):
        mapped = self.slots.reconcile(devices, persist=False)
        members = []
        for device in mapped:
            if not device.is_connected:
                continue
            status, reason = self.preparation.status(device.slot, devices) if device.slot else ("UNASSIGNED", "")
            members.append({
                "slot": device.slot, "device_path": device.device_path, "health": device.health_status,
                "physical_health_evidence": _evidence(device.health_details_json),
                "operational_status": device.operational_status,
                "volumes": [{key: value for key, value in asdict(v).items() if key != "health_details_json"}
                            | {"health_evidence": _evidence(v.health_details_json)} for v in device.host_volumes],
                "physical_health_allows": physical_health_allows(device), "healthy_volume": healthy_volume(device),
                "dirty_format_exception": dirty_format_exception(device), "host_status": status, "host_reason": reason,
            })
        return {"devices": members}

    def _cleanup(self):
        reason = self.cleanup_gate.block_reason()
        try:
            journal = self.cleanup_gate._journal(self.preparation.store.load())
            records = [_cleanup_record(r) for r in journal["records"]]
            measured = {}
            for r in journal["records"]:
                result = r.get("result") or {}
                if result.get("benchmark") is not None:
                    measured[str(r["source"].get("slot"))] = {
                        "record_id": r["id"], "started": r.get("started"), "state": r["state"],
                        "benchmark": result["benchmark"], "cleanup": result.get("cleanup_status"),
                    }
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as error:
            return {"status": "UNAVAILABLE", "blocked": True, "reason": reason, "error": _error(error)}
        return {"source": "persisted_cleanup_journal", "gui_process_state_available": False,
                "status": "BLOCKED" if reason else "CLEAR", "blocked": bool(reason), "reason": reason,
                "counts": dict(Counter(r["state"] for r in records)), "records": records,
                "last_recorded_measurements_by_slot": measured}

    def _backend(self, devices):
        if self.deployment.store.path.exists():
            recorded = self.deployment.store.load()["deployment"]
            recovery = None
            if recorded and recorded["status"] == "COMPLETE":
                from usb_array_manager.services.array_recovery import ArrayRecoveryService

                # Keep immutable deployment evidence, but rediscover transient
                # attachment addresses through the established recovery proof.
                recovery = ArrayRecoveryService(self.deployment).inspect()
                recovered = recovery["status"] == "RECOVERED" and not recovery.get("blockers")
                deployed = {
                    "status": "COMPLETE" if recovered else "RECOVERY REQUIRED",
                    "recorded": recorded, "live": recovery.get("live"),
                    "blockers": recovery.get("blockers", []),
                }
            else:
                deployed = self.deployment.inspect()
            result = {
                "source": "array_recovery_readonly" if recovery is not None else "storage_deployment_readonly",
                "current_session_four_member_proof": False,
                "assessments": [], "checks": [],
                "host_preparation": {str(s): dict(zip(("status", "reason"), self.preparation.status(s, devices))) for s in range(1, 5)},
                "production_gate": {"eligible": False, "reason": (
                    "Deployment evidence exists; use recovery diagnostics for current existing-array proof."
                    if recovery is not None else "Deployment evidence exists; use deployment diagnostics."
                )},
                "deployment": deployed,
            }
            if recovery is not None:
                result["recovery"] = recovery
                result["current_array_proven"] = recovered
            return result
        displayed = self.slots.reconcile(devices, persist=False)
        ambiguous = self.slots.ambiguous_slots(devices)
        plan = self.plan_store.load()
        assessments = []
        for backend in (WindowsStorageSpacesBackend(), self.backend):
            assessment = backend.assess(plan, displayed, ambiguous_slots=ambiguous)
            assessments.append({"backend": assessment.backend_name, "status": assessment.status,
                                "reason": assessment.explanation, "requirements": assessment.requirements,
                                "blockers": assessment.blockers})
        hosts = {slot: self.preparation.status(slot, devices) for slot in range(1, 5)}
        readiness = with_preparation_readiness(self.backend.production_plan(plan, displayed, ambiguous_slots=ambiguous), hosts)
        eligible, reason = self.production.gate(devices)
        try:
            files = observe_production_files(self.manifest, self.production.runner_factory)["observations"]
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            files = {"error": _error(error)}
        return {
            "source": "standalone_diagnostic_session", "current_session_four_member_proof": False,
            "assessments": assessments, "planning_status": readiness.status,
            "checks": [asdict(check) for check in readiness.checks], "logical_bytes_per_member": readiness.logical_bytes,
            "host_preparation": {str(k): {"status": v[0], "reason": v[1]} for k, v in hosts.items()},
            "production_gate": {"eligible": eligible, "reason": reason},
            "current_production_file_observations": files,
        }

    def _state(self):
        def slots():
            return {"reserved_slots": sorted(self.slots.reserved_slots())}

        def preparation():
            state = self.preparation.store.load()
            journal = self.cleanup_gate._journal(state)
            return {"generation": state["generation"], "member_states": {
                k: r["status"] for k, r in state["members"].items()
            }, "recorded_validation": state.get("validation"), "cleanup_records": len(journal["records"])}

        def production():
            manifest = self.manifest.load()
            return {"recorded_state": manifest["state"], "recorded_members": {
                k: {"state": m.get("state"), "path": m.get("path"), "created_at": m.get("created_at")}
                for k, m in manifest["members"].items()
            }}

        def benchmarks():
            current = self.benchmarks.load_all()
            return {"results": {str(k): v.to_dict() for k, v in current.items()},
                    "omitted_records": len(current._root.get("results", {})) - len(current)}

        files = {}
        sources = [
            ("slots.json", self.slots.path, slots),
            ("host_preparation.json", self.preparation.store.path, preparation),
            ("production_vhdx.json", self.manifest.path, production),
            ("raid10_plan.json", self.plan_store.path, lambda: {"plan": asdict(self.plan_store.load())}),
            ("benchmark_results.json", self.benchmarks.path, benchmarks),
        ]
        if self.deployment.store.path.exists():
            sources.append((
                "storage_deployment.json", self.deployment.store.path,
                lambda: {"deployment": self.deployment.store.load()["deployment"]},
            ))
        from usb_array_manager.services.deployment_log_recovery import LogRecoveryStore
        log_recovery = LogRecoveryStore(self.state_dir)
        if log_recovery.path.exists():
            sources.append(("vhdx_log_recovery.json", log_recovery.path, lambda: {"marker": log_recovery.load()["marker"]}))
        for filename, path, read in sources:
            try:
                path.stat()
                data = read()
                files[filename] = {"status": "PARTIAL" if data.get("omitted_records") else "VALID",
                                   "path": str(path), "data": data}
            except FileNotFoundError:
                files[filename] = {"status": "MISSING", "path": str(path)}
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as error:
                files[filename] = {"status": "INVALID", "path": str(path), "error": _error(error)}
        statuses = {f["status"] for f in files.values()}
        return {"status": "INVALID" if "INVALID" in statuses else "OK" if statuses == {"VALID"} else "PARTIAL",
                "source": "persisted_pc_documents", "snapshot_scope": "per_document", "files": files}

    def _summary(self, devices):
        state = self._state()
        cleanup = self._cleanup()
        operations = MutationJournal(self.state_dir / "mutation_operations.json").summary()
        try:
            backend = self._backend(devices)
            gate = backend["production_gate"]
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            backend = {"error": _error(error)}
            gate = {"eligible": False, "reason": str(error)}
        deployed = backend.get("deployment")
        recovery = backend.get("recovery")
        if recovery is not None:
            eligible = recovery["status"] == "RECOVERED" and not recovery.get("blockers")
        else:
            eligible = deployed["status"] == "COMPLETE" if deployed else gate["eligible"]
        return {
            "status": "BLOCKED" if operations["status"] != "CLEAR" or cleanup["blocked"] or not eligible or state["status"] == "INVALID" else "READY",
            "operations": operations,
            "connected_devices": len(devices), "state": {name: v["status"] for name, v in state["files"].items()},
            "cleanup": {k: v for k, v in cleanup.items() if k != "records"},
            "backend": backend, "storage_mutation_authorized": False,
        }
