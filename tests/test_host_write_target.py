import base64
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_batch_operations as batch_fixtures
from PySide6.QtWidgets import QMessageBox
from test_batch_operations import benchmark, device
from test_vhdx_probe import FakeRunner

from usb_array_manager.models.storage_device import HostVolume
from usb_array_manager.services.benchmark import BenchmarkSafetyError
from usb_array_manager.services.host_write_target import (
    HostWriteTarget,
    volume_link_script,
)
from usb_array_manager.services.vhdx_probe import (
    DiskPartVhdxRunner,
    VhdxProbeSettings,
    _benchmark_comparison,
    probe_vhdx_backend,
)
from usb_array_manager.services.vhdx_together import validate_vhdxs_together

GUID = "\\\\?\\Volume{12345678-1234-1234-1234-123456789012}\\"
OTHER_GUID = "\\\\?\\Volume{12345678-1234-1234-1234-123456789013}\\"


def authorized(slot=1):
    d = device(slot)
    return replace(
        d,
        host_volumes=(
            HostVolume(
                GUID if slot == 1 else OTHER_GUID,
                d.drive_letters[0],
                "NTFS",
                d.capacity_bytes,
                20 * 1024**3,
                False,
                False,
            ),
        ),
    )


class HostIdentityTests(unittest.TestCase):
    def check(self, current, expected=None):
        target = HostWriteTarget(expected or authorized())
        with (
            patch(
                "usb_array_manager.services.host_write_target.detect_usb_storage_devices",
                return_value=current,
            ),
            patch(
                "usb_array_manager.services.host_write_target._assert_volume_link"
            ) as link,
        ):
            target.revalidate()
            link.assert_called_once_with(current[0], GUID)
        return target

    def test_exact_target_uses_volume_guid(self):
        self.assertEqual(self.check([authorized()]).root, Path(GUID))

    def test_disk_number_and_letter_changes_do_not_change_authorization(self):
        d = authorized()
        current = replace(
            d,
            disk_number=97,
            device_path=r"\\.\PHYSICALDRIVE97",
            drive_letters=("Z:",),
            host_volumes=(replace(d.host_volumes[0], drive_letter="Z:"),),
        )
        self.assertEqual(self.check([current]).root, Path(GUID))

    def test_stale_wrong_or_missing_physical_identity_fails_closed(self):
        d = authorized()
        for current in (
            [],
            [replace(d, pnp_device_id="USBSTOR\\OTHER")],
            [replace(d, storage_unique_id=None)],
            [replace(d, serial_number="OTHER")],
            [d, d],
        ):
            with self.subTest(current=current), self.assertRaises(BenchmarkSafetyError):
                self.check(current)

    def test_missing_initial_volume_identity_aborts(self):
        for volumes in (
            (),
            (replace(authorized().host_volumes[0], identity=None),),
            authorized().host_volumes * 2,
        ):
            with self.subTest(volumes=volumes), self.assertRaises(BenchmarkSafetyError):
                HostWriteTarget(replace(authorized(), host_volumes=volumes))

    def test_replaced_disappeared_changed_or_shared_volume_aborts(self):
        d = authorized()
        for current in (
            [replace(d, host_volumes=())],
            [
                replace(
                    d, host_volumes=(replace(d.host_volumes[0], identity=OTHER_GUID),)
                )
            ],
            [
                replace(
                    d, host_volumes=(replace(d.host_volumes[0], filesystem="exFAT"),)
                )
            ],
            [d, replace(authorized(2), host_volumes=d.host_volumes)],
        ):
            with self.subTest(current=current), self.assertRaises(BenchmarkSafetyError):
                self.check(current)

    def test_query_failure_or_unproven_live_link_aborts(self):
        target = HostWriteTarget(authorized())
        for error in (
            OSError("provider unavailable"),
            BenchmarkSafetyError("unproven extents"),
        ):
            with (
                patch(
                    "usb_array_manager.services.host_write_target.detect_usb_storage_devices",
                    return_value=[authorized()],
                ),
                patch(
                    "usb_array_manager.services.host_write_target._assert_volume_link",
                    side_effect=error,
                ),
                self.assertRaises(BenchmarkSafetyError),
            ):
                target.revalidate()


