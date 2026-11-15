"""Opening read-only must never silently become log recovery on real storage."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from usb_array_manager.services.application_logging import start_logging, operation_context
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.production_windows import WindowsProductionRunner, StorageType
from usb_array_manager.services.runtime_diagnostics import RuntimeDiagnostics

PATH = r"\\?\Volume{12345678-1234-1234-1234-123456789012}\USBArrayManager\slot1.vhdx"
READER = "usb_array_manager.services.vhdx_header_diagnostics.inspect_vhdx_headers"


class NativeOpenDiagnosticTests(unittest.TestCase):
    def runner(self, error=5):
        r = object.__new__(WindowsProductionRunner)
        r.virtual = Mock()
        r.virtual.OpenVirtualDisk.return_value = error
        r.storage_type = StorageType()
        return r

    def test_pending_log_observation_is_durable_and_never_retries_writable(self):
        with tempfile.TemporaryDirectory() as folder:
            session = start_logging(folder, install_hooks=False)
            self.addCleanup(session.close)
            r = self.runner()
            evidence = dict(status="NONZERO_LOG_GUID", ownership_proven=False, full_integrity_proven=False)
            with operation_context("test.readonly_review") as identifier, patch(READER, return_value=evidence) as read:
                with self.assertRaisesRegex(ProductionError, "log recovery may be required"):
                    r._open_image(PATH, info_only=True)
            read.assert_called_once_with(Path(PATH))
            r.virtual.OpenVirtualDisk.assert_called_once()
            args = r.virtual.OpenVirtualDisk.call_args.args
            self.assertEqual(args[2:4], (0, 0))
            self.assertTrue(args[4]._obj.v2.info_only)
            self.assertTrue(args[4]._obj.v2.read_only)
            r.virtual.AttachVirtualDisk.assert_not_called()
            r.virtual.CreateVirtualDisk.assert_not_called()
            records = [json.loads(line) for p in Path(folder).glob("*.jsonl") for line in p.read_text().splitlines()]
            event, = [e for e in records if e["event_type"] == "unexpected_device_state"]
            self.assertEqual(event["operation_id"], identifier)
            self.assertEqual(event["details"]["headers"], evidence)
            session.close()

    def test_clean_unknown_or_unavailable_header_does_not_mislabel_access_denied(self):
        for status in ("NO_LOG_INDICATOR", "UNTRUSTED_HEADER", "UNAVAILABLE"):
            with self.subTest(status=status), patch(READER, return_value=dict(status=status)):
                r = self.runner()
                with self.assertRaisesRegex(ProductionError, "Windows error 5") as error:
                    r._open_image(PATH, info_only=True)
                self.assertNotIn("log recovery may be required", str(error.exception))
                r.virtual.OpenVirtualDisk.assert_called_once()

    def test_mutation_open_error_and_other_native_errors_have_no_diagnostic_retry(self):
        for error, info_only in ((5, False), (32, True), (87, True)):
            with self.subTest(error=error, info_only=info_only), patch(READER) as read:
                r = self.runner(error)
                with self.assertRaisesRegex(ProductionError, f"Windows error {error}"):
                    r._open_image(PATH, info_only=info_only)
                read.assert_not_called()
                r.virtual.OpenVirtualDisk.assert_called_once()

    def test_successful_readonly_open_remains_a_single_native_call(self):
        r = self.runner(0)
        def opened(*args):
            args[-1]._obj.value = 42
            return 0
        r.virtual.OpenVirtualDisk.side_effect = opened
        with patch(READER) as read:
            self.assertEqual(r._open_image(PATH, info_only=True).value, 42)
            read.assert_not_called()
        r.virtual.OpenVirtualDisk.assert_called_once()

    def test_temporary_probe_reader_keeps_native_error_without_production_path_restriction(self):
        r = self.runner()
        path = Path(tempfile.gettempdir()) / "disposable-probe.vhdx"
        with patch(READER, return_value=dict(status="UNAVAILABLE")) as read:
            with self.assertRaisesRegex(ProductionError, "Windows error 5"):
                r._open_image(path, info_only=True)
        read.assert_called_once_with(path)
        r.virtual.OpenVirtualDisk.assert_called_once()


class HeaderCommandTests(unittest.TestCase):
    def test_cli_reuses_production_header_service_without_inventory_native_open_or_state_write(self):
        with tempfile.TemporaryDirectory() as folder:
            app = RuntimeDiagnostics(Path(folder))
            members = {str(i): dict(slot=i, path=PATH.replace("slot1", f"slot{i}")) for i in range(1, 5)}
            app.deployment.store.load = Mock(return_value=dict(deployment=dict(authorized=dict(members=members))))
            with patch(READER, return_value=dict(status="NONZERO_LOG_GUID")) as read, \
                 patch.object(app.deployment, "inspect_headers", wraps=app.deployment.inspect_headers) as service, \
                 patch("usb_array_manager.services.runtime_diagnostics.detect_usb_storage_devices") as inventory, \
                 patch.object(WindowsProductionRunner, "_open_image", side_effect=AssertionError("Native image open forbidden")):
                result = app.run("vhdx-headers")
            service.assert_called_once_with()
            self.assertEqual(read.call_count, 4)
            inventory.assert_not_called()
            self.assertFalse(result["ownership_proven"])
            self.assertFalse(result["full_integrity_proven"])
            self.assertFalse(result["storage_mutation_authorized"])
            self.assertEqual(len(result["members"]), 4)
            self.assertEqual(list(Path(folder).iterdir()), [])
            json.dumps(result, allow_nan=False)

    def test_header_command_rejects_nonproduction_paths_and_inconsistent_slots(self):
        with tempfile.TemporaryDirectory() as folder:
            app = RuntimeDiagnostics(Path(folder))
            for invalid in (dict(slot=1, path=r"C:\Windows\unrelated.vhdx"), dict(slot=4, path=PATH)):
                members = {str(i): dict(slot=i, path=PATH.replace("slot1", f"slot{i}")) for i in range(1, 5)}
                members["1"] = invalid
                app.deployment.store.load = Mock(return_value=dict(deployment=dict(authorized=dict(members=members))))
                with patch(READER) as read, self.assertRaises(ProductionError):
                    app.run("vhdx-headers")
                read.assert_not_called()
