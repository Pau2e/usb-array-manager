import copy
import unittest
from unittest.mock import Mock

import test_storage_deployment_windows as windows_tests
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.production_windows import ps_quote
from usb_array_manager.services.recovery_volume_access import (
    ACCESS_HELPERS, LETTER_QUERY, RESTORE_QUERY, access_snapshot, restore_letter,
)
from usb_array_manager.services.storage_deployment_windows import COMMON, WindowsDeploymentRunner, QUIET_JOBS_QUERY

VOLUME = r'\\?\Volume{11111111-2222-4333-8444-555555555555}' + '\\'
PARTITION = '{11111111-2222-4333-8444-555555555555}'


def fixture():
    members = {str(s): dict(logical_bytes=10*1024**3,
                           virtual_identity=dict(physical_unique_id='member-'+str(s))) for s in range(1,5)}
    plan = dict(members=members, size=8*1024**3, label='USBArray', other_pools=[], subsystem_id='subsystem',
                geometry=dict(resiliency='Mirror', copies=2, columns=2, provisioning='Fixed'))
    ids = dict(pool_id='pool', mirror_id='mirror', disk_id='disk', partition_id=PARTITION, volume_id=VOLUME)
    live = dict(pool=dict(id='pool', subsystem_id='subsystem', health='Healthy', operational=['OK'],
                          read_only=False, primordial=False, member_ids=['member-'+str(s) for s in range(1,5)], virtual_ids=['mirror']),
                mirror=dict(id='mirror', resiliency='Mirror', copies=2, columns=2, provisioning='Fixed',
                            size=plan['size'], footprint=2*plan['size'], health='Healthy', operational=['OK'],
                            member_ids=['member-'+str(s) for s in range(1,5)]),
                disk=dict(id='disk', size=plan['size'], bus='Spaces', system=False, boot=False, offline=False,
                          read_only=False, health='Healthy', style='GPT'),
                partitions=[dict(id=PARTITION, type='ebd0a0a2-b9e5-4433-87c0-68b6b72699c7', system=False,
                                 boot=False, size=8556380160)],
                volume=dict(id=VOLUME, partition_id=PARTITION, filesystem='NTFS', health='Healthy', operational=['OK'],
                            label='USBArray', size=8556376064, free=1024**3, letter=''), other_pools=[])
    deployment = dict(identities=ids, observed=copy.deepcopy(live),
                      member_proof={s:dict(physical_unique_id=m['virtual_identity']['physical_unique_id'],
                                           physical_object_id='object-'+s) for s,m in members.items()})
    deployment['observed']['volume']['letter'] = 'M'
    runner = object.__new__(WindowsDeploymentRunner)
    runner.snapshot = Mock(return_value=live)
    runner.no_storage_jobs = Mock(return_value=True)
    runner._query = Mock(return_value=[])
    return runner, plan, deployment, live


