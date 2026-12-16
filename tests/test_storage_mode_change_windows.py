"""Existing-array removal uses disposable mocks; never dispatch real storage IO."""
import base64
import copy
import json
import re
import unittest
from unittest.mock import Mock, patch

import test_recovery_volume_access as access_tests
import test_storage_deployment_windows as native_tests
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.production_windows import ps_quote
from usb_array_manager.services.storage_mode_change_windows import (
    MODE_CHANGE_HELPERS, NATIVE_IMAGE_HELPERS, REMOVE_EXISTING, VOLUME_LOCK_HELPERS, WindowsModeChangeRunner,
)
from usb_array_manager.services.storage_deployment_windows import COMMON


MOCKS = access_tests.MOCKS + r"""
$script:removed=$false; $script:removes=0; $script:locks=0; $script:flushes=0
$script:dismounts=0; $script:closes=0; $script:offlines=0; $script:held=$null
$script:removeNoop=$false; $script:remaining=''; $script:virtualAfter=$null
$script:onLock=''; $script:openFailure=$false; $script:flushFailure=$false
$script:dismountFailure=$false; $script:loseLock=$false; $script:foreignLock=$false
$script:offlineFailure=$false; $script:offlineNoop=$false; $script:onClose=''
$script:offlineChildrenMissing=$false
$script:lockedVolumeHidden=$false; $script:missingVolumeBeforeLock=$false
$script:memberDiskReads=0; $script:imageChange=''; $script:nativeChange=''; $script:missingImage=$false
$script:memberAddresses=@{'1'='1';'2'='2';'3'='3';'4'='4'}
$otherPools=@()
foreach($row in $physical){$row | Add-Member -MemberType NoteProperty -Name DeviceId -Value ([string]($row.UniqueId -replace '^member-',''))}
$foreign=[pscustomobject]@{UniqueId='foreign-pool';FriendlyName='Unrelated';IsPrimordial=$false}
$foreignPhysical=[pscustomobject]@{UniqueId='foreign-member'}
$foreignVirtual=[pscustomobject]@{UniqueId='foreign-virtual'}
function Get-StoragePool {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {@($pool)+@($otherPools)}
}
function Get-PhysicalDisk {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {if($null -ne $InputObject -and $InputObject.UniqueId -ceq 'foreign-pool'){$foreignPhysical}else{$physical}}
}
function Get-DiskImage {
    param($ImagePath)
    $source=One @($plan.members.PSObject.Properties | Where-Object {$_.Value.path -ceq $ImagePath}) 'mock image'
    if($script:missingImage){return}
    $row=[pscustomobject]@{Attached=$true; Slot=$source.Name; ImagePath=$ImagePath;StorageType='VHDX'
        DevicePath=('\\.\PhysicalDrive'+$script:memberAddresses[$source.Name])}
    if($script:imageChange){Invoke-Expression $script:imageChange}
    return $row
}
function ReadModeChangeImage($path) {
    $source=One @($plan.members.PSObject.Properties | Where-Object {$_.Value.path -ceq $path}) 'mock native image'
    $m=$source.Value
    $row=[pscustomobject]@{path=$m.path;image_id=$m.expected_image_id;logical_bytes=$m.logical_bytes
        file_volume=$m.ownership.file_key.volume_serial;file_index=$m.ownership.file_key.file_index
        device_path=('\\.\PhysicalDrive'+$script:memberAddresses[$source.Name])}
    if($script:nativeChange){Invoke-Expression $script:nativeChange}
    return $row
}
function Get-Disk {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {
        if($null -ne $InputObject -and $null -ne $InputObject.PSObject.Properties['Slot']){
            $script:memberDiskReads++
            throw 'Pooled member is not exposed as MSFT_Disk'
        } elseif(-not $script:removed -or $script:remaining -ceq 'disk'){$disk}
    }
}
function Get-VirtualDisk {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {
        if($null -ne $InputObject -and $InputObject.UniqueId -ceq 'foreign-pool'){$foreignVirtual}
        elseif(-not $script:removed -or $script:remaining -ceq 'virtual'){$mirror}
        elseif($null -ne $script:virtualAfter){[pscustomobject]@{UniqueId=$script:virtualAfter}}
    }
}
function Get-Partition {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {if((-not $script:removed -or $script:remaining -ceq 'partition') -and
                -not ($disk.IsOffline -and $script:offlineChildrenMissing)){$part}}
}
function Get-Volume {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {
        if($script:missingVolumeBeforeLock){return}
        if($script:lockedVolumeHidden -and $null -ne $script:held -and $script:held.IsLocked){return}
        if(-not $script:removed -or $script:remaining -ceq 'volume'){$vol}
    }
}
function Get-VirtualDiskSupportedSize {
    param([Parameter(ValueFromPipeline=$true)]$InputObject,$ResiliencySettingName)
    process {[pscustomobject]@{VirtualDiskSizeMin=1073741824;VirtualDiskSizeMax=34359738368;VirtualDiskSizeDivisor=1073741824}}
}
function OpenModeChangeVolumeLock($path) {
    $script:locks++
    if($script:openFailure){throw 'Volume is busy; lock unavailable'}
    if($script:onLock){Invoke-Expression $script:onLock}
    $script:held=[pscustomobject]@{VolumeId=$path;IsLocked=$true}
    if($script:foreignLock){$script:held.VolumeId='foreign-volume'}
    return $script:held
}
function FlushModeChangeVolume($held) {
    if($held -ne $script:held -or -not $held.IsLocked){throw 'Wrong lock flushed'}
    $script:flushes++
    if($script:flushFailure){throw 'Locked-volume flush failed'}
}
function DismountModeChangeVolume($held) {
    if($held -ne $script:held -or -not $held.IsLocked){throw 'Dismount without exact held lock'}
    $script:dismounts++
    if($script:dismountFailure){throw 'Locked-volume dismount failed'}
    if($script:loseLock){$held.IsLocked=$false}
}
function Set-Disk {
    [CmdletBinding()]param($InputObject,$IsOffline)
    if($InputObject.UniqueId -cne $ids.disk_id -or
       $script:held.IsLocked -ne $true -or $script:held.VolumeId -cne $ids.volume_id -or
       $IsOffline -ne $true){throw 'Offlining without exact locked disk'}
    $script:offlines++
    if($script:offlineFailure){throw 'Native offline failure'}
    if(-not $script:offlineNoop){$disk.IsOffline=$true}
}
function CloseModeChangeVolume($held) {
    $script:closes++;$held.IsLocked=$false
    if($script:onClose){Invoke-Expression $script:onClose}
}
function Remove-VirtualDisk {
    [CmdletBinding(SupportsShouldProcess=$true)]param($InputObject)
    if($InputObject.UniqueId -cne $ids.mirror_id -or
       $null -eq $script:held -or $script:held.IsLocked -ne $false -or $disk.IsOffline -ne $true -or
       $script:held.VolumeId -cne $ids.volume_id){throw 'Delete without exact locked target'}
    $script:removes++
    if(-not $script:removeNoop){$script:removed=$true}
}
function Remove-StoragePool {throw 'Forbidden pool deletion'}
function Remove-Item {throw 'Forbidden production-file deletion'}
function Initialize-Disk {throw 'Forbidden initialization'}
"""


