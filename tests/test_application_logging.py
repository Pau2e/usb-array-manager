import base64
import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import warnings

from usb_array_manager.services import application_logging as logs
from usb_array_manager.services.vhdx_probe import VhdxProbeError


class PermanentLoggingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = logs.start_logging(self.root, install_hooks=False)
        self.addCleanup(self.session.close)

    def text(self):
        return "\n".join(p.read_text(encoding="utf-8") for p in sorted(self.root.glob("*.txt")))

    def test_utf8_full_multiline_diagnostic_is_flushed_with_context(self):
        logs.log_event("USB", "ภาษาไทย\nidentity evidence: Container/Volume/FileId")
        text = self.text()
        self.assertIn("ภาษาไทย", text)
        self.assertIn("pid=", text)
        self.assertIn("thread=", text)
        self.assertIn("Session: START", text)
        self.assertIn("identity evidence", text)

    def test_restart_keeps_old_file_and_uses_new_session(self):
        logs.log_event("first", "DO NOT ERASE")
        path = logs.log_path()
        self.session.close()
        old = path.read_bytes()
        self.session = logs.start_logging(self.root, install_hooks=False)
        self.addCleanup(self.session.close)
        self.assertNotEqual(logs.log_path(), path)
        self.assertEqual(path.read_bytes(), old)
        self.assertIn("END - orderly shutdown", old.decode())

    def test_splitting_preserves_all_records_without_deleting_parts(self):
        self.session.handler.max_bytes = 600
        for i in range(25):
            logs.log_event("split", f"RECORD-{i:03d}:" + "x" * 150)
        files = list(self.root.glob("*_part*.txt"))
        self.assertGreater(len(files), 2)
        text = self.text()
        for i in range(25):
            self.assertEqual(text.count(f"RECORD-{i:03d}:"), 1)

    def test_threads_write_whole_records_without_loss(self):
        def worker(n):
            for i in range(60):
                logs.log_event("worker", f"THREAD-{n}-EVENT-{i:03d}!")
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(5)]
        for t in threads:t.start()
        for t in threads:t.join()
        text = self.text()
        for n in range(5):
            for i in range(60):self.assertEqual(text.count(f"THREAD-{n}-EVENT-{i:03d}!"), 1)

    def test_independent_processes_never_share_or_overwrite_session_files(self):
        script = "from pathlib import Path; import sys; from usb_array_manager.services.application_logging import *; s=start_logging(Path(sys.argv[1]),install_hooks=False); log_event('child',sys.argv[2]); s.close()"
        env = dict(os.environ, PYTHONPATH=str(Path("src").resolve()))
        children = [subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root), f"CHILD-{i}"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(2)]
        for child in children:
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(len(list(self.root.glob("*_part001.txt"))), 3)
        self.assertIn("CHILD-0", self.text())
        self.assertIn("CHILD-1", self.text())

    def test_abrupt_exit_retains_already_flushed_events(self):
        script = "from pathlib import Path; import sys,os; from usb_array_manager.services.application_logging import *; start_logging(Path(sys.argv[1]),install_hooks=False); log_event('before crash','LAST-COMPLETED-EVENT'); os._exit(7)"
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.root)],
            env=dict(os.environ, PYTHONPATH=str(Path('src').resolve())), capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 7)
        self.assertIn("LAST-COMPLETED-EVENT", self.text())

    def test_write_failure_does_not_change_storage_result_or_retry(self):
        original = self.session.handler.stream
        self.session.handler.stream = Mock(write=Mock(side_effect=OSError("disk full")))
        calls = []
        @logs.logged_operation
        def operation():
            calls.append(1)
            return "original-result"
        try:
            self.assertEqual(operation(), "original-result")
            self.assertEqual(calls, [1])
            self.assertIn("disk full", logs.logging_status())
        finally:
            self.session.handler.stream = original

    def test_startup_directory_failure_is_explicit(self):
        self.session.close()
        path = self.root / "ordinary-file"
        path.write_text("not a directory")
        session = logs.start_logging(path, install_hooks=False)
        self.addCleanup(session.close)
        self.assertIsNone(logs.log_path())
        self.assertIn("unavailable", logs.logging_status())
        logs.log_event("test", "must not raise")

    def test_exception_contains_traceback_and_underlying_windows_details(self):
        try:
            raise VhdxProbeError("Windows storage inspection failed.", details="VHDX target identity changed: image_id")
        except VhdxProbeError as error:
            logs.log_exception("Probe", "FAILED", error)
        text = self.text()
        self.assertIn("Traceback", text)
        self.assertIn("image_id", text)
        self.assertIn("Windows storage inspection failed", text)

    def test_command_captures_script_stdin_stdout_stderr_without_changing_call(self):
        script = "Get-Disk # read-only simulated command"
        command = ["powershell.exe", "-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode()]
        result = subprocess.CompletedProcess(command, 1, b"raw output", b"image_id conflict")
        with patch.object(subprocess, "run", return_value=result) as run:
            self.assertIs(logs.run_logged(command, input=b"identity payload", timeout=12, capture_output=True), result)
            run.assert_called_once_with(command, input=b"identity payload", timeout=12, capture_output=True)
        text = self.text()
        for expected in (script, "identity payload", "raw output", "image_id conflict", "EXIT 1"):
            self.assertIn(expected, text)

    def test_command_file_content_is_retained_before_temporary_script_disappears(self):
        path = self.root / "script.txt"
        path.write_text("select vdisk file=\"SIMULATED-ONLY\"", encoding="utf-8")
        result = subprocess.CompletedProcess([], 0, b"", b"")
        with patch.object(subprocess, "run", return_value=result):
            logs.run_logged(["diskpart.exe", "/s", str(path)])
        path.unlink()
        self.assertIn("SIMULATED-ONLY", self.text())

    def test_timeout_preserves_original_exception_and_partial_output(self):
        error = subprocess.TimeoutExpired("fake", 1, output=b"partial stdout", stderr=b"partial stderr")
        with patch.object(subprocess, "run", side_effect=error) as run:
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                logs.run_logged(["fake"], timeout=1)
            self.assertIs(caught.exception, error)
            run.assert_called_once()
        self.assertIn("partial stdout", self.text())
        self.assertIn("partial stderr", self.text())

    def test_callback_is_called_once_and_original_failure_propagates(self):
        error = RuntimeError("callback failed")
        callback = Mock(side_effect=error)
        with self.assertRaises(RuntimeError) as caught:
            logs.logged_callback("progress", callback)(22, "phase")
        self.assertIs(caught.exception, error)
        callback.assert_called_once_with(22, "phase")
        self.assertIn("22 | phase", self.text())

    def test_operation_returns_original_result_and_raises_original_error(self):
        result = object()
        @logs.logged_operation
        def good():return result
        error = ValueError("do not replace this error")
        @logs.logged_operation
        def bad():raise error
        self.assertIs(good(), result)
        with self.assertRaises(ValueError) as caught:bad()
        self.assertIs(caught.exception, error)
        self.assertIn("COMPLETE after", self.text())
        self.assertIn("FAILED after", self.text())

    def test_standard_logging_and_saved_cleanup_snapshot_are_included(self):
        logging.getLogger("independent-component").warning("provider warning")
        state = {"probe_cleanup": {"records": [{"state": "UNRESOLVED", "result": {"diagnostic_details": "image_id mismatch; no proven attachment receipt"}}]}}
        path = self.root / "host_preparation.json"
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        logs.record_saved_state(self.root)
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("provider warning", self.text())
        self.assertIn("image_id mismatch", self.text())

    def test_hooks_capture_console_warning_uncaught_thread_and_qt_then_restore(self):
        self.session.close()
        from PySide6.QtCore import qWarning
        original_stdout, original_hook, original_thread = sys.stdout, sys.excepthook, threading.excepthook
        with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", io.StringIO()):
            console = sys.stdout
            session = logs.start_logging(self.root, install_hooks=True)
            try:
                print("console message")
                print("console error", file=sys.stderr)
                warnings.warn("warning message", RuntimeWarning)
                qWarning("Qt diagnostic")
                try:raise RuntimeError("uncaught hook message")
                except RuntimeError as error:sys.excepthook(type(error), error, error.__traceback__)
                def bad_thread():raise RuntimeError("thread hook message")
                thread = threading.Thread(target=bad_thread);thread.start();thread.join()
                class Unraisable:
                    def __del__(self):raise RuntimeError("unraisable cleanup message")
                broken = Unraisable()
                del broken
                text = self.text()
                for value in ("console message", "console error", "warning message", "Qt diagnostic", "uncaught hook message", "thread hook message", "unraisable cleanup message"):
                    self.assertIn(value, text)
            finally:session.close()
            self.assertIs(sys.stdout, console)
        self.assertIs(sys.stdout, original_stdout)
        self.assertIs(sys.excepthook, original_hook)
        self.assertIs(threading.excepthook, original_thread)


class WorkerLoggingTests(unittest.TestCase):
    setUp = PermanentLoggingTests.setUp
    text = PermanentLoggingTests.text
    def test_worker_failure_is_durable_without_gui_signal_receiver(self):
        from usb_array_manager.ui.main_window import VhdxProbeThread
        from test_vhdx_probe import device
        worker = VhdxProbeThread(device(), True)
        error = VhdxProbeError("inspection failed", details="image_id changed; attachment receipt incomplete")
        with patch("usb_array_manager.ui.main_window.probe_vhdx_backend", side_effect=error):
            worker.run()
        self.assertIn("image_id changed", self.text())
        self.assertIn("VHDX probe worker", self.text())

    def test_clear_visible_log_never_clears_permanent_file(self):
        from PySide6.QtWidgets import QApplication
        from usb_array_manager.ui.device_tabs import LogsTab
        app = QApplication.instance() or QApplication([])
        page = LogsTab()
        try:
            page.add_entry("Cleanup", "UNRESOLVED identity")
            page.clear_button.click()
            self.assertEqual(page.output.toPlainText(), "")
            self.assertIn("UNRESOLVED identity", self.text())
            self.assertIn("Permanent log:", page.file_status.text())
            self.assertTrue(page.open_logs_button.isEnabled())
        finally:page.close()

    def test_read_only_inventory_observer_error_survives_without_gui_receiver(self):
        from usb_array_manager.ui.main_window import DeviceScanThread
        worker = DeviceScanThread()
        worker.production_observer = Mock(side_effect=ValueError("manifest observation conflict"))
        with patch("usb_array_manager.ui.main_window.detect_usb_storage_devices", return_value=[]):
            worker.run()
        self.assertIn("manifest observation conflict", self.text())
        self.assertIn("Traceback", self.text())

    def test_production_worker_preserves_failed_cleanup_details(self):
        from usb_array_manager.ui.production_vhdx import ProductionWorker
        def operation(log):
            log("attach step complete")
            raise VhdxProbeError("cleanup blocked", details="original FileId / volume serial evidence")
        worker = ProductionWorker("test-only", operation)
        worker.run()
        self.assertIn("attach step complete", self.text())
        self.assertIn("original FileId / volume serial evidence", self.text())
