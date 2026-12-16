import ctypes as C
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import test_production_windows as production_windows
import test_vhdx_identity_namespace as identity_namespace
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.production_windows import AttachParameters, ps_quote
from usb_array_manager.services.storage_deployment_windows import (
    COMMON, MUTATION, WindowsDeploymentRunner,
)
from usb_array_manager.services.vhdx_probe import ELIGIBILITY_PROBE_BYTES


class DeploymentWindowsTests(unittest.TestCase):
    def owned_runner(self):
        fixture = identity_namespace.VhdxIdentityNamespaceTests()
        fixture.setUp()
        runner = object.__new__(WindowsDeploymentRunner)
        runner.__dict__.update(fixture.runner.__dict__)
        runner.handles = {production_windows.PATH: fixture.handle}
        runner.files = {}
        key = dict(volume_serial=12, file_index=34, created=56)
        runner._file_handle = Mock(return_value=(123, key))
        member = dict(
            path=production_windows.PATH, logical_bytes=8192 * 1024**2,
            ownership=dict(file_key=key, image_id=fixture.stable),
        )
        return fixture, runner, member

    def test_deployment_accepts_write_identifier_change_with_exact_stable_ownership(self):
        fixture, runner, member = self.owned_runner()
        self.assertNotEqual(fixture.stable, fixture.written)
        runner.assert_owned(member)
        fixture.info_ids[2] = "11111111-2222-4333-8444-555555555555"
        runner.assert_owned(member)
        self.assertNotIn(2, [call.args[1] for call in runner._info.call_args_list])

    def test_deployment_rejects_changed_stable_id_file_key_or_size(self):
        for change in ("stable_id", "file_key", "size"):
            fixture, runner, member = self.owned_runner()
            if change == "stable_id":
                fixture.info_ids[14] = fixture.written
            elif change == "file_key":
                runner._file_handle.return_value = (123, dict(volume_serial=12, file_index=99, created=56))
            else:
                member["logical_bytes"] += 1024**3
            with self.subTest(change=change), self.assertRaises(ProductionError):
                runner.assert_owned(member)

    def test_deployment_missing_stable_id_never_falls_back(self):
        fixture, runner, member = self.owned_runner()
        original = runner._info.side_effect
        def missing(handle, version):
            if version == 14:
                raise OSError("Stable identity unavailable")
            return original(handle, version)
        runner._info.side_effect = missing
        with self.assertRaises(OSError):
            runner.assert_owned(member)
        self.assertNotIn(2, [call.args[1] for call in runner._info.call_args_list])

    def test_only_owned_new_attachment_may_refresh_transient_object_address(self):
        fixture, runner, member = self.owned_runner()
        member.update(slot=1, virtual_identity=dict(physical_unique_id="owned-storage-id"))
        runner.owned_attachments = {member["path"]}
        runner.handles = {member["path"]: fixture.handle}
        runner._open_image.side_effect = None
        runner._open_image.return_value = fixture.handle
        def physical_path(handle, size, buffer):
            buffer.value = r"\\.\PhysicalDrive8"
            return 0
        runner.virtual = SimpleNamespace(GetVirtualDiskPhysicalPath=Mock(side_effect=physical_path))
        row = dict(id="owned-storage-id", object_id="new-object", device_id="8",
                   bus="File Backed Virtual", health="Healthy", size=member["logical_bytes"], can_pool=False)
        runner._query = Mock(return_value=[row])
        old = dict(physical_unique_id="owned-storage-id", physical_object_id="old-object", image_id=fixture.stable)
        with self.assertRaises(ProductionError):
            runner.prove_images({"1": member}, {"1": old})
        refreshed = runner.capture_attachment(member, old)
        self.assertEqual(refreshed["physical_unique_id"], old["physical_unique_id"])
        self.assertEqual(refreshed["image_id"], old["image_id"])
        self.assertEqual(refreshed["physical_object_id"], "new-object")
        self.assertFalse(refreshed["can_pool"])
        member["virtual_identity"]["physical_unique_id"] = "foreign-id"
        with self.assertRaises(ProductionError):
            runner.capture_attachment(member, old)
        runner.owned_attachments.clear()
        with self.assertRaises(ProductionError):
            runner.capture_attachment(member, old)

    def run_powershell(self, script):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.ps1"
            path.write_text(script, encoding="utf-8-sig")
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
                capture_output=True, timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return json.loads(result.stdout.decode("utf-8-sig"))

    def test_scripts_parse_without_executing_storage_commands(self):
        runner = object.__new__(WindowsDeploymentRunner)
        runner._query = Mock()
        runner.recovery_snapshot({}, dict(identities={}))
        recovery = runner._query.call_args.args[0]
        for script in (COMMON + "\n" + MUTATION, recovery):
            errors = self.run_powershell(
                "$tokens=$null; $errors=$null\n"
                "[void][Management.Automation.Language.Parser]::ParseInput("
                + ps_quote(script)
                + ",[ref]$tokens,[ref]$errors)\n"
                "ConvertTo-Json -InputObject @($errors | ForEach-Object {$_.Message}) -Compress"
            )
            self.assertEqual(errors, [])

    def test_provider_size_bounds_block_dispatch_without_resizing(self):
        mocks = r"""
$script:wrote=$false
function Members {param($plan) @(1,2,3,4)}
function AssertOtherPools {param($plan,$excluded)}
function ResolvePool {param($plan,$ids) [pscustomobject]@{UniqueId='owned-pool'}}
function Get-VirtualDisk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {}}
function Get-VirtualDiskSupportedSize {
    param([Parameter(ValueFromPipeline=$true)]$InputObject,$ResiliencySettingName)
    process { [pscustomobject]@{VirtualDiskSizeMin=2147483648;VirtualDiskSizeMax=51539607552;VirtualDiskSizeDivisor=__DIVISOR__} }
}
function New-VirtualDisk {
    param([Parameter(ValueFromPipeline=$true)]$InputObject,$FriendlyName,$ResiliencySettingName,
          $NumberOfDataCopies,$NumberOfColumns,$ProvisioningType,$WriteCacheSize,$Size)
    process {$script:wrote=$true; [pscustomobject]@{UniqueId='new-mirror'}}
}
"""
        for size, divisor, expected in ((50, 2147483648, False), (48, 2147483648, True),
                                        (47, 2147483648, False), (48, 0, False)):
            with self.subTest(size=size, divisor=divisor):
                script = COMMON + mocks.replace("__DIVISOR__", str(divisor))
                script += "\n$plan=@{size=" + str(size * 1024**3) + ";mirror_name='reviewed';geometry=@{resiliency='Mirror';copies=2;columns=2;provisioning='Fixed'}};$ids=@{pool_id='owned-pool'};$stage='MIRROR_CREATED';$failure=$null\n"
                script += "try {$null=& {\n" + MUTATION + "\n}} catch {$failure=[string]$_}\n"
                script += "ConvertTo-Json @{wrote=$script:wrote;size=$plan.size;failure=$failure} -Compress"
                result = self.run_powershell(script)
                self.assertEqual(result["wrote"], expected)
                self.assertEqual(result["size"], size * 1024**3)
                if not expected:
                    self.assertIn("capacity", result["failure"].lower())

    def test_permanent_attach_is_explicit_and_probe_size_is_unchanged(self):
        # Existing native runner construction is mocked, including every OS API.
        fixture = production_windows.NativeProductionAdapterTests()
        runner = fixture.runner()
        runner.assert_owned = Mock()
        runner.is_attached = Mock(return_value=False)
        runner._open_image = Mock(return_value=123)
        runner._physical_path = Mock(return_value=r"\\.\PhysicalDrive8")
        runner.virtual.AttachVirtualDisk.return_value = 0
        runner.attach(dict(path=production_windows.PATH), permanent=True)
        args = runner.virtual.AttachVirtualDisk.call_args.args
        self.assertEqual(args[2], 6)
        self.assertEqual(C.cast(args[4], C.POINTER(AttachParameters)).contents.version, 1)
        runner.close()
        runner.virtual.DetachVirtualDisk.assert_not_called()
        self.assertEqual(ELIGIBILITY_PROBE_BYTES, 8192 * 1024**2)

    def test_native_adapter_rechecks_geometry_before_format_dispatch(self):
        size = 8 * 1024**3
        members = {
            str(s): dict(logical_bytes=10 * 1024**3,
                         virtual_identity=dict(physical_unique_id=f"member-{s}", physical_object_id=f"object-{s}"))
            for s in range(1, 5)
        }
        plan = dict(members=members, size=size, label="USBArray",
                    other_pools=[], subsystem_id="subsystem",
                    geometry=dict(resiliency='Mirror', copies=2, columns=2, provisioning='Fixed'))
        state = dict(
            identities=dict(pool_id="pool", mirror_id="mirror", disk_id="disk",
                            partition_id="part", volume_id="volume"),
            member_proof={s: m["virtual_identity"] for s, m in members.items()},
        )
        runner = object.__new__(WindowsDeploymentRunner)
        payload = runner._payload(plan, state)
        mocks = r"""
$physical=@(1..4 | ForEach-Object {[pscustomobject]@{
    UniqueId="member-$_"; ObjectId="object-$_"; BusType='File Backed Virtual'
    Size=10737418240; HealthStatus='Healthy'; OperationalStatus=@('OK')
}})
$pool=[pscustomobject]@{UniqueId='pool'; IsPrimordial=$false; IsReadOnly=$false; HealthStatus='Healthy'; OperationalStatus=@('OK')}
$sub=[pscustomobject]@{UniqueId='subsystem'}
$mirror=[pscustomobject]@{
    UniqueId='mirror'; ResiliencySettingName='Mirror'; NumberOfDataCopies=2
    NumberOfColumns=__COLUMNS__; ProvisioningType='Fixed'; Size=8589934592
    HealthStatus='Healthy'; OperationalStatus=@('OK')
}
$disk=[pscustomobject]@{
    UniqueId='disk'; IsSystem=$false; IsBoot=$false; IsOffline=$false
    IsReadOnly=$false; BusType='Spaces'; HealthStatus='Healthy'
    Size=8589934592; PartitionStyle='GPT'
}
$part=[pscustomobject]@{
    Guid='part'; GptType='{EBD0A0A2-B9E5-4433-87C0-68B6B72699C7}'
    IsSystem=$false; IsBoot=$false; Size=8556380160
}
$vol=[pscustomobject]@{UniqueId='volume'; FileSystem='RAW'}
$script:formatted=$false
function Get-PhysicalDisk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$physical}}
function Get-StoragePool {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$pool}}
function Get-StorageSubSystem {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$sub}}
function Get-VirtualDisk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$mirror}}
function Get-Disk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$disk}}
function Get-Partition {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$part}}
function Get-Volume {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$vol}}
function Format-Volume {
    param([Parameter(ValueFromPipeline=$true)]$InputObject,$FileSystem,$NewFileSystemLabel,$Confirm)
    process {$script:formatted=$true}
}
function New-StoragePool {throw 'Unexpected pool write'}
function New-VirtualDisk {throw 'Unexpected mirror write'}
function Initialize-Disk {throw 'Unexpected initialization'}
function New-Partition {throw 'Unexpected partition write'}
"""
        for columns, read_only, formatted in ((1, False, False), (2, False, True), (2, None, False)):
            mock_script = mocks.replace("__COLUMNS__", str(columns))
            if read_only is None:
                mock_script = mock_script.replace(
                    "IsReadOnly=$false; HealthStatus='Healthy';",
                    "IsReadOnly=$null; HealthStatus='Healthy';",
                )
            script = (
                COMMON + payload + mock_script
                + "\n$stage='FORMAT_COMPLETED'\n$errorText=$null\ntry {\n"
                + "$null=& {\n" + MUTATION + "\n}\n"
                + "} catch {$errorText=$_.Exception.Message}\n"
                + "ConvertTo-Json -InputObject @{formatted=$script:formatted; error=$errorText} -Compress"
            )
            with self.subTest(columns=columns, read_only=read_only):
                result = self.run_powershell(script)
                self.assertEqual(result["formatted"], formatted, result)
                self.assertEqual(result["error"] is None, formatted, result)
