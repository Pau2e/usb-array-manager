import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from usb_array_manager import __version__
from usb_array_manager.models.vhdx_probe import (
    VhdxProbeResult,
    VhdxTogetherMember,
    VhdxTogetherResult,
)
from usb_array_manager.services import application_logging as logs


class StructuredEventTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = self.start()

    def start(self):
        session = logs.start_logging(self.root, install_hooks=False)
        self.addCleanup(session.close)
        return session

    def rows(self, session=None):
        stem = (session or self.session).stem
        records = []
        for part in sorted(self.root.glob(stem + "_events_part*.jsonl")):
            data = part.read_bytes()
            self.assertTrue(data.endswith(b"\n"))
            records.extend(json.loads(line) for line in data.decode("utf-8").splitlines())
        return records

    def test_metadata_and_nested_correlation(self):
        @logs.logged_operation
        def inspect(slot):
            logs.safety_event("identity_conflict", precondition={"match": False},
                              result="blocked", details={"reason": "ทดสอบ\nสองบรรทัด"})
            return False

        with logs.operation_context("diagnostics.identity", operation_id="external-review-id") as key:
            self.assertEqual(key, "external-review-id")
            self.assertFalse(inspect(3))
        rows = self.rows()
        operation = [r for r in rows if r["event_type"] != "session_started"]
        self.assertEqual({r["operation_id"] for r in operation}, {key})
        self.assertEqual({r["operation_type"] for r in operation}, {"diagnostics.identity"})
        rejected, = (r for r in operation if r["event_type"] == "identity_conflict")
        self.assertEqual(rejected["precondition"], {"match": False})
        self.assertEqual(rejected["slot"], 3)
        self.assertEqual(rejected["result"], "blocked")
        self.assertEqual(rejected["details"]["reason"], "ทดสอบ\nสองบรรทัด")
        self.assertEqual(rejected["schema_version"], 1)
        self.assertEqual(rejected["session_id"], self.session.session_id)
        self.assertEqual(rejected["app_version"], __version__)
        self.assertEqual(rejected["git_revision"], self.session.git_revision)
        self.assertTrue(rejected["timestamp"].endswith("+00:00"))
        self.assertIn("op=external-review-id", self.session.path.read_text(encoding="utf-8"))

    def test_cross_worker_binding_and_thread_isolation(self):
        def worker(n):
            with logs.bind_operation("probe", operation_id=f"probe-{n}", slot=n):
                for index in range(12):
                    logs.safety_event("sample", result=index)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        rows = [r for r in self.rows() if r["event_type"] == "sample"]
        self.assertEqual(len(rows), 48)
        for slot in range(1, 5):
            group = [r for r in rows if r["operation_id"] == f"probe-{slot}"]
            self.assertEqual([r["result"] for r in group], list(range(12)))
            self.assertEqual({r["slot"] for r in group}, {slot})

    def test_rotate_and_restart_do_not_reopen_existing_parts(self):
        self.session.events.max_bytes = 650
        for index in range(10):
            logs.safety_event("sample", result=index)
        self.session.close()
        files = {p: p.read_bytes() for p in self.root.glob("*.jsonl")}
        self.assertGreater(len(files), 1)
        restarted = self.start()
        logs.safety_event("sample", result="new")
        self.assertNotEqual(self.session.session_id, restarted.session_id)
        self.assertNotIn(restarted.events_path, files)
        self.assertTrue(all(p.read_bytes() == data for p, data in files.items()))
        old = self.rows()
        self.assertEqual([r["result"] for r in old if r["event_type"] == "sample"], list(range(10)))
        self.assertEqual(old[-1]["event_type"], "session_ended")
        self.assertEqual(len({r["operation_id"] for r in old if r["event_type"] == "sample"}), 10)
        self.assertTrue(all(r["operation_id"] for r in old))

    def test_crash_retains_flushed_json_event(self):
        child = self.root / "child"
        script = (
            "import os,sys; from usb_array_manager.services.application_logging import start_logging,safety_event; "
            "start_logging(sys.argv[1], install_hooks=False); safety_event('identity_conflict',slot=2,result='blocked'); "
            "os._exit(23)"
        )
        result = subprocess.run([sys.executable, "-B", "-c", script, str(child)],
                                env=dict(os.environ, PYTHONPATH=str(Path("src").resolve())),
                                capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 23, result.stderr)
        file, = child.glob("*.jsonl")
        rows = [json.loads(line) for line in file.read_bytes().splitlines()]
        self.assertEqual(rows[-1]["event_type"], "identity_conflict")
        self.assertEqual(rows[-1]["slot"], 2)

    def test_failed_result_has_status_and_cleanup_without_claiming_success(self):
        @logs.logged_operation
        def probe():
            return VhdxProbeResult(2, "PROBE FAILED", "probe.vhdx", "unproven", None,
                                   "FAILED to detach", "NTFS", "conflicting mapping",
                                   leftover_path="probe.vhdx")

        @logs.logged_operation
        def together():
            return VhdxTogetherResult("FAILED", "incomplete cleanup", (
                VhdxTogetherMember(2, "usb-2", "probe.vhdx", False, "CLEANUP FAILED", "unproven", cleanup_status="FAILED to detach",
                                   leftover_path="probe.vhdx", may_remain_attached=True),
            ))

        self.assertEqual(probe().status, "PROBE FAILED")
        self.assertEqual(together().status, "FAILED")
        single, group = [r for r in self.rows() if r["event_type"] == "operation_failed"]
        self.assertEqual((single["result"]["status"], single["slot"]), ("PROBE FAILED", 2))
        self.assertEqual(single["cleanup"], {"status": "FAILED to detach", "leftover_path": "probe.vhdx"})
        self.assertTrue(group["cleanup"][0]["may_remain_attached"])
        self.assertIsNone(group["traceback"])

    def test_guard_and_outer_exception_preserve_object_traceback_and_operation(self):
        failure = RuntimeError("identity changed")
        failure.details = "native mapping changed"

        @logs.logged_operation
        @logs.safety_failure("detach_ownership_failed", precondition="original handle")
        def detach(slot):
            raise failure

        with self.assertRaises(RuntimeError) as caught:
            detach(4)
        self.assertIs(caught.exception, failure)
        guard, operation = [r for r in self.rows()
                            if r["event_type"] in {"detach_ownership_failed", "operation_failed"}]
        self.assertEqual(guard["operation_id"], operation["operation_id"])
        self.assertEqual(guard["slot"], 4)
        for row in (guard, operation):
            self.assertIn("test_structured_events.py", row["traceback"])
            self.assertIn("RuntimeError: identity changed", row["traceback"])
            self.assertIn("native mapping changed", row["traceback"])

    def test_json_sink_failure_preserves_guard_action_and_text_log(self):
        called = Mock(return_value=7)

        @logs.logged_operation
        def run():
            logs.safety_event("unexpected_device_state", result="blocked")
            return called()

        with patch.object(self.session.events, "write", side_effect=OSError("simulated JSON disk full")):
            self.assertEqual(run(), 7)
        called.assert_called_once_with()
        self.assertIn("simulated JSON disk full", logs.logging_status())
        self.assertIn("COMPLETE", self.session.path.read_text(encoding="utf-8"))

    def test_missing_git_records_null(self):
        self.session.close()
        with patch.object(logs, "git_revision", return_value=None):
            restarted = self.start()
        self.assertIsNone(self.rows(restarted)[0]["git_revision"])