class VolumeAccessTests(unittest.TestCase):
    def test_unlettered_snapshot_reuses_live_and_is_readonly(self):
        runner,plan,d,live=fixture()
        result=access_snapshot(runner,plan,d,live=live)
        self.assertEqual((result['preferred_letter'],result['current_letter'],result['target_letter']),('M','','M'))
        self.assertTrue(result['available'])
        runner.snapshot.assert_not_called()
        self.assertEqual(runner._query.call_args.kwargs,{})
        self.assertNotIn('Set-Partition',runner._query.call_args.args[0])

    def test_changed_existing_letter_is_retained_without_assignment_or_free_letter_probe(self):
        runner,plan,d,live=fixture();live['volume']['letter']='Q'
        result=access_snapshot(runner,plan,d)
        self.assertEqual(result['target_letter'],'Q');self.assertTrue(result['available'])
        self.assertFalse(restore_letter(runner,plan,d,'Q')['changed'])
        runner._query.assert_not_called()
        with self.assertRaises(ProductionError):restore_letter(runner,plan,d,'M')

    def test_occupied_missing_or_malformed_preferred_letter_never_dispatches_mutation(self):
        for mode in ('occupied','missing','malformed','unknown'):
            with self.subTest(mode=mode):
                runner,plan,d,live=fixture()
                if mode=='occupied':runner._query.return_value=[dict(kind='partition',id='offline-foreign',address='M:\\')]
                if mode=='missing':d['observed']['volume']['letter']=''
                if mode=='malformed':d['observed']['volume']['letter']='M;bad'
                if mode=='unknown':runner._query.return_value=None
                with self.assertRaises(ProductionError):restore_letter(runner,plan,d,'M')
                self.assertFalse(any(c.kwargs.get('mutation') for c in runner._query.call_args_list))

    def test_foreign_volume_geometry_unhealthy_or_jobs_block_before_native_write(self):
        for mode in ('volume','mirror','member','health','jobs'):
            with self.subTest(mode=mode):
                runner,plan,d,live=fixture()
                if mode=='volume':live['volume']['id']=VOLUME.replace('11111111','99999999')
                if mode=='mirror':live['mirror']['columns']=1
                if mode=='member':live['pool']['member_ids'][0]='foreign'
                if mode=='health':live['volume']['health']='Warning'
                if mode=='jobs':runner.no_storage_jobs.return_value=False
                with self.assertRaises(ProductionError):restore_letter(runner,plan,d,'M')
                self.assertFalse(any(c.kwargs.get('mutation') for c in runner._query.call_args_list))

    def test_assignment_is_one_native_mutation_with_strict_post_verification(self):
        runner,plan,d,live=fixture()
        after=copy.deepcopy(live);after['volume']['letter']='M'
        runner._query.side_effect=[[],dict(changed=True,letter='M',volume_id=VOLUME,snapshot=after)]
        result=restore_letter(runner,plan,d,'M')
        self.assertTrue(result['changed'])
        calls=[c for c in runner._query.call_args_list if c.kwargs.get('mutation')]
        self.assertEqual(len(calls),1)
        self.assertIn(QUIET_JOBS_QUERY,calls[0].args[0])
        self.assertIn('Set-Partition -InputObject $part -NewDriveLetter',calls[0].args[0])
        for forbidden in ('Format-Volume','New-StoragePool','New-VirtualDisk','Initialize-Disk','Repair-'):
            self.assertNotIn(forbidden,calls[0].args[0])

    def test_native_return_or_final_volume_mismatch_cannot_claim_success(self):
        for mode in ('result','id','letter','different_letter','health'):
            with self.subTest(mode=mode):
                runner,plan,d,live=fixture();after=copy.deepcopy(live);after['volume']['letter']='M'
                result=dict(changed=True,letter='M',volume_id=VOLUME,snapshot=after)
                if mode=='result':result['changed']=False
                if mode=='id':result['volume_id']='foreign'
                if mode=='letter':after['volume']['letter']=''
                if mode=='different_letter':after['volume']['letter']='Q'
                if mode=='health':after['mirror']['health']='Warning'
                runner._query.side_effect=[[],result]
                with self.assertRaises(ProductionError):restore_letter(runner,plan,d,'M')


MOCKS = r"""
$physical=@(1..4 | ForEach-Object {[pscustomobject]@{
    UniqueId="member-$_"; ObjectId="object-$_"; BusType='File Backed Virtual'
    Size=10737418240; HealthStatus='Healthy'; OperationalStatus=@('OK')
}})
$pool=[pscustomobject]@{UniqueId='pool'; IsPrimordial=$false; IsReadOnly=$false; HealthStatus='Healthy'; OperationalStatus=@('OK')}
$sub=[pscustomobject]@{UniqueId='subsystem'}
$mirror=[pscustomobject]@{UniqueId='mirror'; ResiliencySettingName='Mirror'; NumberOfDataCopies=2
    NumberOfColumns=2; ProvisioningType='Fixed'; Size=8589934592; FootprintOnPool=17179869184; Interleave=262144
    HealthStatus='Healthy'; OperationalStatus=@('OK')}
$disk=[pscustomobject]@{UniqueId='disk'; IsSystem=$false; IsBoot=$false; IsOffline=$false
    IsReadOnly=$false; BusType='Spaces'; HealthStatus='Healthy'; Size=8589934592; PartitionStyle='GPT'}
$part=[pscustomobject]@{Guid=$ids.partition_id; GptType='{EBD0A0A2-B9E5-4433-87C0-68B6B72699C7}'
    IsSystem=$false; IsBoot=$false; Size=8556380160; DriveLetter=[char]0; AccessPaths=@($ids.volume_id)}
$vol=[pscustomobject]@{UniqueId=$ids.volume_id; FileSystem='NTFS'; FileSystemLabel='USBArray'
    HealthStatus='Healthy'; OperationalStatus=@('OK'); Size=8556376064; SizeRemaining=1073741824; DriveLetter=''}
$script:writes=0; $occupiedVolumes=@(); $occupiedParts=@(); $psdrives=@(); $logical=@(); $dosPaths=@(); $jobs=@()
function Get-PhysicalDisk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$physical}}
function Get-StoragePool {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$pool}}
function Get-StorageSubSystem {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$sub}}
function Get-VirtualDisk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$mirror}}
function Get-Disk {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {$disk}}
function Get-Partition {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {if($null -eq $InputObject){@($part)+@($occupiedParts)}else{$part}}}
function Get-Volume {param([Parameter(ValueFromPipeline=$true)]$InputObject) process {if($null -eq $InputObject){@($vol)+@($occupiedVolumes)}else{$vol}}}
function Get-PSDrive {param($PSProvider) $psdrives}
function Get-CimInstance {param($ClassName) if($ClassName -ne 'Win32_LogicalDisk'){throw 'Unexpected CIM read'}; $logical}
function LogicalDrivePaths {return @($dosPaths)}
function Get-StorageJob {return @($jobs)}
function Set-Partition {[CmdletBinding()]param($InputObject,[char]$NewDriveLetter)
    if($InputObject.Guid -cne $ids.partition_id){throw 'Wrong target partition'}
    $script:writes++; $vol.DriveLetter=[string]$NewDriveLetter; $part.DriveLetter=$NewDriveLetter
}
function Format-Volume {throw 'Forbidden format'}
function New-StoragePool {throw 'Forbidden pool creation'}
function New-VirtualDisk {throw 'Forbidden mirror creation'}
function Remove-Partition {throw 'Forbidden delete'}
"""


