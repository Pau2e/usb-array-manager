"""Explicitly replace one proven virtual disk; retain its existing pool and files.

Only the separately confirmed service may invoke removal. Inspection never opens
the NTFS volume for writing or obtains a lock. There is no retry, force, pool
removal, production-file deletion or native member-detach fallback.
"""
import base64
import binascii
import re

from usb_array_manager.services.production_vhdx import ProductionError, token
from usb_array_manager.services.storage_deployment import verify_observation
from usb_array_manager.services.storage_deployment_windows import (
    COMMON, QUIET_JOBS_QUERY, WindowsDeploymentRunner,
)
from usb_array_manager.services.storage_layout import layout_for_plan
from usb_array_manager.services.vhdx_write_target import NATIVE_SOURCE


NATIVE_IMAGE_HELPERS = "\nif(-not ('UamWriteTarget' -as [type])) {\nAdd-Type -TypeDefinition @'\n" + NATIVE_SOURCE + "\n'@\n}\n" + r"""
function ReadModeChangeImage($path) { [UamWriteTarget]::Read([string]$path) }
"""


MODE_CHANGE_HELPERS = r"""
function AssertModeChangeQuiet {
    $quiet=(& {
""" + QUIET_JOBS_QUERY + r"""
    } | ConvertFrom-Json)
    if($quiet -isnot [bool] -or $quiet -ne $true){
        throw 'Active or unknown storage jobs block existing-array mode change'
    }
}
function AssertModeChangeImages($members) {
    foreach($source in @($plan.members.PSObject.Properties)){
        $m=$source.Value
        $physical=One @($members | Where-Object {
            (Key $_.UniqueId) -eq (Key $m.virtual_identity.physical_unique_id)
        }) 'mode-change member'
        $live=$proof.PSObject.Properties[$source.Name].Value
        $native=ReadModeChangeImage $m.path
        $image=One @(Get-DiskImage -ImagePath $m.path) 'existing production image'
        # Pooled File Backed Virtual members need not expose MSFT_Disk rows.
        # Select by the strong identities in Members; current addresses only
        # corroborate the independently proven exact file/native relationship.
        if($null -eq $live -or $null -eq $native -or $image.Attached -ne $true -or
           [string]$image.StorageType -cnotin @('VHDX','3') -or
           (Key $native.path) -cne (Key $m.path) -or
           (Key $native.image_id) -cne (Key $m.expected_image_id) -or
           $null -eq $native.file_volume -or $null -eq $native.file_index -or
           [uint64]$native.file_volume -ne [uint64]$m.ownership.file_key.volume_serial -or
           [uint64]$native.file_index -ne [uint64]$m.ownership.file_key.file_index -or
           [uint64]$native.logical_bytes -ne [uint64]$m.logical_bytes -or
           (Key $native.device_path) -cne (Key $live.device_path) -or
           (Key $image.DevicePath) -cne (Key $native.device_path) -or
           (Key $physical.DeviceId) -cne (Key $live.physical_device_id) -or
           (Key $native.device_path) -cne (Key ('\\.\PhysicalDrive'+[string]$physical.DeviceId))){
            throw 'Immediate production-image/native attachment mapping changed'
        }
        $alias=ReadModeChangeImage $image.ImagePath
        if($null -eq $alias -or (Key $alias.path) -cne (Key $native.path) -or
           (Key $alias.image_id) -cne (Key $native.image_id) -or
           [uint64]$alias.file_volume -ne [uint64]$native.file_volume -or
           [uint64]$alias.file_index -ne [uint64]$native.file_index -or
           [uint64]$alias.logical_bytes -ne [uint64]$native.logical_bytes -or
           (Key $alias.device_path) -cne (Key $native.device_path)){
            throw 'Existing production-image path alias is unproven'
        }
    }
}
function ExactModeChangeTarget {
    param([switch]$LockedVolume)
    $members=@(Members $plan)
    if($members.Count -ne 4){throw 'Exactly four proven original members required'}
    AssertModeChangeImages $members
    AssertOtherPools $plan $ids.pool_id
    $pool=ResolvePool $plan $ids
    $virtual=ResolveMirror $plan $ids $pool
    $disk=ResolveDisk $plan $ids $virtual
    if([string]$disk.PartitionStyle -cne 'GPT'){throw 'Existing final disk is not GPT'}
    $part=ResolvePartition $disk $ids
    if($LockedVolume){
        if($null -eq $held -or $held.IsLocked -ne $true -or $held.VolumeId -cne $ids.volume_id){
            throw 'Exact final-volume lock is required for a hidden locked volume'
        }
        # NTFS can disappear from Get-Volume after an exclusive lock or
        # dismount. The native handle proves that exact prechecked volume;
        # the disk and partition relationships must still be present and exact.
        $volumes=@($part | Get-Volume)
        if($volumes.Count -gt 1 -or ($volumes.Count -eq 1 -and
           (Key $volumes[0].UniqueId) -cne (Key $ids.volume_id))){
            throw 'Unexpected partition volume while the exact volume is locked'
        }
        return $virtual
    }
    $volume=ResolveVolume $part $ids
    if([string]$volume.FileSystem -cne 'NTFS' -or
       [string]$volume.FileSystemLabel -cne [string]$plan.label -or
       [string]$volume.HealthStatus -cne 'Healthy' -or
       -not (SameIds @($volume.OperationalStatus | ForEach-Object {[string]$_}) @('OK'))){
        throw 'Existing final healthy NTFS volume identity is unproven'
    }
    return $virtual
}
function ExactOfflineModeChangeTarget {
    $members=@(Members $plan)
    if($members.Count -ne 4){throw 'Exactly four proven original members required'}
    AssertModeChangeImages $members
    AssertOtherPools $plan $ids.pool_id
    $pool=ResolvePool $plan $ids
    $virtual=ResolveMirror $plan $ids $pool
    # ResolveDisk intentionally rejects offline disks. This dedicated guard
    # permits only the exact previously proven Spaces disk, now confirmed offline.
    $disk=One @($virtual | Get-Disk) 'exact offline mode-change disk'
    if((Key $disk.UniqueId) -ne (Key $ids.disk_id) -or
       $disk.IsOffline -ne $true -or $disk.IsReadOnly -ne $false -or
       $disk.IsSystem -ne $false -or $disk.IsBoot -ne $false -or
       [string]$disk.BusType -cne 'Spaces' -or [string]$disk.HealthStatus -cne 'Healthy' -or
       [string]$disk.PartitionStyle -cne 'GPT' -or [uint64]$disk.Size -ne [uint64]$plan.size){
        throw 'Exact old Spaces disk is not proven offline; removal forbidden'
    }
    # Some providers omit child rows while offline. Any exposed child must still
    # be the exact authorized old partition/volume. The locked pre-offline proof
    # binds their original IDs; a missing offline row never authorizes adoption.
    $parts=@(DataPartitions $disk)
    if($parts.Count -gt 0){
        $part=ResolvePartition $disk $ids
        $volumes=@($part | Get-Volume)
        if($volumes.Count -gt 1 -or ($volumes.Count -eq 1 -and
           (Key $volumes[0].UniqueId) -ne (Key $ids.volume_id))){
            throw 'Unexpected existing-volume identity while disk is offline'
        }
    }
    return $virtual
}
function ModeChangeSnapshot {
    $null=ExactModeChangeTarget
    AssertModeChangeQuiet
    $s=Snapshot $plan $ids
    $layout=LayoutProfile $plan
    $part=One @($s.partitions) 'existing final partition'
    if($null -eq $s.volume -or
       [uint64]$s.volume.size -lt ([uint64]$part.size-268435456) -or
       [uint64]$s.volume.size -gt [uint64]$part.size -or
       [uint64]$s.volume.free -gt [uint64]$s.volume.size -or
       [uint64]$s.mirror.footprint -lt ($layout.copies*[uint64]$plan.size) -or
       [uint64]$s.mirror.footprint -gt [uint64](($plan.members.PSObject.Properties |
           ForEach-Object {[uint64]$_.Value.logical_bytes} | Measure-Object -Sum).Sum)){
        throw 'Existing final volume size or virtual-disk allocation is unproven'
    }
    return $s
}
"""


