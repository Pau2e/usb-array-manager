"""Both new-array layouts use mocked Windows objects; no real storage commands."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import test_storage_deployment_windows as native_tests
from test_deployment_attachment_staging import staging_fixture
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.production_windows import ps_quote
from usb_array_manager.services.storage_deployment_windows import COMMON, MUTATION, WindowsDeploymentRunner


PROFILES = (
    dict(resiliency='Mirror', copies=2, columns=2, provisioning='Fixed'),
    dict(resiliency='Simple', copies=1, columns=4, provisioning='Fixed'),
)


class StorageLayoutWindowsTests(unittest.TestCase):
    def run_ps(self, script):
        return native_tests.DeploymentWindowsTests().run_powershell(script)

    def payload(self, geometry, *, size=8 * 1024**3):
        plan = dict(
            geometry=geometry, members={
                str(s): dict(logical_bytes=26 * 1024**3, virtual_identity=dict(
                    physical_unique_id=f'member-{s}', physical_object_id=f'object-{s}'))
                for s in range(1, 5)
            },
            size=size, mirror_name=('USBStripe-' if geometry.get('resiliency') == 'Simple' else 'USBMirror-') + 'test',
            label='USBArray', other_pools=[], subsystem_id='subsystem',
        )
        state = dict(
            identities=dict(pool_id='pool', mirror_id='mirror', disk_id='disk', partition_id='part', volume_id='volume'),
            member_proof={s: m['virtual_identity'] for s, m in plan['members'].items()},
        )
        runner = object.__new__(WindowsDeploymentRunner)
        return plan, state, runner._payload(plan, state)

    def creation(self, geometry, *, size=None, divisor=2 * 1024**3):
        mode = geometry.get('resiliency') if isinstance(geometry, dict) else None
        maximum = (96 if mode == 'Simple' else 48) * 1024**3
        requested = maximum if size is None else size
        plan = dict(geometry=geometry, size=requested, mirror_name='USBStripe-test' if mode == 'Simple' else 'USBMirror-test')
        mocks = r"""
$script:created=0; $script:parameters=$null; $script:queried=$null; $script:memberReads=0
function Members {param($plan) $script:memberReads++; @(1,2,3,4)}
function AssertOtherPools {param($plan,$excluded)}
function ResolvePool {param($plan,$ids) [pscustomobject]@{UniqueId='pool'}}
function Get-VirtualDisk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {}}
function Get-VirtualDiskSupportedSize {
    param([Parameter(ValueFromPipeline=$true)]$InputObject,$ResiliencySettingName)
    process {
        $script:queried=$ResiliencySettingName
        [pscustomobject]@{VirtualDiskSizeMin=2147483648; VirtualDiskSizeMax=__MAXIMUM__; VirtualDiskSizeDivisor=__DIVISOR__}
    }
}
function New-VirtualDisk {
    param([Parameter(ValueFromPipeline=$true)]$InputObject,$FriendlyName,$ResiliencySettingName,
          $NumberOfDataCopies,$NumberOfColumns,$ProvisioningType,$WriteCacheSize,$Size)
    process {
        $script:created++
        $script:parameters=@{resiliency=$ResiliencySettingName; columns=$NumberOfColumns;
            copies=$NumberOfDataCopies; copiesSpecified=$PSBoundParameters.ContainsKey('NumberOfDataCopies');
            provisioning=$ProvisioningType; cache=$WriteCacheSize; size=$Size; name=$FriendlyName}
        [pscustomobject]@{UniqueId='new-owned-virtual-disk'}
    }
}
function New-StoragePool {throw 'Unexpected pool creation'}
function Initialize-Disk {throw 'Unexpected disk initialization'}
function New-Partition {throw 'Unexpected partition creation'}
function Format-Volume {throw 'Unexpected format'}
"""
        script = COMMON + mocks.replace('__MAXIMUM__', str(maximum)).replace('__DIVISOR__', str(divisor))
        script += '\n$plan=ConvertFrom-Json ' + ps_quote(json.dumps(plan))
        script += "\n$ids=@{pool_id='pool'}; $stage='MIRROR_CREATED'; $failure=$null; $result=$null\n"
        script += 'try {$result=(& {\n' + MUTATION + '\n} | ConvertFrom-Json)} catch {$failure=$_.Exception.Message}\n'
        script += 'ConvertTo-Json -Depth 10 @{created=$script:created; parameters=$script:parameters; queried=$script:queried; memberReads=$script:memberReads; size=$plan.size; failure=$failure; result=$result} -Compress'
        return self.run_ps(script)

    def format_result(self, geometry, *, actual=None):
        actual = geometry if actual is None else actual
        plan, state, payload = self.payload(geometry)
        mocks = r"""
