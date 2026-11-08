"""Public CLI contract and correlation with durable events."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from usb_array_manager import __version__, diagnostics
from usb_array_manager.services import application_logging as logs


class DiagnosticCliTests(unittest.TestCase):
    def invoke(self, args):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = diagnostics.main(args)
        return status, json.loads(stdout.getvalue())

    def test_unknown_and_mutating_names_never_dispatch(self):
        with patch.object(diagnostics, "RuntimeDiagnostics") as service, patch.object(diagnostics, "start_logging") as start:
            for args in ([], ["format"], ["cleanup", "--repair"], ["probe"], ["create"], ["state", "x"]):
                with self.subTest(args=args):
                    exit_code, payload = self.invoke(args)
                    self.assertEqual(exit_code, 2)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["error"]["type"], "invalid_command")
                    self.assertIsNone(payload["data"])
            start.assert_not_called()
            service.assert_not_called()

    def test_service_exception_returns_json_and_correlated_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            def run_session(**kwargs):
                return logs.start_logging(directory, **kwargs)
            with (patch.object(diagnostics, "start_logging", side_effect=run_session),
                  patch.object(diagnostics.RuntimeDiagnostics, "run", side_effect=OSError("provider unavailable"))):
                code, payload = self.invoke(["inventory"])
            self.assertEqual(code, 1)
            self.assertEqual(payload["risk"], "READ_ONLY")
            self.assertEqual(payload["error"]["type"], "OSError")
            rows = [json.loads(line) for line in Path(payload["logs"]["events"]).read_text().splitlines()]
            failed = [r for r in rows if r["event_type"] == "operation_failed"]
            self.assertTrue(any(r["operation_id"] == payload["operation_id"]
                                and r["session_id"] == payload["session_id"]
                                and "Traceback" in r["traceback"] and "provider unavailable" in r["traceback"]
                                for r in failed))

    def test_module_cli_new_process_reports_valid_json_and_preserves_documents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Documents" / "USBArrayManager"
            root.mkdir(parents=True)
            original = b'{"schema_version":1, "results":{}}'
            (root / "benchmark_results.json").write_bytes(original)
            env = dict(os.environ, USERPROFILE=directory, HOME=directory, PYTHONIOENCODING="utf-8")
            proc = subprocess.run([sys.executable, "-m", "usb_array_manager.diagnostics", "state"],
                                  env=env, capture_output=True, timeout=30, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["app_version"], __version__)
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["command"], "state")
            self.assertEqual(payload["risk"], "READ_ONLY")
            self.assertIsInstance(payload["data"], dict)
            self.assertIsNone(payload["error"])
            self.assertIsNone(payload["logs"]["error"])
            self.assertEqual((root / "benchmark_results.json").read_bytes(), original)
            self.assertEqual({p.name for p in root.iterdir()}, {"benchmark_results.json", "logs"})
            for key in ("text", "events"):
                self.assertTrue(Path(payload["logs"][key]).is_relative_to(root / "logs"))
                self.assertTrue(Path(payload["logs"][key]).is_file())
            rows = [json.loads(line) for line in Path(payload["logs"]["events"]).read_bytes().splitlines()]
            result, = (r for r in rows if r["event_type"] == "diagnostic_result")
            self.assertEqual(result["result"], payload["data"])
            self.assertEqual(result["operation_id"], payload["operation_id"])


if __name__ == "__main__":
    unittest.main()