# The type is compiled lazily only inside a confirmed mutation. A native lock
# cannot succeed while any other process has open files on the volume. Keep the
# same handle through dismount and offlining the exact Spaces disk. Closing that
# handle only after offline proof lets PnP delete the device without an open
# lock handle. There is one planned removal, with no unlock/retry fallback.
VOLUME_LOCK_HELPERS = r"""
function OpenModeChangeVolumeLock($volumeId) {
    if(-not ('UsbArrayModeChange.VolumeLock' -as [type])){
        Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
namespace UsbArrayModeChange {
    public sealed class VolumeLock : IDisposable {
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, ExactSpelling=true, SetLastError=true)]
        private static extern SafeFileHandle CreateFileW(string path, uint access,
            uint share, IntPtr security, uint creation, uint flags, IntPtr template);
        [DllImport("kernel32.dll", SetLastError=true)]
        private static extern bool DeviceIoControl(SafeFileHandle handle, uint code,
            IntPtr input, uint inputSize, IntPtr output, uint outputSize,
            out uint returned, IntPtr overlapped);
        [DllImport("kernel32.dll", SetLastError=true)]
        private static extern bool FlushFileBuffers(SafeFileHandle handle);
        private SafeFileHandle handle;
        public string VolumeId { get; private set; }
        public bool IsLocked { get; private set; }
        private VolumeLock(SafeFileHandle file, string id) {
            handle=file; VolumeId=id; IsLocked=true;
        }
        public static VolumeLock Acquire(string id) {
            Guid parsed;
            if(id == null || id.Length != 49 ||
               !id.StartsWith(@"\\?\Volume{", StringComparison.Ordinal) ||
               !id.EndsWith(@"}\", StringComparison.Ordinal) ||
               !Guid.TryParse(id.Substring(11,36), out parsed)) {
                throw new InvalidOperationException("An exact Volume GUID path is required");
            }
            SafeFileHandle file=CreateFileW(id.TrimEnd('\\'), 0xC0000000, 3,
                IntPtr.Zero, 3, 0, IntPtr.Zero);
            if(file.IsInvalid) {
                int error=Marshal.GetLastWin32Error(); file.Dispose();
                throw new Win32Exception(error, "Cannot open the exact existing volume");
            }
            uint returned;
            if(!DeviceIoControl(file, 0x00090018, IntPtr.Zero, 0, IntPtr.Zero, 0,
                                out returned, IntPtr.Zero)) {
                int error=Marshal.GetLastWin32Error(); file.Dispose();
                throw new Win32Exception(error, "Volume is busy or exclusive lock is unavailable");
            }
            return new VolumeLock(file,id);
        }
        public void Flush() {
            if(!IsLocked || handle.IsClosed || !FlushFileBuffers(handle)) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "Locked-volume flush failed");
            }
        }
        public void Dismount() {
            uint returned;
            if(!IsLocked || handle.IsClosed ||
               !DeviceIoControl(handle, 0x00090020, IntPtr.Zero, 0, IntPtr.Zero, 0,
                                out returned, IntPtr.Zero)) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "Locked-volume dismount failed");
            }
        }
        public void Dispose() { IsLocked=false; handle.Dispose(); }
    }
}
'@
    }
    return [UsbArrayModeChange.VolumeLock]::Acquire([string]$volumeId)
}
function FlushModeChangeVolume($held) { $held.Flush() }
function DismountModeChangeVolume($held) { $held.Dismount() }
function CloseModeChangeVolume($held) { $held.Dispose() }
"""


