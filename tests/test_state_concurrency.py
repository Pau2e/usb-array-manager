"""Real process tests on disposable PC metadata; no USB/VHDX operations."""

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_batch_operations import benchmark, device, probe_result
from test_slot_store import make_device

from usb_array_manager.services.benchmark_store import (
    BenchmarkStore,
    BenchmarkStoreError,
)
from usb_array_manager.services.host_preparation import (
    PreparationError,
    PreparationStore,
)
from usb_array_manager.services.probe_cleanup import (
    ProbeCleanupBlocked,
    ProbeCleanupGate,
)
from usb_array_manager.services.production_vhdx import (
    ProductionError,
    ProductionManifest,
)
from usb_array_manager.services.raid10_plan_store import (
    Raid10PlanStore,
    Raid10PlanStoreError,
)
from usb_array_manager.services.slot_store import SlotStore, SlotStoreError
from usb_array_manager.services.state_file import ProcessFileLock, StateError, StateFile

LOCK_HOLDER = r"""
import sys
from pathlib import Path
from usb_array_manager.services.state_file import ProcessFileLock
with ProcessFileLock(Path(sys.argv[1]),timeout=0):
    print('READY',flush=True)
    sys.stdin.readline()
"""

CRASH_WRITER = r"""
import os,sys
from pathlib import Path
from unittest.mock import patch
from usb_array_manager.services.state_file import StateFile
state=StateFile(Path(sys.argv[1]))
data=state.read({})
data['value']='UNCOMMITTED'
with patch('usb_array_manager.services.state_file.os.replace',side_effect=lambda *_:os._exit(23)):
    state.commit(data)
"""

COUNTER_WRITER = r"""
import sys
from pathlib import Path
from usb_array_manager.services.state_file import StateFile,StateError
state=StateFile(Path(sys.argv[1]))
for _ in range(10):
    for attempt in range(100):
        data=state.read({})
        data['counter']+=1
        try:
            state.commit(data)
            break
        except StateError:
            if attempt==99: raise
print('DONE')
"""

SLOT_WRITER = r"""
import sys
from dataclasses import replace
from pathlib import Path
from test_slot_store import make_device
from usb_array_manager.services.slot_store import SlotStore, SlotStoreError, _identity_from_device, _snapshot_from_device
store=SlotStore(Path(sys.argv[1]))
data=store._load_assignments()
print('READY',flush=True)
sys.stdin.readline()
if sys.argv[2]=='new':
    member=replace(make_device(serial='SECOND',container_id='SECOND',usb_device_id='SECOND',pnp_device_id='SECOND'),storage_unique_id='SECOND')
    data[2]={'identity':_identity_from_device(member),'last_known_device':_snapshot_from_device(member),'preparation_reference':_snapshot_from_device(member)}
    data[1]['trusted_identity_review']='NEW-STRONG-EVIDENCE'
try:
    store._save_assignments(data)
    print('COMMITTED',flush=True)
except SlotStoreError:
    print('REJECTED',flush=True)
"""


class StateConcurrencyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "slots.json"
        SlotStore(self.path).assign(make_device(), 1)

    def writer(self, mode):
        child = subprocess.Popen(
            [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                "-c",
                SLOT_WRITER,
                str(self.path),
                mode,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=dict(os.environ),
        )
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.assertEqual(child.stdout.readline().strip(), "READY")
        return child

    def test_two_processes_stale_slot_writer_cannot_erase_new_reservation_or_proof(
        self,
    ):
        first, stale = self.writer("new"), self.writer("stale")
        out, error = first.communicate("commit\n", timeout=15)
        self.assertEqual(first.returncode, 0, error)
        self.assertEqual(out.strip(), "COMMITTED")
        committed = self.path.read_bytes()
        out, error = stale.communicate("commit\n", timeout=15)
        self.assertEqual(stale.returncode, 0, error)
        self.assertEqual(out.strip(), "REJECTED")
        self.assertEqual(self.path.read_bytes(), committed)
        data = json.loads(committed)
        self.assertEqual(set(data["slots"]), {"1", "2"})
        self.assertEqual(
            data["slots"]["1"]["trusted_identity_review"], "NEW-STRONG-EVIDENCE"
        )

    def test_independent_store_instances_reject_old_slot_snapshot_after_later_read(
        self,
    ):
        first, second = SlotStore(self.path), SlotStore(self.path)
        current, obsolete = first._load_assignments(), second._load_assignments()
        current[1]["trusted_identity_review"] = "PROVEN"
        first._save_assignments(current)
        second._load_assignments()  # Must not bless the separately retained old object.
        committed = self.path.read_bytes()
        with self.assertRaises(SlotStoreError):
            second._save_assignments(obsolete)
        self.assertEqual(self.path.read_bytes(), committed)

    def test_slot_unknown_fields_survive_new_reservation(self):
        data = json.loads(self.path.read_text())
        data["future_root"] = {"preserve": True}
        data["slots"]["1"]["future_identity_proof"] = "KEEP"
        self.path.write_text(json.dumps(data), encoding="utf-8")
        SlotStore(self.path).assign(
            make_device(
                serial="NEW",
                container_id="NEW",
                usb_device_id="NEW",
                pnp_device_id="NEW",
            ),
            2,
        )
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["future_root"], data["future_root"])
        self.assertEqual(saved["slots"]["1"]["future_identity_proof"], "KEEP")

    def test_benchmark_stale_snapshot_is_rejected_and_unknown_fields_preserved(self):
        path = self.root / "benchmark_results.json"
        store = BenchmarkStore(path)
        store.save(benchmark())
        data = json.loads(path.read_text())
        data["future"] = "KEEP"
        data["results"]["1"]["future_metric"] = "KEEP"
        path.write_text(json.dumps(data), encoding="utf-8")
        stale = store.load_all()
        BenchmarkStore(path).save(benchmark(2))
        with self.assertRaises(BenchmarkStoreError):
            store._save_all(stale)
        store.save(benchmark())
        saved = json.loads(path.read_text())
        self.assertEqual(saved["future"], "KEEP")
        self.assertEqual(saved["results"]["1"]["future_metric"], "KEEP")
        self.assertIn(2, BenchmarkStore(path).load_all())

    def test_plan_stale_writer_rejected_until_explicit_reload(self):
        path = self.root / "raid10_plan.json"
        first, second = Raid10PlanStore(path), Raid10PlanStore(path)
        first.save(((1, 2), (3, 4)))
        second.load()
        first.save(((1, 3), (2, 4)))
        committed = path.read_bytes()
        with self.assertRaises(Raid10PlanStoreError):
            second.save(((1, 4), (2, 3)))
        self.assertEqual(path.read_bytes(), committed)
        second.load()
        second.save(((1, 4), (2, 3)))
        self.assertEqual(Raid10PlanStore(path).load().pairs, ((1, 4), (2, 3)))

    def test_invalid_plan_read_does_not_authorize_implicit_repair_on_save(self):
        path = self.root / "raid10_plan.json"
        path.write_text('{"schema_version":2,"future":"KEEP"}', encoding="utf-8")
        before = path.read_bytes()
        store = Raid10PlanStore(path)
        with self.assertRaises(Raid10PlanStoreError):
            store.load()
        with self.assertRaises(Raid10PlanStoreError):
            store.save(((1, 2), (3, 4)))
        self.assertEqual(path.read_bytes(), before)

    def test_preparation_stale_clean_snapshot_cannot_erase_running_or_unresolved_cleanup(
        self,
    ):
        path = self.root / "host_preparation.json"
        first, stale_store = PreparationStore(path), PreparationStore(path)
        stale = stale_store.load()
        gate = ProbeCleanupGate(first)
        token = gate.begin(device(1))
        for state in ("RUNNING", "UNRESOLVED"):
            with self.subTest(state=state):
                if state == "UNRESOLVED":
                    gate.complete(
                        token,
                        probe_result(
                            1,
                            cleanup_status="FAILED to delete: UNPROVEN / INCOMPLETE",
                            leftover_path="unresolved.vhdx",
                        ),
                    )
                committed = path.read_bytes()
                stale_store.load()
                with self.assertRaises(PreparationError):
                    stale_store.save(stale)
                self.assertEqual(path.read_bytes(), committed)
                self.assertEqual(
                    first.load()["probe_cleanup"]["records"][0]["state"], state
                )
                with self.assertRaises(ProbeCleanupBlocked):
                    ProbeCleanupGate(PreparationStore(path)).begin(device(2))

    def test_preparation_unknown_fields_and_legacy_state_survive(self):
        path = self.root / "host_preparation.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "generation": 0,
                    "members": {},
                    "validation": None,
                    "future": {"proof": "KEEP"},
                }
            ),
            encoding="utf-8",
        )
        store = PreparationStore(path)
        data = store.load()
        data["generation"] += 1
        store.save(data)
        self.assertEqual(PreparationStore(path).load()["future"], {"proof": "KEEP"})

    def test_manifest_old_snapshot_and_deepcopy_cannot_erase_newer_proof(self):
        from test_production_vhdx import ProductionVhdxTests

        fixture = ProductionVhdxTests(
            "test_typed_confirmation_no_single_click_execution"
        )
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.create()
        first, second = fixture.manifest, ProductionManifest(fixture.manifest.path)
        current, stale = first.load(), second.load()
        current["future_proof"] = {"strong": "NEW"}
        first.save(current)
        for old in (stale, copy.deepcopy(stale), dict(stale)):
            second.load()
            committed = first.path.read_bytes()
            with self.assertRaises(ProductionError):
                second.save(old)
            self.assertEqual(first.path.read_bytes(), committed)
        self.assertEqual(second.load()["future_proof"], {"strong": "NEW"})

    def test_legacy_slot_state_reads_without_revision_and_normal_write_adds_one(self):
        data = json.loads(self.path.read_text())
        data.pop("_state_revision", None)
        self.path.write_text(json.dumps(data), encoding="utf-8")
        store = SlotStore(self.path)
        self.assertEqual(store.reconcile([make_device()])[0].slot, 1)
        store.assign(
            make_device(
                serial="NEW",
                container_id="NEW",
                usb_device_id="NEW",
                pnp_device_id="NEW",
            ),
            2,
        )
        self.assertTrue(json.loads(self.path.read_text())["_state_revision"])


class StateAtomicityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "state.json"
        self.state = StateFile(self.path)
        data = self.state.read({"value": "GOOD", "counter": 0})
        self.state.commit(data)

    def child(self, script, path=None):
        child = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-B", "-c", script, str(path or self.path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=dict(os.environ),
        )
        self.addCleanup(lambda: child.poll() is None and child.kill())
        return child

    def test_identical_content_commit_still_invalidates_old_revision(self):
        first, stale = self.state.read({}), self.state.read({})
        self.state.commit(first)
        with self.assertRaises(StateError):
            self.state.commit(stale)

    def test_cross_process_lock_failure_preserves_committed_state(self):
        snapshot = self.state.read({})
        before = self.path.read_bytes()
        child = self.child(LOCK_HOLDER, self.state.lock_path)
        self.assertEqual(child.stdout.readline().strip(), "READY")
        with self.assertRaises(StateError):
            self.state.commit(snapshot)
        self.assertEqual(self.path.read_bytes(), before)
        child.communicate("release\n", timeout=10)
        self.assertEqual(child.returncode, 0)
        self.state.commit(snapshot)

    def test_interrupted_process_does_not_replace_last_good_json_and_lock_is_released(
        self,
    ):
        before = self.path.read_bytes()
        child = self.child(CRASH_WRITER)
        child.communicate(timeout=20)
        self.assertEqual(child.returncode, 23)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.state.read({})["value"], "GOOD")
        self.assertTrue(list(self.root.glob("state.json.*.tmp")))
        latest = self.state.read({})
        latest["value"] = "RECOVERED"
        self.state.commit(latest)
        self.assertEqual(StateFile(self.path).read({})["value"], "RECOVERED")

    def test_replace_or_flush_failure_preserves_good_json(self):
        for function in ("os.replace", "os.fsync"):
            with self.subTest(function=function):
                before = self.path.read_bytes()
                data = self.state.read({})
                data["value"] = "BAD"
                with (
                    patch(
                        "usb_array_manager.services.state_file." + function,
                        side_effect=OSError("interrupted"),
                    ),
                    self.assertRaises(OSError),
                ):
                    self.state.commit(data)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse(list(self.root.glob("state.json.*.tmp")))

    def test_existing_conflicting_staging_file_is_never_removed(self):
        before = self.path.read_bytes()
        data = self.state.read({})
        staging = self.root / "state.json.FIXED.tmp"
        staging.write_bytes(b"UNRELATED")
        with (
            patch(
                "usb_array_manager.services.state_file.uuid.uuid4",
                return_value=Mock(hex="FIXED"),
            ),
            self.assertRaises(FileExistsError),
        ):
            self.state.commit(data)
        self.assertEqual(staging.read_bytes(), b"UNRELATED")
        self.assertEqual(self.path.read_bytes(), before)

    def test_concurrent_process_updates_remain_complete_json(self):
        children = [self.child(COUNTER_WRITER) for _ in range(2)]
        for _ in range(30):
            data = self.state.read({})
            self.assertIn("counter", data)
        for child in children:
            out, error = child.communicate(timeout=30)
            self.assertEqual(child.returncode, 0, error)
            self.assertIn("DONE", out)
        self.assertEqual(json.loads(self.path.read_text())["counter"], 20)

    def test_unreadable_or_invalid_revision_fails_closed(self):
        for raw in ("not-json", '{"_state_revision":null}', "[]"):
            self.path.write_text(raw, encoding="utf-8")
            with self.assertRaises(StateError):
                self.state.read({})
            self.assertEqual(self.path.read_text(), raw)


