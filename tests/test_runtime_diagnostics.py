"""Read-only diagnostics against disposable PC state and injected Windows observations."""

import ctypes
import json
import tempfile
import threading
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from test_host_preparation import member

from usb_array_manager.services.host_preparation import HostPreparationService
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
from usb_array_manager.services.production_windows import (
    OpenParameters,
    StorageType,
    WindowsProductionRunner,
)
from usb_array_manager.services.runtime_diagnostics import (
    DIAGNOSTIC_COMMANDS,
    RuntimeDiagnostics,
)
from usb_array_manager.services.slot_store import SlotStore
from usb_array_manager.services.state_file import (
    StateError,
    StateFile,
    observe_state_files,
    open_state_observation,
)


class RuntimeDiagnosticTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.app = RuntimeDiagnostics(self.dir)
        self.device = member(filesystem="NTFS")
        self.detection = patch("usb_array_manager.services.runtime_diagnostics.detect_usb_storage_devices",
                               return_value=[self.device])
        self.detect = self.detection.start()
        self.addCleanup(self.detection.stop)

    def test_all_commands_run_without_creating_state_or_dispatching_mutations(self):
        commands = {"inventory", "identity", "health", "cleanup", "backend", "state", "summary", "operations", "deployment", "vhdx-headers", "recovery", "disconnect-plan"}
        self.assertEqual(set(DIAGNOSTIC_COMMANDS), commands)
        with ExitStack() as stack:
            prohibited = []
            for owner, methods in (
                (StateFile, ("commit",)), (SlotStore, ("_save_assignments",)),
                (HostPreparationService, ("recheck", "prepare", "approve_connection", "record_validation")),
                (ProbeCleanupGate, ("begin", "begin_together", "reconcile")),
                (WindowsProductionRunner, ("create", "attach", "detach", "prepare_paths")),
            ):
                for method in methods:
                    prohibited.append(stack.enter_context(patch.object(owner, method,
                        side_effect=AssertionError(f"storage mutation attempted: {method}"))))
            for command in DIAGNOSTIC_COMMANDS:
                with self.subTest(command=command):
                    data = self.app.run(command)
                    self.assertIsInstance(json.loads(json.dumps(data, allow_nan=False)), dict)
                    self.assertEqual(list(self.dir.iterdir()), [])
            for mutation in prohibited:
                mutation.assert_not_called()
        self.assertEqual(self.detect.call_count, 5)  # state and cleanup use only PC receipts.
        with self.assertRaises(ValueError):
            self.app.run("prepare")

    def test_identity_calls_normal_gui_service_and_reports_conflicting_candidate(self):
        self.app.slots.assign(self.device, 1)
        before = self.app.slots.path.read_bytes()
        swapped = replace(self.device, serial_number="OTHER")
        self.detect.return_value = [swapped]
        service = self.app.preparation
        with patch.object(service, "identity_reconciliation", wraps=service.identity_reconciliation) as proof:
            data = self.app.run("identity")
        proof.assert_called_once_with(1, [swapped])
        row = data["slots"][0]
        self.assertEqual(row["result"], "NO MATCH")
        self.assertIn("serial_number", row["candidates"][0]["conflicts"])
        self.assertEqual(self.app.slots.path.read_bytes(), before)

    def test_health_uses_slot_projection_and_preserves_authoritative_snapshot(self):
        self.app.slots.assign(self.device, 1)
        changed = replace(self.device, health_status="Warning")
        self.detect.return_value = [changed]
        before = self.app.slots.path.read_bytes()
        with patch.object(self.app.slots, "reconcile", wraps=self.app.slots.reconcile) as reconcile, \
             patch.object(self.app.preparation, "status", wraps=self.app.preparation.status) as status:
            row, = self.app.run("health")["devices"]
        reconcile.assert_called_once_with([changed], persist=False)
        status.assert_called_once_with(1, [changed])
        self.assertEqual(row["health"], "Warning")
        self.assertFalse(row["physical_health_allows"])
        self.assertEqual(self.app.slots.path.read_bytes(), before)

    def test_cleanup_reports_same_durable_latch_and_keeps_running_receipt(self):
        receipt = self.app.cleanup_gate.begin(self.device)
        before = self.app.preparation.store.path.read_bytes()
        with patch.object(self.app.cleanup_gate, "block_reason", wraps=self.app.cleanup_gate.block_reason) as check:
            data = self.app.run("cleanup")
        check.assert_called_once_with()
        self.assertTrue(data["blocked"])
        self.assertEqual(data["counts"], {"RUNNING": 1})
        self.assertEqual(data["records"][0]["record_id"], receipt)
        self.assertEqual(self.app.preparation.store.path.read_bytes(), before)
        self.detect.assert_not_called()

    def test_corrupted_and_missing_documents_report_separate_results(self):
        self.app.slots.path.write_text("broken", encoding="utf-8")
        self.app.preparation.store.path.write_text(json.dumps({
            "schema_version": 1, "generation": 0, "members": {}, "probe_cleanup": {"bad": True}
        }), encoding="utf-8")
        self.app.plan_store.path.write_text(json.dumps({
            "schema_version": 1, "pairs": [[1, 2], [3, 4]], "saved_at": "2026-10-16T12:00:00"
        }), encoding="utf-8")
        before = {p.name: p.read_bytes() for p in self.dir.iterdir()}
        state = self.app.run("state")
        self.assertEqual(state["status"], "INVALID")
        self.assertEqual(state["files"]["slots.json"]["status"], "INVALID")
        self.assertEqual(state["files"]["host_preparation.json"]["status"], "INVALID")
        self.assertEqual(state["files"]["raid10_plan.json"]["status"], "VALID")
        self.assertEqual(state["files"]["production_vhdx.json"]["status"], "MISSING")
        self.assertTrue(self.app.run("cleanup")["blocked"])
        summary = self.app.run("summary")
        self.assertEqual(summary["status"], "BLOCKED")
        self.assertFalse(summary["storage_mutation_authorized"])
        self.assertEqual({p.name: p.read_bytes() for p in self.dir.iterdir()}, before)

    def test_standalone_session_preserves_historical_validation_but_cannot_present_it_as_current(self):
        from test_production_vhdx import ProductionVhdxTests

        fixture = ProductionVhdxTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        app = RuntimeDiagnostics(fixture.root)
        app.preparation = HostPreparationService(app.slots, fixture.preparation.store, elevated=lambda: True)
        app.cleanup_gate = ProbeCleanupGate(app.preparation.store)
        app.production.preparation = app.preparation
        app.plan_store.save(fixture.plan.pairs)
        self.detect.return_value = fixture.devices
        self.assertTrue(fixture.preparation.store.load()["validation"])
        with patch.object(app.backend, "assess", wraps=app.backend.assess) as assess, \
             patch.object(app.production, "gate", wraps=app.production.gate) as gate:
            backend = app.run("backend")
        assess.assert_called_once()
        gate.assert_called_once_with(fixture.devices)
        self.assertFalse(backend["current_session_four_member_proof"])
        self.assertFalse(backend["production_gate"]["eligible"])
        self.assertEqual(next(c["status"] for c in backend["checks"]
                              if c["name"] == "Four-member VHDX validation"), "BLOCKED")
        self.assertTrue(app.run("state")["files"]["host_preparation.json"]["data"]["recorded_validation"])

    def test_read_scope_observes_each_document_once_and_refuses_state_commits(self):
        store = StateFile(self.dir / "counter.json")
        store.path.write_text('{"v":1}', encoding="utf-8")
        with observe_state_files():
            initial = store.read({})
            pending = self.dir / "replacement.tmp"
            pending.write_text('{"v":2}', encoding="utf-8")
            pending.replace(store.path)
            self.assertEqual(store.read({})["v"], 1)
            with self.assertRaises(StateError):
                store.commit(initial)
        with observe_state_files():
            self.assertEqual(store.read({})["v"], 2)
        self.assertFalse(store.lock_path.exists())

    def test_existing_writer_waits_for_observation_before_atomic_replacement(self):
        store = StateFile(self.dir / "counter.json")
        original = store.draft({"v": 1})
        store.commit(original)
        pending = store.read({})
        pending["v"] = 2
        started, finished = threading.Event(), threading.Event()
        failures = []

        def commit():
            started.set()
            try:
                store.commit(pending)
            except OSError as error:
                failures.append(error)
            finally:
                finished.set()

        writer = threading.Thread(target=commit)

        def open_during_observation(path):
            writer.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(finished.wait(0.08))
            return open_state_observation(path)

        with observe_state_files(), patch("usb_array_manager.services.state_file.open_state_observation",
                                          side_effect=open_during_observation):
            self.assertEqual(store.read({})["v"], 1)
        writer.join(timeout=3)
        self.assertTrue(finished.is_set())
        self.assertEqual(failures, [])
        self.assertEqual(store.read({})["v"], 2)

    def test_native_info_only_handle_requests_read_only_backing_store(self):
        runner = object.__new__(WindowsProductionRunner)
        runner.storage_type = StorageType()
        runner.virtual = Mock()
        observed = []

        def open_image(_storage, _path, access, _flags, params, result):
            options = ctypes.cast(params, ctypes.POINTER(OpenParameters)).contents
            observed.append((options.version, bool(options.v2.info_only), bool(options.v2.read_only), access))
            ctypes.cast(result, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(42)
            return 0

        runner.virtual.OpenVirtualDisk.side_effect = open_image
        runner._open_image("simulated", info_only=True)
        runner._open_image("simulated", info_only=False)
        self.assertEqual(observed, [(2, True, True, 0), (2, False, False, 0)])