REMOVE_EXISTING = r"""
$null=ModeChangeSnapshot
$held=$null
try {
    $held=OpenModeChangeVolumeLock $ids.volume_id
    if($null -eq $held -or $held.IsLocked -ne $true -or $held.VolumeId -cne $ids.volume_id){
        throw 'Exact final-volume exclusive lock is unproven'
    }
    FlushModeChangeVolume $held
    DismountModeChangeVolume $held
    # The persisted REMOVE intent covers lock, flush, dismount, offlining and
    # removal. An interruption after offlining preserves the old offline object
    # for manual reconciliation; this command never brings it online or retries.
    $target=ExactModeChangeTarget -LockedVolume
    AssertModeChangeQuiet
    if($held.IsLocked -ne $true -or $held.VolumeId -cne $ids.volume_id){
        throw 'Final-volume exclusive lock was lost before offlining'
    }
    $disk=ResolveDisk $plan $ids $target
    Set-Disk -InputObject $disk -IsOffline $true -ErrorAction Stop
    $null=ExactOfflineModeChangeTarget
    AssertModeChangeQuiet
} finally {
    if($null -ne $held){CloseModeChangeVolume $held}
}
# Offline state keeps the old filesystem inaccessible while the lock handle is
# closed. Resolve the exact offline target again immediately before its one delete.
$target=ExactOfflineModeChangeTarget
AssertModeChangeQuiet
Remove-VirtualDisk -InputObject $target -Confirm:$false -ErrorAction Stop
AssertModeChangeQuiet
AssertOtherPools $plan $ids.pool_id
$null=@(Members $plan)
$pool=ResolvePool $plan $ids
if(@($pool | Get-VirtualDisk).Count -ne 0 -or
   @(Get-VirtualDisk | Where-Object {(Key $_.UniqueId) -eq (Key $ids.mirror_id)}).Count -ne 0 -or
   @(Get-Disk | Where-Object {(Key $_.UniqueId) -eq (Key $ids.disk_id)}).Count -ne 0 -or
   @(Get-Partition | Where-Object {(Key $_.Guid) -eq (Key $ids.partition_id)}).Count -ne 0 -or
   @(Get-Volume | Where-Object {(Key $_.UniqueId) -eq (Key $ids.volume_id)}).Count -ne 0){
    throw 'Old virtual disk or child objects remain; removal outcome is unproven'
}
$emptyIds=[pscustomobject]@{pool_id=[string]$ids.pool_id}
$after=Snapshot $plan $emptyIds
@{removed_virtual_id=[string]$ids.mirror_id; removed_volume_id=[string]$ids.volume_id
  old_objects_absent=$true
  volume_lock=@{volume_id=[string]$ids.volume_id; acquired=$true; flushed=$true; dismounted=$true; disk_offline=$true}
  snapshot=$after} | ConvertTo-Json -Depth 12 -Compress
"""