class ApplicationWriterTests(unittest.TestCase):
    def test_single_instance_holds_writer_until_exit_then_restart_is_allowed(self):
        from usb_array_manager import app

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            def execute():
                with (
                    self.assertRaises(StateError),
                    ProcessFileLock(root / "application.writer.lock", timeout=0),
                ):
                    pass
                return 0

            with (
                patch.object(app, "QApplication") as qt,
                patch.object(
                    app, "default_slot_config_path", return_value=root / "slots.json"
                ),
                patch.object(app, "MainWindow") as window,
            ):
                qt.return_value.exec.side_effect = execute
                self.assertEqual(app.main(), 0)
                self.assertEqual(app.main(), 0)
                self.assertEqual(window.call_count, 2)

    def test_second_instance_never_constructs_storage_window(self):
        from usb_array_manager import app

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (
                ProcessFileLock(root / "application.writer.lock", timeout=0),
                patch.object(app, "QApplication"),
                patch.object(
                    app, "default_slot_config_path", return_value=root / "slots.json"
                ),
                patch.object(app, "MainWindow") as window,
                patch.object(app.QMessageBox, "warning") as warning,
            ):
                self.assertEqual(app.main(), 2)
                window.assert_not_called()
                self.assertIn("second instance", warning.call_args.args[2])

    def test_lock_permission_failure_does_not_open_mutable_window(self):
        from usb_array_manager import app

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(app, "default_slot_config_path", return_value=Path(directory) / "slots.json"),
            patch.object(app, "QApplication"),
            patch.object(app, "ProcessFileLock", side_effect=StateError("denied")),
            patch.object(app, "MainWindow") as window,
            patch.object(app.QMessageBox, "warning"),
        ):
            self.assertEqual(app.main(), 2)
            window.assert_not_called()


if __name__ == "__main__":
    unittest.main()