$physical=@(1..4 | ForEach-Object {[pscustomobject]@{
    UniqueId="member-$_"; ObjectId="object-$_"; BusType='File Backed Virtual'
    Size=27917287424; HealthStatus='Healthy'; OperationalStatus=@('OK')
}})
$pool=[pscustomobject]@{UniqueId='pool'; IsPrimordial=$false; IsReadOnly=$false; HealthStatus='Healthy'; OperationalStatus=@('OK')}
$sub=[pscustomobject]@{UniqueId='subsystem'}
$actual=ConvertFrom-Json __ACTUAL__
$mirror=[pscustomobject]@{
    UniqueId='mirror'; ResiliencySettingName=$actual.resiliency; NumberOfDataCopies=$actual.copies
    NumberOfColumns=$actual.columns; ProvisioningType=$actual.provisioning; Size=8589934592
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
function New-VirtualDisk {throw 'Unexpected virtual disk write'}
function Initialize-Disk {throw 'Unexpected initialization'}
function New-Partition {throw 'Unexpected partition write'}
"""
        script = COMMON + payload + mocks.replace('__ACTUAL__', ps_quote(json.dumps(actual)))
        script += "\n$stage='FORMAT_COMPLETED'; $failure=$null\n"
        script += 'try {$null=& {\n' + MUTATION + '\n}} catch {$failure=$_.Exception.Message}\n'
        script += 'ConvertTo-Json @{formatted=$script:formatted; failure=$failure} -Compress'
        return self.run_ps(script)

    def test_profiles_create_only_the_authorized_new_virtual_disk(self):
        for geometry in PROFILES:
            with self.subTest(mode=geometry['resiliency']):
                result = self.creation(geometry)
                self.assertIsNone(result['failure'], result)
                self.assertEqual(result['created'], 1)
                self.assertEqual(result['queried'], geometry['resiliency'])
                parameters = result['parameters']
                self.assertEqual(parameters['resiliency'], geometry['resiliency'])
                self.assertEqual(parameters['columns'], geometry['columns'])
                self.assertEqual(parameters['provisioning'], 'Fixed')
                self.assertEqual(parameters['cache'], 0)
                self.assertEqual(parameters['size'], result['size'])
                self.assertEqual(parameters['copiesSpecified'], geometry['resiliency'] == 'Mirror')
                self.assertEqual(parameters['copies'], 2 if geometry['resiliency'] == 'Mirror' else None)
                self.assertEqual(result['result'], dict(mirror_id='new-owned-virtual-disk'))

    def test_provider_limits_block_creation_without_resizing_or_changing_profile(self):
        for geometry in PROFILES:
            maximum = (96 if geometry['resiliency'] == 'Simple' else 48) * 1024**3
            for size, divisor in ((maximum + 2 * 1024**3, 2 * 1024**3), (maximum - 1024**3, 2 * 1024**3), (maximum, 0)):
                with self.subTest(geometry=geometry, size=size, divisor=divisor):
                    result = self.creation(geometry, size=size, divisor=divisor)
                    self.assertEqual(result['created'], 0)
                    self.assertEqual(result['size'], size)
                    self.assertEqual(result['queried'], geometry['resiliency'])
                    self.assertIn('capacity', result['failure'].lower())

    def test_malformed_or_unknown_geometry_blocks_before_native_member_reads(self):
        bad = [None, {}, dict(PROFILES[1], resiliency='Parity'), dict(PROFILES[1], copies=True),
               dict(PROFILES[1], copies=1.0), dict(PROFILES[1], columns='4'),
               dict(PROFILES[1], provisioning='Thin'), dict(PROFILES[1], columns=2),
               dict(PROFILES[0], copies=1), dict(PROFILES[0], extra='unknown')]
        for geometry in bad:
            with self.subTest(geometry=geometry):
                result = self.creation(geometry)
                self.assertEqual(result['created'], 0)
                self.assertEqual(result['memberReads'], 0)
                self.assertIsNone(result['queried'])
                self.assertIn('geometry', result['failure'].lower())

    def test_actual_geometry_is_revalidated_before_format_for_each_profile(self):
        for geometry in PROFILES:
            with self.subTest(mode=geometry['resiliency']):
                result = self.format_result(geometry)
                self.assertTrue(result['formatted'], result)
                self.assertIsNone(result['failure'])
                wrong = dict(geometry, columns=1)
                result = self.format_result(geometry, actual=wrong)
                self.assertFalse(result['formatted'])
                self.assertIn('geometry', result['failure'])
                other = PROFILES[0] if geometry['resiliency'] == 'Simple' else PROFILES[1]
                result = self.format_result(geometry, actual=other)
                self.assertFalse(result['formatted'])

    def test_simple_must_query_exactly_one_actual_copy_before_formatting(self):
        for copies in (0, 2, True, 1.0, '1'):
            with self.subTest(copies=copies):
                result = self.format_result(PROFILES[1], actual=dict(PROFILES[1], copies=copies))
                self.assertFalse(result['formatted'])
                self.assertIn('geometry', result['failure'])

    def test_python_adapter_rejects_unknown_profile_before_query_dispatch(self):
        runner = object.__new__(WindowsDeploymentRunner)
        runner._query = Mock()
        for geometry in ({}, dict(PROFILES[1], copies=True), dict(PROFILES[0], columns=4)):
            plan, state, _ = self.payload(geometry)
            for function, args in ((runner.mutate, ('MIRROR_CREATED', plan, state)), (runner.snapshot, (plan, state))):
                with self.subTest(geometry=geometry, function=function.__name__), self.assertRaises(ValueError):
                    function(*args)
        runner._query.assert_not_called()

    def test_recovery_pool_checks_the_authorized_profile_and_exact_members(self):
        for geometry in PROFILES:
            with self.subTest(mode=geometry['resiliency']):
                plan, state, proof, observation = staging_fixture(1)
                backend = plan['backend_plan']
                backend.update(geometry=geometry, size=48 * 1024**3)
                state['identities']['mirror_id'] = 'owned-existing-virtual-disk'
                observation['virtual_ids'] = ['owned-existing-virtual-disk']
                observed = dict(id='owned-existing-virtual-disk', size=backend['size'], **geometry)
                runner = object.__new__(WindowsDeploymentRunner)
                runner.staging_pool = Mock(return_value=observation)
                runner.recovery_mirrors = Mock(return_value=[observed])
                runner.validate_recovery_pool(backend, state, proof)
                for change in (dict(copies=0), dict(columns=1), dict(resiliency='Parity'),
                               dict(provisioning='Thin'), dict(size=1), dict(copies=True)):
                    with patch.object(runner, 'recovery_mirrors', return_value=[dict(observed, **change)]), self.assertRaises(ProductionError):
                        runner.validate_recovery_pool(backend, state, proof)
                foreign = copy.deepcopy(observation)
                foreign['members'][1]['id'] = 'foreign-member'
                runner.staging_pool.return_value = foreign
                with self.assertRaises(ProductionError):
                    runner.validate_recovery_pool(backend, state, proof)

    def test_updated_scripts_parse_without_executing_storage_commands(self):
        script = COMMON + '\n' + MUTATION
        errors = self.run_ps(
            '$tokens=$null; $errors=$null\n'
            '[void][Management.Automation.Language.Parser]::ParseInput('
            + ps_quote(script) + ',[ref]$tokens,[ref]$errors)\n'
            'ConvertTo-Json -InputObject @($errors | ForEach-Object {$_.Message}) -Compress'
        )
        self.assertEqual(errors, [])
        for forbidden in ('Remove-StoragePool', 'Remove-VirtualDisk', 'Repair-VirtualDisk', 'Resize-VirtualDisk'):
            self.assertNotIn(forbidden, script)