class HostVolumeDispatchTests(unittest.TestCase):
    # Execute the real read-only assertion with every Windows query replaced by
    # a function. No live storage cmdlet is called in these regression tests.
    def dispatch(self, mutation=""):
        fixture = r"""
$script:n=5; $script:uid='UNIQUE-1'; $script:pnp='USBSTOR\DEVICE-1'; $script:serial='SERIAL-1'
$script:system=$false; $script:count=1; $script:volume='\\?\Volume{12345678-1234-1234-1234-123456789012}\'
function Get-Volume { param($FilePath,$ErrorAction)
    for($i=0;$i-lt $script:count;$i++){[pscustomobject]@{Path=$script:volume;FileSystem='NTFS';ObjectId='VOLUME-OBJECT'}} }
function Get-Partition { param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {[pscustomobject]@{DiskNumber=$script:n}} }
function Get-Disk { param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {[pscustomobject]@{Number=$script:n;BusType='USB';IsSystem=$script:system;IsBoot=$false;IsReadOnly=$false;IsOffline=$false}} }
function Get-CimInstance { param($ClassName,$ErrorAction)
    [pscustomobject]@{Index=$script:n;PNPDeviceID=$script:pnp;SerialNumber=$script:serial} }
function Get-PhysicalDisk { param($ErrorAction)
    [pscustomobject]@{DeviceId=[string]$script:n;UniqueId=$script:uid} }
"""
        script = (
            fixture
            + mutation
            + "\ntry {\n"
            + volume_link_script(authorized(), GUID)
            + "\n} catch { 'BLOCKED' }"
        )
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                base64.b64encode(script.encode("utf-16-le")).decode("ascii"),
            ],
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.decode("utf-8-sig").strip()

    def test_exact_link_and_renumbering_succeed(self):
        for mutation in ("", "$script:n=97"):
            self.assertEqual(self.dispatch(mutation), "PROVEN")

    def test_wrong_disk_volume_ambiguous_or_protected_link_aborts(self):
        for mutation in (
            "$script:pnp='OTHER'",
            "$script:serial='OTHER'",
            "$script:uid='OTHER'",
            "$script:volume='OTHER'",
            "$script:count=2",
            "$script:system=$true",
        ):
            with self.subTest(mutation=mutation):
                self.assertEqual(self.dispatch(mutation), "BLOCKED")


class HostWriteBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = SimpleNamespace(root=self.root, revalidate=Mock())

    def probe(self, runner):
        with patch(
            "usb_array_manager.services.vhdx_probe.HostWriteTarget",
            return_value=self.target,
        ):
            return probe_vhdx_backend(
                authorized(),
                root=self.root,
                runner=runner,
                elevation_checker=lambda: True,
                settings=VhdxProbeSettings(free_space_reserve_bytes=0),
            )

    def test_probe_rejects_target_changed_after_confirmation_before_any_creation(self):
        runner = Mock()
        self.target.revalidate.side_effect = BenchmarkSafetyError(
            "changed after confirmation"
        )
        result = self.probe(runner)
        runner.create.assert_not_called()
        runner.create_and_attach.assert_not_called()
        runner.attach.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertIn("changed after confirmation", result.explanation)

    def test_probe_rechecks_immediately_before_create(self):
        runner = FakeRunner()
        self.target.revalidate.side_effect = [
            None,
            None,
            BenchmarkSafetyError("changed before create"),
        ]
        result = self.probe(runner)
        self.assertFalse(runner.created)
        self.assertFalse(runner.detached)
        self.assertIsNone(result.leftover_path)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_native_create_and_attach_rechecks_after_slow_inventory(self):
        runner = DiskPartVhdxRunner()
        events = []

        def inventory():
            events.append("inventory")
            return {}

        def guard(_path):
            events.append("proof")
            raise BenchmarkSafetyError("changed during inventory")

        runner.before_host_write = guard
        with (
            patch.object(runner, "_enumerate_disks", side_effect=inventory),
            patch.object(runner, "_run_diskpart") as dispatch,
        ):
            for action in (
                lambda: runner.create_and_attach(
                    self.root / "unused.vhdx", 8192 * 1024**2, prepare_filesystem=False
                ),
                lambda: runner.attach(
                    self.root / "unused.vhdx", prepare_filesystem=False
                ),
            ):
                events.clear()
                with self.assertRaisesRegex(BenchmarkSafetyError, "during inventory"):
                    action()
                self.assertEqual(events, ["inventory", "proof"])
            dispatch.assert_not_called()

    def test_native_create_checks_at_dispatch_without_writing(self):
        runner = DiskPartVhdxRunner()
        runner.before_host_write = Mock(
            side_effect=BenchmarkSafetyError("changed before dispatch")
        )
        with patch.object(runner, "_run_diskpart") as dispatch:
            with self.assertRaises(BenchmarkSafetyError):
                runner.create(self.root / "unused.vhdx", 8192 * 1024**2)
            dispatch.assert_not_called()

    def test_normal_probe_preserves_exact_8192_mib_and_cleanup(self):
        runner = FakeRunner()
        result = self.probe(runner)
        self.assertEqual(runner.created_size, 8192 * 1024**2)
        self.assertTrue(runner.detached)
        self.assertIsNone(result.leftover_path)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.target.revalidate.call_count, 3)

    def test_simultaneous_validation_cannot_bypass_host_proof(self):
        runner = Mock()
        with patch(
            "usb_array_manager.services.vhdx_together.HostWriteTarget",
            return_value=self.target,
        ):
            self.target.revalidate.side_effect = BenchmarkSafetyError("host changed")
            result = validate_vhdxs_together(
                tuple(authorized(i) for i in range(1, 5)),
                runner=runner,
                elevation_checker=lambda: True,
            )
        runner.create.assert_not_called()
        runner.attach.assert_not_called()
        self.assertIn("host changed", result.explanation)

    def test_direct_phase_of_performance_probe_checks_host_before_writing(self):
        writes = []
        guard = Mock(side_effect=BenchmarkSafetyError("USB host changed"))

        def execute(_root, _slot, _letter, **kwargs):
            kwargs["before_write"]()
            writes.append(_root)
            return benchmark()

        with (
            patch(
                "usb_array_manager.services.vhdx_probe.run_benchmark",
                side_effect=execute,
            ) as execute_mock,
            self.assertRaisesRegex(BenchmarkSafetyError, "USB host changed"),
        ):
            _benchmark_comparison(
                authorized(),
                self.root,
                Path("virtual"),
                VhdxProbeSettings().benchmark_settings,
                None,
                lambda: nullcontext(lambda: None),
                guard,
            )
        guard.assert_called_once()
        self.assertEqual(execute_mock.call_count, 1)
        self.assertEqual(writes, [])