class NativeVolumeAccessTests(unittest.TestCase):
    def run_restore(self,change=''):
        runner,plan,d,live=fixture()
        script=COMMON+runner._payload(plan,d)+ACCESS_HELPERS+MOCKS+'\n$letter=\'M\'\n'+change
        script+='\n$errorText=$null; $result=$null\ntry {$raw=& {\n'+RESTORE_QUERY+'\n}; $result=$raw | ConvertFrom-Json}'
        script+=' catch {$errorText=$_.Exception.Message}\nConvertTo-Json -InputObject @{writes=$script:writes; error=$errorText; result=$result} -Depth 14 -Compress'
        return windows_tests.DeploymentWindowsTests().run_powershell(script)

    def test_native_exact_unlettered_array_assigns_only_owned_partition_once(self):
        result=self.run_restore()
        self.assertIsNone(result['error'],result)
        self.assertEqual(result['writes'],1)
        self.assertEqual(result['result']['snapshot']['volume']['id'],VOLUME)
        self.assertEqual(result['result']['snapshot']['volume']['letter'],'M')

    def test_completed_successful_windows_job_uses_unchanged_quiet_gate(self):
        result=self.run_restore("$jobs=@([pscustomobject]@{JobState='Completed';PercentComplete=100;OperationalStatus=@('Completed','OK');ErrorCode=0;ErrorDescription=$null})")
        self.assertEqual(result['writes'],1,result)
        self.assertIsNone(result['error'],result)

    def test_each_occupied_letter_source_stops_before_set(self):
        changes=["$occupiedVolumes=@([pscustomobject]@{UniqueId='foreign';DriveLetter='M'})",
                 "$occupiedParts=@([pscustomobject]@{Guid='foreign';DriveLetter='M';AccessPaths=@()})",
                 "$occupiedParts=@([pscustomobject]@{Guid='foreign';DriveLetter='';AccessPaths=@('M:\\')})",
                 "$psdrives=@([pscustomobject]@{Name='M';Root='M:\\'})",
                 "$logical=@([pscustomobject]@{DeviceID='M:';ProviderName='foreign'})",
                 "$dosPaths=@('M:\\')"]
        for change in changes:
            with self.subTest(change=change):
                result=self.run_restore(change)
                self.assertEqual(result['writes'],0,result)
                self.assertIn('occupied',result['error'])

    def test_native_changed_identity_geometry_jobs_or_existing_letter_blocks_before_set(self):
        for change in ("$physical[0].UniqueId='foreign'", "$mirror.NumberOfColumns=1", "$vol.UniqueId='foreign'",
                       "$disk.IsSystem=$true", "$jobs=@([pscustomobject]@{JobState='Unknown'})", "$vol.DriveLetter='Q'"):
            with self.subTest(change=change):
                result=self.run_restore(change)
                self.assertEqual(result['writes'],0,result)
                self.assertIsNotNone(result['error'])

    def test_scripts_parse_and_readonly_query_contains_no_set(self):
        scripts=[ACCESS_HELPERS+"\n$letter='M'"+LETTER_QUERY,COMMON+ACCESS_HELPERS+RESTORE_QUERY]
        for script in scripts:
            query="$tokens=$null; $errors=$null\n[void][Management.Automation.Language.Parser]::ParseInput("+ps_quote(script)+",[ref]$tokens,[ref]$errors)\nConvertTo-Json -InputObject @($errors | ForEach-Object {$_.Message}) -Compress"
            self.assertEqual(windows_tests.DeploymentWindowsTests().run_powershell(query),[])
        self.assertNotIn('Set-Partition',scripts[0])