def _valid_io_sha256(value):
    """Read historic evidence without rewriting its native Base64 representation."""
    if type(value) is not str:
        return False
    if re.fullmatch('[0-9a-fA-F]{64}', value):
        return True
    if len(value) != 44:
        return False
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return False
    return len(raw) == 32 and base64.b64encode(raw).decode('ascii') == value


class WindowsModeChangeRunner(WindowsDeploymentRunner):
    @staticmethod
    def _validated_payload(plan, state):
        layout_for_plan(plan)
        ids = state.get('identities') if isinstance(state, dict) else None
        required = {'pool_id', 'mirror_id', 'disk_id', 'partition_id', 'volume_id'}
        io_fields = {'io_verified', 'io_sha256'}
        if (not isinstance(ids, dict)
                or set(ids) not in (required, required | io_fields)
                or any(type(ids[key]) is not str or not ids[key].strip() for key in required)
                or not re.fullmatch(r'\\\\\?\\Volume\{[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}\\', ids['volume_id'])):
            raise ProductionError('Exact existing pool, virtual disk and Volume GUID identities are required.')
        if io_fields <= ids.keys() and (ids['io_verified'] is not True or not _valid_io_sha256(ids['io_sha256'])):
            raise ProductionError('Recorded NTFS I/O proof is untrusted: verified=True and a valid 32-byte SHA-256 digest are required.')
        return ids

    def mode_change_snapshot(self, old_plan, old_state):
        self._validated_payload(old_plan, old_state)
        self.prove_images(old_plan['members'], old_state.get('member_proof', {}))
        result = self._query(COMMON + self._payload(old_plan, old_state) + NATIVE_IMAGE_HELPERS + MODE_CHANGE_HELPERS
                             + '\nModeChangeSnapshot | ConvertTo-Json -Depth 12 -Compress')
        verify_observation(old_plan, old_state, result, 'FINAL_VERIFIED', require_drive_letter=False)
        return result

    def remove_existing(self, old_plan, old_state):
        ids = self._validated_payload(old_plan, old_state)
        self.prove_images(old_plan['members'], old_state.get('member_proof', {}))
        result = self._query(COMMON + self._payload(old_plan, old_state) + NATIVE_IMAGE_HELPERS + MODE_CHANGE_HELPERS
                             + VOLUME_LOCK_HELPERS + REMOVE_EXISTING, mutation=True)
        lock = result.get('volume_lock') if isinstance(result, dict) else None
        if (not isinstance(result, dict) or result.get('old_objects_absent') is not True
                or token(result.get('removed_virtual_id')) != token(ids['mirror_id'])
                or token(result.get('removed_volume_id')) != token(ids['volume_id'])
                or not isinstance(lock, dict) or token(lock.get('volume_id')) != token(ids['volume_id'])
                or any(lock.get(key) is not True for key in ('acquired', 'flushed', 'dismounted', 'disk_offline'))
                or not isinstance(result.get('snapshot'), dict)):
            raise ProductionError('Exact virtual-disk removal or exclusive-volume-lock proof is absent.')
        empty = dict(old_state, identities={'pool_id': ids['pool_id']})
        verify_observation(old_plan, empty, result.get('snapshot'), 'POOL_CREATED')
        return result