class ConfirmationRegressionTests(unittest.TestCase):
    setUp = batch_fixtures.BatchOperationTests.setUp
    tearDown = batch_fixtures.BatchOperationTests.tearDown
    wait_until = batch_fixtures.BatchOperationTests.wait_until
    finish = batch_fixtures.BatchOperationTests.finish

    def test_ui_confirmation_change_aborts_single_probe(self):
        expected = authorized()
        self.window._show_devices([expected])
        live = [expected]

        def confirm():
            live[:] = [replace(expected, storage_unique_id="REPLACEMENT")]
            return QMessageBox.StandardButton.Yes

        with (
            patch(
                "usb_array_manager.services.host_write_target.detect_usb_storage_devices",
                side_effect=lambda: live,
            ),
            patch(
                "usb_array_manager.services.host_write_target._assert_volume_link"
            ) as link,
            patch("usb_array_manager.services.vhdx_probe.DiskPartVhdxRunner") as runner,
            patch(
                "usb_array_manager.services.vhdx_probe.windows_elevation_status",
                return_value=True,
            ),
            patch.object(QMessageBox, "exec", side_effect=confirm),
        ):
            self.window._start_vhdx_probe(1)
            self.finish()
        runner.return_value.create.assert_not_called()
        runner.return_value.create_and_attach.assert_not_called()
        runner.return_value.attach.assert_not_called()
        link.assert_not_called()

    def test_probe_all_keeps_preconfirmation_volume_snapshot(self):
        devices = tuple(authorized(i) for i in range(1, 5))
        self.window._show_devices(list(devices))
        replacement = replace(
            devices[0],
            host_volumes=(replace(devices[0].host_volumes[0], identity=OTHER_GUID),),
        )

        def confirm():
            self.window._show_devices([replacement, *devices[1:]])
            return QMessageBox.StandardButton.Yes

        with (
            patch.object(QMessageBox, "exec", side_effect=confirm),
            patch.object(
                self.window, "_launch_vhdx_thread", return_value=True
            ) as launch,
        ):
            self.window._start_vhdx_batch(performance=False, runs=1)
        self.window._vhdx_batch = None
        self.window._set_storage_controls_busy(False)
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(launch.call_args.args[0].host_volumes, devices[0].host_volumes)

    def test_ui_confirmation_change_aborts_ordinary_benchmark(self):
        expected = authorized()
        live = [expected]

        def confirm():
            live[:] = [replace(expected, pnp_device_id="REPLACEMENT")]
            return QMessageBox.StandardButton.Yes

        with (
            patch("usb_array_manager.ui.main_window.HostWriteTarget", HostWriteTarget),
            patch(
                "usb_array_manager.services.host_write_target.detect_usb_storage_devices",
                side_effect=lambda: live,
            ),
            patch(
                "usb_array_manager.services.host_write_target._assert_volume_link"
            ) as link,
            patch.object(QMessageBox, "exec", side_effect=confirm),
            patch("usb_array_manager.ui.main_window.run_benchmark") as execute,
        ):
            self.window._start_benchmark(expected)
            self.finish()
        execute.assert_not_called()
        link.assert_not_called()

    def test_worker_passes_guid_and_final_write_hook(self):
        expected = authorized()
        live = [expected]
        writes = []

        def execute(root, _slot, _letter, **kwargs):
            self.assertEqual(root, Path(GUID))
            live[:] = [replace(expected, host_volumes=())]
            kwargs["before_write"]()
            writes.append(root)
            return benchmark()

        with (
            patch("usb_array_manager.ui.main_window.HostWriteTarget", HostWriteTarget),
            patch(
                "usb_array_manager.services.host_write_target.detect_usb_storage_devices",
                side_effect=lambda: live,
            ),
            patch("usb_array_manager.services.host_write_target._assert_volume_link"),
            patch(
                "usb_array_manager.ui.main_window.run_benchmark", side_effect=execute
            ),
        ):
            self.window._start_benchmark(expected)
            self.finish()
        self.assertEqual(writes, [])

    def test_batch_keeps_original_volume_authorization(self):
        expected = authorized()
        self.window._show_devices([expected])
        replacement = replace(
            expected,
            host_volumes=(replace(expected.host_volumes[0], identity=OTHER_GUID),),
        )

        def confirm():
            self.window._show_devices([replacement])
            return QMessageBox.StandardButton.Yes

        with (
            patch("usb_array_manager.ui.main_window.HostWriteTarget", HostWriteTarget),
            patch(
                "usb_array_manager.services.host_write_target.detect_usb_storage_devices",
                return_value=[replacement],
            ),
            patch(
                "usb_array_manager.services.host_write_target._assert_volume_link"
            ) as link,
            patch.object(QMessageBox, "exec", side_effect=confirm),
            patch("usb_array_manager.ui.main_window.run_benchmark") as execute,
        ):
            self.window._start_benchmark_batch(1)
            self.finish()
        execute.assert_not_called()
        link.assert_not_called()


if __name__ == "__main__":
    unittest.main()