def fixture(simple=False):
    _, plan, state, live = access_tests.fixture()
    for slot, member in plan['members'].items():
        member['path'] = 'mock-owned-slot-' + slot + '.vhdx'
        member['expected_image_id'] = 'image-' + slot
        member['ownership'] = dict(file_key=dict(volume_serial=1000, file_index=int(slot)))
        state['member_proof'][slot].update(device_path=r'\\.\PhysicalDrive' + slot, physical_device_id=slot)
    if simple:
        plan['geometry'] = dict(resiliency='Simple', copies=1, columns=4, provisioning='Fixed')
        live['mirror'].update(resiliency='Simple', copies=1, columns=4, footprint=plan['size'])
    return plan, state, live


class ModeChangeWindowsTests(unittest.TestCase):
    def run_ps(self, script):
        return native_tests.DeploymentWindowsTests().run_powershell(script)

    def run_remove(self, change='', *, simple=False, inspect=False):
        plan, state, _ = fixture(simple)
        runner = object.__new__(WindowsModeChangeRunner)
        script = COMMON + runner._payload(plan, state) + MODE_CHANGE_HELPERS + VOLUME_LOCK_HELPERS + MOCKS
        if simple:
            script += "\n$mirror.ResiliencySettingName='Simple';$mirror.NumberOfDataCopies=1;$mirror.NumberOfColumns=4;$mirror.FootprintOnPool=$plan.size\n"
        script += '\n' + change
        action = 'ModeChangeSnapshot | ConvertTo-Json -Depth 12 -Compress' if inspect else REMOVE_EXISTING
        script += '\n$errorText=$null;$result=$null\ntry {$raw=& {\n' + action + '\n};$result=$raw|ConvertFrom-Json}'
        script += r"""
catch {$errorText=$_.Exception.Message}
@{error=$errorText;result=$result;removes=$script:removes;locks=$script:locks
  flushes=$script:flushes;dismounts=$script:dismounts;closes=$script:closes;offlines=$script:offlines
  member_disk_reads=$script:memberDiskReads
  other_pool_ids=@($otherPools | ForEach-Object {$_.UniqueId})} | ConvertTo-Json -Depth 15 -Compress
"""
        return self.run_ps(script)

    def test_readonly_exact_mirror_and_simple_inspections_do_not_lock_or_remove(self):
        for simple in (False, True):
            with self.subTest(simple=simple):
                result = self.run_remove(simple=simple, inspect=True)
                self.assertIsNone(result['error'], result)
                self.assertEqual((result['locks'], result['removes'], result['flushes'], result['dismounts'], result['offlines']), (0, 0, 0, 0, 0))
                self.assertEqual(result['result']['volume']['id'], access_tests.VOLUME)

    def test_removal_requires_lock_then_offline_and_retains_exact_empty_pool_for_both_layouts(self):
        for simple in (False, True):
            with self.subTest(simple=simple):
                result = self.run_remove(simple=simple)
                self.assertIsNone(result['error'], result)
                self.assertEqual((result['locks'], result['flushes'], result['dismounts'], result['removes'], result['closes']), (1, 1, 1, 1, 1))
                self.assertEqual(result['offlines'], 1)
                post = result['result']
                self.assertIs(post['old_objects_absent'], True)
                self.assertEqual(post['removed_virtual_id'], 'mirror')
                self.assertEqual(post['removed_volume_id'], access_tests.VOLUME)
                self.assertIs(post['volume_lock']['disk_offline'], True)
                self.assertEqual(post['snapshot']['pool']['id'], 'pool')
                self.assertEqual(post['snapshot']['pool']['virtual_ids'], [])
                self.assertEqual(set(post['snapshot']['pool']['member_ids']), {'member-1', 'member-2', 'member-3', 'member-4'})

    def test_pooled_members_with_no_msft_disk_row_use_native_and_physical_id_proof(self):
        for inspect in (True, False):
            with self.subTest(inspect=inspect):
                result = self.run_remove(inspect=inspect)
                self.assertIsNone(result['error'], result)
                self.assertEqual(result['member_disk_reads'], 0)
                self.assertEqual(result['removes'], 0 if inspect else 1)

    def test_missing_or_conflicting_native_image_mapping_blocks_before_lock(self):
        changes = ["$script:missingImage=$true"]
        for change in ("$row.Attached=$false", "$row.DevicePath='foreign'", "$row.StorageType='ISO'",
                       "$row.ImagePath='foreign-file'"):
            changes.append('$script:imageChange=' + ps_quote(change))
        for change in ("$row.path='foreign-file'", "$row.image_id='foreign-image'",
                       "$row.file_index=999", "$row.file_volume=999", "$row.logical_bytes=1",
                       "$row.device_path='foreign'", "$row.device_path=$null"):
            changes.append('$script:nativeChange=' + ps_quote(change))
        changes += ["$physical[0].DeviceId='999'", "$proof.'1'.physical_device_id='999'",
                    "$proof.'1'.device_path='foreign'", "$physical[0].ObjectId='foreign'",
                    "$physical[0].UniqueId='foreign'", "$physical[0].Size=1"]
        for change in changes:
            with self.subTest(change=change):
                result = self.run_remove(change)
                self.assertEqual((result['locks'], result['removes'], result['member_disk_reads']), (0, 0, 0), result)
                self.assertIsNotNone(result['error'], result)

    def test_renumbered_addresses_require_fresh_native_and_strong_id_proof(self):
        fresh = r"""
foreach($s in @('1','2','3','4')){
    $address=[string](100+[int]$s)
    $script:memberAddresses[$s]=$address
    $physical[[int]$s-1].DeviceId=$address
    $proof.PSObject.Properties[$s].Value.physical_device_id=$address
    $proof.PSObject.Properties[$s].Value.device_path='\\.\PhysicalDrive'+$address
}
"""
        result = self.run_remove(fresh)
        self.assertIsNone(result['error'], result)
        self.assertEqual((result['member_disk_reads'], result['removes']), (0, 1))
        result = self.run_remove(fresh + "\n$physical[0].UniqueId='foreign'")
        self.assertIsNotNone(result['error'], result)
        self.assertEqual((result['locks'], result['removes']), (0, 0))

    def test_mapping_change_after_lock_or_offline_blocks_removal(self):
        for moment in ('onLock', 'onClose'):
            for field in ('imageChange', 'nativeChange'):
                change = "$script:" + field + "=" + ps_quote("$row.device_path='foreign'" if field == 'nativeChange'
                                                             else "$row.DevicePath='foreign'")
                result = self.run_remove('$script:' + moment + '=' + ps_quote(change))
                with self.subTest(moment=moment, field=field):
                    self.assertIsNotNone(result['error'], result)
                    self.assertEqual(result['removes'], 0)

    def test_wrapper_requires_fresh_existing_native_proof_before_either_query(self):
        plan, state, _ = fixture()
        runner = object.__new__(WindowsModeChangeRunner)
        runner.prove_images = Mock(side_effect=ProductionError('Existing native proof failed'))
        runner._query = Mock()
        for endpoint in (runner.mode_change_snapshot, runner.remove_existing):
            with self.subTest(endpoint=endpoint.__name__), self.assertRaises(ProductionError):
                endpoint(plan, state)
            runner.prove_images.assert_called_with(plan['members'], state['member_proof'])
            runner._query.assert_not_called()

    def test_pooled_mapping_preserves_large_ntfs_file_identity_exactly(self):
        plan, state, live = fixture()
        for slot, member in plan['members'].items():
            member['ownership']['file_key'].update(volume_serial=4294967294,
                                                  file_index=(1 << 56) + int(slot))
        native = "$row.file_volume=[uint64]4294967294;$row.file_index=[uint64]72057594037927936+[uint64]$source.Name"
        with patch(__name__ + '.fixture', return_value=(plan, state, live)):
            result = self.run_remove('$script:nativeChange=' + ps_quote(native), inspect=True)
        self.assertIsNone(result['error'], result)
        self.assertEqual((result['member_disk_reads'], result['locks'], result['removes']), (0, 0, 0))

    def test_foreign_members_geometry_children_or_jobs_block_before_lock(self):
        changes = (
            "$physical[0].UniqueId='foreign'", "$mirror.NumberOfColumns=1", "$vol.UniqueId='foreign'",
            "$disk.IsSystem=$true", "$disk.IsBoot=$true", "$pool.IsReadOnly=$true",
            "$vol.FileSystem='RAW'", "$vol.HealthStatus='Warning'", "$part.Guid='foreign'",
            "$disk.UniqueId='foreign'", "$jobs=@([pscustomobject]@{JobState='Unknown'})",
            "$otherPools=@($foreign)",
        )
        for change in changes:
            with self.subTest(change=change):
                result = self.run_remove(change)
                self.assertEqual((result['locks'], result['removes']), (0, 0), result)
                self.assertIsNotNone(result['error'], result)

    def test_busy_flush_dismount_foreign_or_lost_lock_never_remove_or_retry(self):
        for flag in ('openFailure', 'flushFailure', 'dismountFailure', 'foreignLock', 'loseLock'):
            with self.subTest(flag=flag):
                result = self.run_remove('$script:' + flag + '=$true')
                self.assertEqual(result['locks'], 1, result)
                self.assertEqual(result['removes'], 0, result)
                self.assertEqual(result['closes'], 0 if flag == 'openFailure' else 1, result)
                self.assertIsNotNone(result['error'], result)

    def test_identity_or_jobs_changing_after_exclusive_lock_abort_before_removal(self):
        for after in ("$vol.UniqueId='foreign'", "$physical[0].UniqueId='foreign'",
                      "$script:jobs=@([pscustomobject]@{JobState='Unknown'})", "$script:otherPools=@($foreign)"):
            with self.subTest(after=after):
                result = self.run_remove('$script:onLock=' + ps_quote(after))
                self.assertEqual((result['locks'], result['removes'], result['closes']), (1, 0, 1), result)
                self.assertIsNotNone(result['error'], result)

    def test_noop_or_lingering_child_objects_never_claim_removed(self):
        for change in ("$script:removeNoop=$true", "$script:remaining='virtual'", "$script:remaining='disk'",
                       "$script:remaining='partition'", "$script:remaining='volume'", "$script:virtualAfter='foreign'"):
            with self.subTest(change=change):
                result = self.run_remove(change)
                self.assertEqual(result['removes'], 1, result)
                self.assertIsNotNone(result['error'], result)
                self.assertIsNone(result['result'], result)

    def test_offline_failure_noop_or_reonline_before_remove_never_delete(self):
        for change in ("$script:offlineFailure=$true", "$script:offlineNoop=$true",
                       "$script:onClose=" + ps_quote('$disk.IsOffline=$false'),
                       "$script:onClose=" + ps_quote("$physical[0].UniqueId='foreign'"),
                       "$script:onClose=" + ps_quote("$script:jobs=@([pscustomobject]@{JobState='Unknown'})")):
            with self.subTest(change=change):
                result = self.run_remove(change)
                self.assertEqual((result['offlines'], result['removes'], result['closes']), (1, 0, 1), result)
                self.assertIsNotNone(result['error'], result)

    def test_offline_missing_child_rows_do_not_block_exact_disk_removal(self):
        result = self.run_remove('$script:offlineChildrenMissing=$true')
        self.assertIsNone(result['error'], result)
        self.assertEqual(result['removes'], 1)

    def test_exact_locked_ntfs_can_be_hidden_without_losing_volume_identity(self):
        result = self.run_remove('$script:lockedVolumeHidden=$true')
        self.assertIsNone(result['error'], result)
        self.assertEqual((result['locks'], result['offlines'], result['removes']), (1, 1, 1))
        result = self.run_remove('$script:lockedVolumeHidden=$true;$script:foreignLock=$true')
        self.assertIsNotNone(result['error'], result)
        self.assertEqual(result['removes'], 0)
        result = self.run_remove('$script:missingVolumeBeforeLock=$true')
        self.assertIsNotNone(result['error'], result)
        self.assertEqual((result['locks'], result['removes']), (0, 0))

    def test_unrelated_existing_pool_is_observed_and_left_untouched(self):
        change = r"""
$otherPools=@($foreign)
$plan.other_pools=@([pscustomobject]@{id='foreign-pool';name='Unrelated';member_ids=@('foreign-member');virtual_ids=@('foreign-virtual')})
"""
        result = self.run_remove(change)
        self.assertIsNone(result['error'], result)
        self.assertEqual(result['removes'], 1, result)
        self.assertEqual(result['other_pool_ids'], ['foreign-pool'])
        self.assertEqual(result['result']['snapshot']['other_pools'][0]['virtual_ids'], ['foreign-virtual'])

    def test_python_boundary_rejects_untrusted_ids_before_query_and_unproven_results(self):
        plan, state, live = fixture()
        runner = object.__new__(WindowsModeChangeRunner)
        runner._query = Mock(return_value=live)
        runner.prove_images = Mock()
        runner.mode_change_snapshot(plan, state)
        self.assertEqual(runner._query.call_args.kwargs, {})
        readonly = runner._query.call_args.args[0]
        for forbidden in ('Remove-VirtualDisk', 'OpenModeChangeVolumeLock', 'FlushFileBuffers', 'FSCTL_'):
            self.assertNotIn(forbidden, readonly)
        for invalid in ('M:', '', 'foreign', access_tests.VOLUME + 'file'):
            with self.subTest(invalid=invalid):
                runner._query.reset_mock()
                wrong = copy.deepcopy(state)
                wrong['identities']['volume_id'] = invalid
                with self.assertRaises(ProductionError):
                    runner.remove_existing(plan, wrong)
                runner._query.assert_not_called()
        good = self.run_remove()['result']
        for field in ('old_objects_absent', 'removed_virtual_id', 'removed_volume_id', 'volume_lock'):
            with self.subTest(field=field):
                bad = copy.deepcopy(good)
                bad[field] = None
                runner._query.return_value = bad
                with self.assertRaises(ProductionError):
                    runner.remove_existing(plan, state)
                self.assertTrue(runner._query.call_args.kwargs['mutation'])

    def test_simple_native_access_restoration_accepts_actual_one_copy_footprint(self):
        change = """
$plan.geometry.resiliency='Simple';$plan.geometry.copies=1;$plan.geometry.columns=4
$mirror.ResiliencySettingName='Simple';$mirror.NumberOfDataCopies=1;$mirror.NumberOfColumns=4
$mirror.FootprintOnPool=$plan.size
"""
        result = access_tests.NativeVolumeAccessTests().run_restore(change)
        self.assertIsNone(result['error'], result)
        self.assertEqual(result['writes'], 1, result)
        self.assertEqual(result['result']['snapshot']['mirror']['copies'], 1)

    def test_real_complete_identity_shape_accepts_only_proven_optional_io_pair(self):
        plan, state, live = fixture()
        self.assertEqual(len(state['identities']['volume_id']), 49)
        runner = object.__new__(WindowsModeChangeRunner)
        runner._query = Mock(return_value=live)
        runner.prove_images = Mock()
        state['identities'].update(io_verified=True, io_sha256='ab' * 32)
        runner.mode_change_snapshot(plan, state)
        good = self.run_remove()['result']
        runner._query.return_value = good
        self.assertTrue(runner.remove_existing(plan, state)['old_objects_absent'])
        for changes in ({'io_verified': False}, {'io_verified': 1}, {'io_sha256': 'not-a-sha256'},
                        {'io_sha256': True}, {'foreign_field': 'untrusted'}):
            with self.subTest(changes=changes):
                runner._query.reset_mock()
                bad = copy.deepcopy(state)
                bad['identities'].update(changes)
                with self.assertRaises(ProductionError):
                    runner.mode_change_snapshot(plan, bad)
                runner._query.assert_not_called()
        for removed in ('io_verified', 'io_sha256'):
            bad = copy.deepcopy(state)
            bad['identities'].pop(removed)
            with self.subTest(removed=removed), self.assertRaises(ProductionError):
                runner.remove_existing(plan, bad)

    def test_native_base64_sha256_complete_record_passes_review_and_removal_boundaries(self):
        # Match the existing IO_VERIFIED producer, rather than inventing a hex-only record.
        checksum = self.run_ps("""
$hash=[Security.Cryptography.SHA256]::Create()
try {
    [Convert]::ToBase64String($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes('mode-change-regression'))) | ConvertTo-Json -Compress
} finally {$hash.Dispose()}
""")
        self.assertEqual(len(base64.b64decode(checksum, validate=True)), 32)
        plan, state, live = fixture()
        state['identities'].update(io_verified=True, io_sha256=checksum)
        original = copy.deepcopy(state)
        runner = object.__new__(WindowsModeChangeRunner)
        runner._query = Mock(return_value=live)
        runner.prove_images = Mock()
        runner.mode_change_snapshot(plan, state)
        runner._query.assert_called_once()
        self.assertNotIn('mutation', runner._query.call_args.kwargs)
        runner._query.return_value = self.run_remove()['result']
        self.assertIs(runner.remove_existing(plan, state)['old_objects_absent'], True)
        self.assertIs(runner._query.call_args.kwargs['mutation'], True)
        self.assertEqual(state, original)

    def test_invalid_base64_checksum_never_dispatches_a_native_query(self):
        plan, state, live = fixture()
        canonical = base64.b64encode(bytes(32)).decode('ascii')
        invalid = [base64.b64encode(bytes(size)).decode('ascii') for size in (0, 16, 31, 33, 64)]
        invalid += [canonical[:-1], canonical + '=', canonical + '\n', ' ' + canonical,
                    canonical[:-2] + 'B=', '!' + canonical[1:], True, 32, None]
        runner = object.__new__(WindowsModeChangeRunner)
        runner._query = Mock(return_value=live)
        runner.prove_images = Mock()
        for checksum in invalid:
            with self.subTest(checksum=checksum):
                wrong = copy.deepcopy(state)
                wrong['identities'].update(io_verified=True, io_sha256=checksum)
                with self.assertRaisesRegex(ProductionError, 'Recorded NTFS I/O proof is untrusted'):
                    runner.mode_change_snapshot(plan, wrong)
                with self.assertRaisesRegex(ProductionError, 'Recorded NTFS I/O proof is untrusted'):
                    runner.remove_existing(plan, wrong)
                runner._query.assert_not_called()

    def test_native_scripts_parse_and_lock_type_compiles_without_opening_a_volume(self):
        script = COMMON + NATIVE_IMAGE_HELPERS + MODE_CHANGE_HELPERS + VOLUME_LOCK_HELPERS + REMOVE_EXISTING
        query = "$tokens=$null;$errors=$null\n[void][Management.Automation.Language.Parser]::ParseInput(" + ps_quote(script) + ",[ref]$tokens,[ref]$errors)\nConvertTo-Json -InputObject @($errors|ForEach-Object {$_.Message}) -Compress"
        self.assertEqual(self.run_ps(query), [])
        source = re.search("-TypeDefinition @'\n(.*?)\n'@", VOLUME_LOCK_HELPERS, re.S).group(1)
        compiled = self.run_ps('Add-Type -TypeDefinition ' + ps_quote(source)
                               + "\nConvertTo-Json -InputObject ([bool]('UsbArrayModeChange.VolumeLock' -as [type])) -Compress")
        self.assertIs(compiled, True)
        native_compiled = self.run_ps(NATIVE_IMAGE_HELPERS
                                      + "\nConvertTo-Json -InputObject ([bool]('UamWriteTarget' -as [type])) -Compress")
        self.assertIs(native_compiled, True)
        self.assertIn('0x00090018', source)
        self.assertIn('0x00090020', source)
        self.assertEqual(REMOVE_EXISTING.count('Remove-VirtualDisk -InputObject'), 1)
        for forbidden in ('Remove-StoragePool', 'Remove-Partition', 'Clear-Disk', 'Repair-', 'New-StoragePool', 'DetachVirtualDisk', '-Force'):
            self.assertNotIn(forbidden, script)
