"""Storage Spaces adapter, scoped to exact native-owned production images."""

import ctypes as C
import json
import time
from ctypes import wintypes as W

from usb_array_manager.services.production_vhdx import ProductionError, token
from usb_array_manager.services.production_windows import WindowsProductionRunner, ps_quote
from usb_array_manager.services.storage_layout import layout_for_plan


# Every mutating invocation resolves exact CIM relationships again in-process.
# Friendly names label new objects. They never select a mutation target.
COMMON = r"""
$ErrorActionPreference='Stop'
function Key($v) {
    $g=[guid]::Empty
    if([guid]::TryParse(([string]$v).Trim(),[ref]$g)){return $g.ToString().ToUpperInvariant()}
    return ([string]$v).Trim().ToUpperInvariant()
}
function One($items,$why) {
    $a=@($items)
    if($a.Count -ne 1){throw "Ambiguous or absent: $why"}
    return $a[0]
}
function SameIds($a,$b) {
    $left=@($a | ForEach-Object {Key $_} | Sort-Object)
    $right=@($b | ForEach-Object {Key $_} | Sort-Object)
    return ($left.Count -eq $right.Count -and
        (($left -join [char]10) -ceq ($right -join [char]10)))
}
function LayoutInteger($value) {
    return ($null -ne $value -and $value.GetType().FullName -cin @(
        'System.Byte','System.SByte','System.Int16','System.UInt16',
        'System.Int32','System.UInt32','System.Int64','System.UInt64'
    ))
}
function LayoutProfile($plan) {
    $g=$plan.geometry
    if($null -eq $g){throw 'Authorized storage geometry is missing'}
    if($g -is [System.Collections.IDictionary]){$names=@($g.Keys)}
    elseif($g -is [pscustomobject]){$names=@($g.PSObject.Properties.Name)}
    else {throw 'Authorized storage geometry is malformed'}
    if($names.Count -ne 4 -or @($names | Where-Object {
        $_ -cnotin @('resiliency','copies','columns','provisioning')
    }).Count -ne 0 -or
       -not ($g.resiliency -is [string]) -or -not ($g.provisioning -is [string]) -or
       -not (LayoutInteger $g.copies) -or -not (LayoutInteger $g.columns) -or
       $g.provisioning -cne 'Fixed'){
        throw 'Authorized storage geometry is malformed'
    }
    if($g.resiliency -ceq 'Mirror' -and $g.copies -eq 2 -and $g.columns -eq 2){
        return [pscustomobject]@{resiliency='Mirror'; copies=2; columns=2; provisioning='Fixed'}
    }
    if($g.resiliency -ceq 'Simple' -and $g.copies -eq 1 -and $g.columns -eq 4){
        return [pscustomobject]@{resiliency='Simple'; copies=1; columns=4; provisioning='Fixed'}
    }
    throw 'Unsupported authorized storage geometry'
}
function PoolTopology($excluded) {
    return @(Get-StoragePool | Where-Object {-not $_.IsPrimordial -and (Key $_.UniqueId) -ne (Key $excluded)} |
        Sort-Object UniqueId | ForEach-Object {
            $pool=$_
            [pscustomobject]@{
                id=[string]$pool.UniqueId
                name=[string]$pool.FriendlyName
                member_ids=@($pool | Get-PhysicalDisk | ForEach-Object {[string]$_.UniqueId} | Sort-Object)
                virtual_ids=@($pool | Get-VirtualDisk | ForEach-Object {[string]$_.UniqueId} | Sort-Object)
            }
        })
}
function Environment {
    $sub=One @(Get-StorageSubSystem) 'local storage subsystem'
    if([string]$sub.HealthStatus -ne 'Healthy' -or
       -not (SameIds @($sub.OperationalStatus | ForEach-Object {[string]$_}) @('OK'))){
        throw 'Storage subsystem is unhealthy or unknown'
    }
    return [pscustomobject]@{subsystem_id=[string]$sub.UniqueId; pools=@(PoolTopology '')}
}
function AssertOtherPools($plan,$excluded) {
    $current=@(PoolTopology $excluded)
    $expected=@($plan.other_pools)
    if($current.Count -ne $expected.Count){throw 'Other pool count changed'}
    foreach($saved in $expected){
        $pool=One @($current | Where-Object {(Key $_.id) -eq (Key $saved.id)}) 'existing unrelated pool'
        if($pool.name -cne $saved.name -or
           -not (SameIds @($pool.member_ids) @($saved.member_ids)) -or
           -not (SameIds @($pool.virtual_ids) @($saved.virtual_ids))){
            throw 'Other pool topology changed'
        }
    }
}
function Members($plan) {
    $all=@(Get-PhysicalDisk)
    return @($plan.members.PSObject.Properties | Sort-Object Name | ForEach-Object {
        $m=$_.Value
        $live=$proof.PSObject.Properties[$_.Name].Value
        $id=$m.virtual_identity.physical_unique_id
        $pd=One @($all | Where-Object {(Key $_.UniqueId) -eq (Key $id)}) 'production PhysicalDisk'
        if((Key $live.physical_unique_id) -ne (Key $id) -or
           (Key $pd.ObjectId) -ne (Key $live.physical_object_id) -or
           ([string]$pd.BusType).Replace(' ','') -ne 'FileBackedVirtual' -or
           [uint64]$pd.Size -ne [uint64]$m.logical_bytes -or
           [string]$pd.HealthStatus -ne 'Healthy' -or
           -not (SameIds @($pd.OperationalStatus | ForEach-Object {[string]$_}) @('OK'))){
            throw 'Production storage identity, type, size or health changed'
        }
        $pd
    })
}
function ResolvePool($plan,$ids) {
    $pool=One @(Get-StoragePool | Where-Object {(Key $_.UniqueId) -eq (Key $ids.pool_id)}) 'owned pool'
    $pd=@($pool | Get-PhysicalDisk)
    $wanted=@($plan.members.PSObject.Properties | ForEach-Object {$_.Value.virtual_identity.physical_unique_id})
    $subs=@($pool | Get-StorageSubSystem)
    if($pool.IsPrimordial -ne $false -or $pool.IsReadOnly -ne $false -or
       [string]$pool.HealthStatus -ne 'Healthy' -or
       -not (SameIds @($pool.OperationalStatus | ForEach-Object {[string]$_}) @('OK')) -or
       $pd.Count -ne 4 -or -not (SameIds @($pd | ForEach-Object {$_.UniqueId}) $wanted) -or
       $subs.Count -ne 1 -or (Key $subs[0].UniqueId) -ne (Key $plan.subsystem_id)){
        throw 'Owned pool membership or subsystem proof failed'
    }
    return $pool
}
function ResolveMirror($plan,$ids,$pool) {
    $layout=LayoutProfile $plan
    $all=@($pool | Get-VirtualDisk)
    $v=One @($all | Where-Object {(Key $_.UniqueId) -eq (Key $ids.mirror_id)}) 'owned mirror'
    $members=@($v | Get-PhysicalDisk)
    $wanted=@($plan.members.PSObject.Properties | ForEach-Object {$_.Value.virtual_identity.physical_unique_id})
    if($all.Count -ne 1 -or -not (LayoutInteger $v.NumberOfDataCopies) -or
       -not (LayoutInteger $v.NumberOfColumns) -or -not (LayoutInteger $v.Size) -or
       [string]$v.ResiliencySettingName -cne $layout.resiliency -or
       [int]$v.NumberOfDataCopies -ne $layout.copies -or [int]$v.NumberOfColumns -ne $layout.columns -or
       [string]$v.ProvisioningType -ne 'Fixed' -or [uint64]$v.Size -ne [uint64]$plan.size -or
       [string]$v.HealthStatus -ne 'Healthy' -or
       -not (SameIds @($v.OperationalStatus | ForEach-Object {[string]$_}) @('OK')) -or
       $members.Count -ne 4 -or -not (SameIds @($members | ForEach-Object {$_.UniqueId}) $wanted)){
        throw 'Actual virtual disk geometry or membership differs from authorization'
    }
    return $v
}
function MirrorCapacity($pool,$plan) {
    $layout=LayoutProfile $plan
    $s=One @($pool | Get-VirtualDiskSupportedSize -ResiliencySettingName $layout.resiliency) 'virtual disk supported size'
    if($null -eq $s.VirtualDiskSizeMin -or $null -eq $s.VirtualDiskSizeMax -or
       $null -eq $s.VirtualDiskSizeDivisor -or [uint64]$s.VirtualDiskSizeMin -eq 0 -or
       [uint64]$s.VirtualDiskSizeMax -lt [uint64]$s.VirtualDiskSizeMin -or
       [uint64]$s.VirtualDiskSizeDivisor -eq 0){throw 'Virtual disk capacity evidence unavailable'}
    $requested=[uint64]$plan.size
    $supported=($requested -ge [uint64]$s.VirtualDiskSizeMin -and
        $requested -le [uint64]$s.VirtualDiskSizeMax -and
        ($requested % [uint64]$s.VirtualDiskSizeDivisor) -eq 0)
    return [pscustomobject]@{
        requested=$requested; minimum=[uint64]$s.VirtualDiskSizeMin
        maximum=[uint64]$s.VirtualDiskSizeMax; divisor=[uint64]$s.VirtualDiskSizeDivisor
        supported=$supported
        scope=('Provider '+$layout.resiliency+' size bounds only; exact requested geometry still requires live verification')
    }
}
function AssertMirrorCapacity($pool,$plan) {
    $capacity=MirrorCapacity $pool $plan
    if(-not $capacity.supported){
        throw ('Virtual disk capacity precheck failed: requested {0} bytes; supported minimum {1}, maximum {2}, increment {3}. A revised size requires a new human-authorized plan; no automatic resize.' -f
            $capacity.requested,$capacity.minimum,$capacity.maximum,$capacity.divisor)
    }
}
function ResolveDisk($plan,$ids,$v) {
    $disk=One @($v | Get-Disk) 'mirror backing disk'
    if(-not ([string]$disk.UniqueId).Trim() -or
       ($ids.disk_id -and (Key $disk.UniqueId) -ne (Key $ids.disk_id)) -or
       $disk.IsSystem -ne $false -or $disk.IsBoot -ne $false -or
       $disk.IsOffline -ne $false -or $disk.IsReadOnly -ne $false -or
       [string]$disk.BusType -ne 'Spaces' -or [string]$disk.HealthStatus -ne 'Healthy' -or
       [uint64]$disk.Size -ne [uint64]$plan.size){
        throw 'Final mirror disk identity/exclusion proof failed'
    }
    return $disk
}
function DataPartitions($disk) {
    $all=@($disk | Get-Partition)
    $reserved=@($all | Where-Object {(Key $_.GptType) -eq 'E3C9E316-0B5C-4DB8-817D-F92DF00215AE'})
    if($reserved.Count -gt 1){throw 'Unexpected GPT reserved partitions'}
    return @($all | Where-Object {(Key $_.GptType) -ne 'E3C9E316-0B5C-4DB8-817D-F92DF00215AE'})
}
function ResolvePartition($disk,$ids) {
    $all=@(DataPartitions $disk)
    $part=One @($all | Where-Object {(Key $_.Guid) -eq (Key $ids.partition_id)}) 'owned partition GUID'
    if($all.Count -ne 1 -or (Key $part.GptType) -ne 'EBD0A0A2-B9E5-4433-87C0-68B6B72699C7' -or
       $part.IsSystem -ne $false -or $part.IsBoot -ne $false -or
       [uint64]$part.Size -lt ([uint64]$disk.Size - 268435456) -or
       [uint64]$part.Size -ge [uint64]$disk.Size){
        throw 'New partition identity/type/exclusion proof failed'
    }
    return $part
}
function ResolveVolume($part,$ids) {
    $vol=One @($part | Get-Volume) 'partition volume'
    if((Key $vol.UniqueId) -ne (Key $ids.volume_id)){throw 'Volume GUID changed'}
    return $vol
}
function Snapshot($plan,$ids) {
    $null=LayoutProfile $plan
    $null=@(Members $plan)
    $pool=ResolvePool $plan $ids
    $sub=One @($pool | Get-StorageSubSystem) 'pool subsystem'
    $p=[pscustomobject]@{
        id=[string]$pool.UniqueId; subsystem_id=[string]$sub.UniqueId
        health=[string]$pool.HealthStatus; operational=@($pool.OperationalStatus | ForEach-Object {[string]$_})
        read_only=[bool]$pool.IsReadOnly; primordial=[bool]$pool.IsPrimordial
        member_ids=@($pool | Get-PhysicalDisk | ForEach-Object {[string]$_.UniqueId})
        virtual_ids=@($pool | Get-VirtualDisk | ForEach-Object {[string]$_.UniqueId})
    }
    $r=@{pool=$p; other_pools=@(PoolTopology $ids.pool_id); mirror=$null; disk=$null; partitions=@(); volume=$null}
    if(-not $ids.mirror_id){$r.mirror_capacity=MirrorCapacity $pool $plan}
    if($ids.mirror_id){
        $v=ResolveMirror $plan $ids $pool
        $disk=ResolveDisk $plan $ids $v
        $r.mirror=[pscustomobject]@{
            id=[string]$v.UniqueId; resiliency=[string]$v.ResiliencySettingName
            copies=[int]$v.NumberOfDataCopies; columns=[int]$v.NumberOfColumns
            provisioning=[string]$v.ProvisioningType; size=[uint64]$v.Size
            footprint=[uint64]$v.FootprintOnPool; interleave=[uint64]$v.Interleave
            health=[string]$v.HealthStatus; operational=@($v.OperationalStatus | ForEach-Object {[string]$_})
            member_ids=@($v | Get-PhysicalDisk | ForEach-Object {[string]$_.UniqueId})
        }
        $r.disk=[pscustomobject]@{
            id=[string]$disk.UniqueId; size=[uint64]$disk.Size; bus=[string]$disk.BusType
            health=[string]$disk.HealthStatus; style=[string]$disk.PartitionStyle
            system=[bool]$disk.IsSystem; boot=[bool]$disk.IsBoot
            offline=[bool]$disk.IsOffline; read_only=[bool]$disk.IsReadOnly
        }
        $r.partitions=@(DataPartitions $disk | ForEach-Object {
            [pscustomobject]@{id=[string]$_.Guid; type=([string]$_.GptType).Trim('{}').ToLowerInvariant()
                size=[uint64]$_.Size; system=[bool]$_.IsSystem; boot=[bool]$_.IsBoot}
        })
        if($ids.partition_id){
            $part=ResolvePartition $disk $ids
            $vol=ResolveVolume $part $ids
            $r.volume=[pscustomobject]@{
                id=[string]$vol.UniqueId; partition_id=[string]$part.Guid
                filesystem=[string]$vol.FileSystem; label=[string]$vol.FileSystemLabel
                size=[uint64]$vol.Size; free=[uint64]$vol.SizeRemaining; letter=[string]$vol.DriveLetter
                health=[string]$vol.HealthStatus; operational=@($vol.OperationalStatus | ForEach-Object {[string]$_})
            }
        }
    }
    return $r
}
"""

MUTATION = r"""
$layout=LayoutProfile $plan
$members=@(Members $plan)
if($members.Count -ne 4){throw 'Exactly four proven members required'}
AssertOtherPools $plan $ids.pool_id
$result=@{}
if($stage -eq 'POOL_CREATED'){
    $envNow=Environment
    if((Key $envNow.subsystem_id) -ne (Key $plan.subsystem_id)){throw 'Subsystem changed'}
    $sub=One @(Get-StorageSubSystem | Where-Object {(Key $_.UniqueId) -eq (Key $plan.subsystem_id)}) 'authorized subsystem'
    $subDisks=@($sub | Get-PhysicalDisk)
    if(@(Get-StoragePool | Where-Object {$_.FriendlyName -eq $plan.pool_name}).Count -ne 0){throw 'Pool label collision'}
    foreach($m in $members){
        if($m.CanPool -ne $true -or
           @($subDisks | Where-Object {(Key $_.UniqueId) -eq (Key $m.UniqueId)}).Count -ne 1){
            throw 'Final pre-pool CanPool/subsystem validation failed'
        }
        $source=One @($plan.members.PSObject.Properties | Where-Object {
            (Key $_.Value.virtual_identity.physical_unique_id) -eq (Key $m.UniqueId)
        }) 'authorized source image'
        $image=One @(Get-DiskImage -ImagePath $source.Value.path) 'authorized attached image'
        $raw=One @($image | Get-Disk) 'source image backing disk'
        if($image.Attached -ne $true -or (Key $raw.UniqueId) -ne (Key $m.UniqueId) -or
           [string]$raw.PartitionStyle -ne 'RAW' -or $raw.NumberOfPartitions -ne 0 -or
           $raw.IsSystem -ne $false -or $raw.IsBoot -ne $false -or
           $raw.IsOffline -ne $false -or $raw.IsReadOnly -ne $false -or
           ([string]$raw.BusType).Replace(' ','') -ne 'FileBackedVirtual' -or
           [uint64]$raw.Size -ne [uint64]$source.Value.logical_bytes){
            throw 'Immediate source image/raw disk/exclusion proof failed'
        }
        foreach($pool in @(Get-StoragePool | Where-Object {-not $_.IsPrimordial})){
            if(@($pool | Get-PhysicalDisk | Where-Object {(Key $_.UniqueId) -eq (Key $m.UniqueId)}).Count){
                throw 'Member unexpectedly belongs to an existing pool'
            }
        }
    }
    $new=One @($sub | New-StoragePool -FriendlyName $plan.pool_name -PhysicalDisks $members) 'new pool result'
    $result.pool_id=[string]$new.UniqueId
} else {
    $pool=ResolvePool $plan $ids
    if($stage -eq 'MIRROR_CREATED'){
        if(@($pool | Get-VirtualDisk).Count -ne 0){throw 'New pool has an unexpected virtual disk'}
        AssertMirrorCapacity $pool $plan
        if($layout.resiliency -ceq 'Mirror'){
            $new=One @($pool | New-VirtualDisk -FriendlyName $plan.mirror_name -ResiliencySettingName Mirror -NumberOfDataCopies 2 -NumberOfColumns 2 -ProvisioningType Fixed -WriteCacheSize 0 -Size ([uint64]$plan.size)) 'new mirror result'
        } else {
            # Simple has one copy by definition. The provider's resulting copy
            # count is still verified before partitioning or formatting.
            $new=One @($pool | New-VirtualDisk -FriendlyName $plan.mirror_name -ResiliencySettingName Simple -NumberOfColumns 4 -ProvisioningType Fixed -WriteCacheSize 0 -Size ([uint64]$plan.size)) 'new simple virtual disk result'
        }
        $result.mirror_id=[string]$new.UniqueId
    } else {
        $v=ResolveMirror $plan $ids $pool
        $disk=ResolveDisk $plan $ids $v
        if($stage -eq 'DISK_INITIALIZED'){
            if([string]$disk.PartitionStyle -ne 'RAW' -or @(DataPartitions $disk).Count -ne 0){throw 'Mirror disk is not empty RAW'}
            $null=$disk | Initialize-Disk -PartitionStyle GPT -PassThru
            $result.disk_id=[string]$disk.UniqueId
        } elseif($stage -eq 'PARTITION_CREATED'){
            if([string]$disk.PartitionStyle -ne 'GPT' -or @(DataPartitions $disk).Count -ne 0){throw 'Mirror GPT disk has unexpected partitions'}
            $part=One @($disk | New-Partition -UseMaximumSize -AssignDriveLetter -GptType '{EBD0A0A2-B9E5-4433-87C0-68B6B72699C7}') 'new partition'
            $vol=One @($part | Get-Volume) 'new RAW volume'
            $result.partition_id=[string]$part.Guid
            $result.volume_id=[string]$vol.UniqueId
        } elseif($stage -eq 'FORMAT_COMPLETED' -or $stage -eq 'IO_VERIFIED'){
            if([string]$disk.PartitionStyle -ne 'GPT'){throw 'Mirror disk is not GPT'}
            $part=ResolvePartition $disk $ids
            $vol=ResolveVolume $part $ids
            if($stage -eq 'FORMAT_COMPLETED'){
                if([string]$vol.FileSystem -notin @('','RAW','Unknown')){throw 'Expected an unformatted new volume'}
                $null=$vol | Format-Volume -FileSystem NTFS -NewFileSystemLabel $plan.label -Confirm:$false
            } else {
                if([string]$vol.FileSystem -ne 'NTFS' -or [string]$vol.HealthStatus -ne 'Healthy' -or
                   [string]$vol.FileSystemLabel -ne $plan.label -or
                   [uint64]$vol.Size -lt ([uint64]$part.Size - 268435456) -or
                   [uint64]$vol.Size -gt [uint64]$part.Size){throw 'NTFS final target proof failed'}
                $path=([string]$vol.UniqueId)+'.usb-array-verification-'+$plan.deployment_id+'.bin'
                $bytes=New-Object byte[] 65536
                for($i=0;$i -lt $bytes.Length;$i++){$bytes[$i]=[byte]($i % 251)}
                $options=[IO.FileOptions]::WriteThrough -bor [IO.FileOptions]::DeleteOnClose
                $file=[IO.FileStream]::new($path,[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None,4096,$options)
                try {
                    $file.Write($bytes,0,$bytes.Length)
                    $file.Flush($true)
                    $file.Position=0
                    $read=New-Object byte[] $bytes.Length
                    $offset=0
                    while($offset -lt $read.Length){
                        $n=$file.Read($read,$offset,$read.Length-$offset)
                        if($n -le 0){throw 'Short final-volume read'}
                        $offset+=$n
                    }
                    $hash=[Security.Cryptography.SHA256]::Create()
                    try {
                        $expected=[Convert]::ToBase64String($hash.ComputeHash($bytes))
                        $actual=[Convert]::ToBase64String($hash.ComputeHash($read))
                        if($expected -cne $actual){throw 'NTFS read/write checksum mismatch'}
                        $result.io_sha256=$actual
                    } finally {$hash.Dispose()}
                } finally {$file.Dispose()}
                if(Test-Path -LiteralPath $path){throw 'Disposable verification file cleanup unproven'}
                $result.io_verified=$true
            }
        } else {throw 'Unknown authorized deployment stage'}
    }
}
ConvertTo-Json -InputObject $result -Depth 12 -Compress
"""


# Providers retain completed jobs; completion alone never proves success.
QUIET_JOBS_QUERY = r"""
$ErrorActionPreference='Stop'
function KnownNumber($value) {
    return ($null -ne $value -and $value.GetType().FullName -cin @(
        'System.Byte','System.SByte','System.Int16','System.UInt16',
        'System.Int32','System.UInt32','System.Int64','System.UInt64',
        'System.Single','System.Double','System.Decimal'
    ))
}
$safe=$true
foreach($job in @(Get-StorageJob)){
    if($null -eq $job){$safe=$false; break}
    foreach($property in @('JobState','PercentComplete','OperationalStatus','ErrorCode','ErrorDescription')){
        if($null -eq $job.PSObject.Properties[$property]){$safe=$false; break}
    }
    if(-not $safe){break}
    $state=$job.JobState
    if($null -eq $state -or
       (-not ($state -is [string]) -and -not $state.GetType().IsEnum) -or
       [string]$state -cne 'Completed' -or
       -not (KnownNumber $job.PercentComplete) -or $job.PercentComplete -ne 100 -or
       -not (KnownNumber $job.ErrorCode) -or $job.ErrorCode -ne 0 -or
       ($null -ne $job.ErrorDescription -and
        (-not ($job.ErrorDescription -is [string]) -or $job.ErrorDescription -cne ''))){
        $safe=$false; break
    }
    $operational=@($job.OperationalStatus)
    if($operational.Count -ne 2){$safe=$false; break}
    foreach($status in $operational){
        if($null -eq $status -or
           (-not ($status -is [string]) -and -not $status.GetType().IsEnum) -or
           [string]$status -cnotin @('Completed','OK')){$safe=$false; break}
    }
    if(-not $safe -or
       @($operational | ForEach-Object {[string]$_}) -cnotcontains 'Completed' -or
       @($operational | ForEach-Object {[string]$_}) -cnotcontains 'OK'){
        $safe=$false; break
    }
}
ConvertTo-Json -InputObject $safe -Compress
"""


class WindowsDeploymentRunner(WindowsProductionRunner):
    def _image_info(self, path):
        # Pool writes can change Identifier (2). File ownership remains bound to
        # the exact NTFS file key and the creation-time VirtualDiskId (14).
        return self._probe_image_info(path)

    def environment(self):
        return self._query(COMMON + "\nEnvironment | ConvertTo-Json -Depth 12 -Compress")

    def staging_pool(self, pool_id):
        """Observe only the exact known pool during explicit member attachment."""
        if not isinstance(pool_id, str) or not pool_id.strip():
            raise ProductionError("An exact recorded pool identity is required for staging observations.")
        return self._query(COMMON + "\n$wantedPoolId=" + ps_quote(pool_id) + r"""
$pools=@(Get-StoragePool | Where-Object {(Key $_.UniqueId) -eq (Key $wantedPoolId)})
if($pools.Count -eq 0){'null'; return}
$pool=One $pools 'exact known staging pool'
[pscustomobject]@{
    id=[string]$pool.UniqueId; name=[string]$pool.FriendlyName
    health=[string]$pool.HealthStatus
    operational=@($pool.OperationalStatus | ForEach-Object {[string]$_})
    read_only=$pool.IsReadOnly; primordial=$pool.IsPrimordial
    subsystem_ids=@($pool | Get-StorageSubSystem | ForEach-Object {[string]$_.UniqueId})
    members=@($pool | Get-PhysicalDisk | Sort-Object ObjectId | ForEach-Object {
        [pscustomobject]@{
            id=[string]$_.UniqueId; object_id=[string]$_.ObjectId
            device_id=[string]$_.DeviceId; bus=[string]$_.BusType
            health=[string]$_.HealthStatus
            operational=@($_.OperationalStatus | ForEach-Object {[string]$_})
            size=[uint64]$_.Size
        }
    })
    virtual_ids=@($pool | Get-VirtualDisk | ForEach-Object {[string]$_.UniqueId})
} | ConvertTo-Json -Depth 12 -Compress
""")

    def boot_time(self):
        return self._query(
            "$ErrorActionPreference='Stop'\n"
            "$os=@(Get-CimInstance Win32_OperatingSystem)\n"
            "if($os.Count -ne 1){throw 'Windows boot identity unavailable'}\n"
            "ConvertTo-Json -InputObject ($os[0].LastBootUpTime.ToUniversalTime().ToString('o')) -Compress"
        )

    def no_storage_jobs(self):
        # The same strict provider-job gate is also embedded immediately before
        # a human-authorized existing-volume access-path change.
        return self._query(QUIET_JOBS_QUERY) is True

    def _payload(self, plan, state):
        return (
            "\n$plan=ConvertFrom-Json " + ps_quote(json.dumps(plan))
            + "\n$ids=ConvertFrom-Json " + ps_quote(json.dumps(state["identities"])) + "\n"
            + "$proof=ConvertFrom-Json " + ps_quote(json.dumps(state.get("member_proof", {}))) + "\n"
        )

    def mutate(self, stage, plan, state):
        layout_for_plan(plan)
        return self._query(
            COMMON + self._payload(plan, state) + "$stage=" + ps_quote(stage) + "\n" + MUTATION,
            mutation=True,
        )

    def snapshot(self, plan, state):
        layout_for_plan(plan)
        return self._query(
            COMMON + self._payload(plan, state)
            + "\nSnapshot $plan $ids | ConvertTo-Json -Depth 12 -Compress"
        )

    def recovery_snapshot(self, plan, state):
        return self._query(
            COMMON + self._payload(plan, state) + r"""
$candidates=@(Get-StoragePool | Where-Object {
    -not $_.IsPrimordial -and (
        ($ids.pool_id -and (Key $_.UniqueId) -eq (Key $ids.pool_id)) -or
        [string]$_.FriendlyName -ceq [string]$plan.pool_name)
} | ForEach-Object {
    $pool=$_
    $capacity=$null
    if(@($pool | Get-VirtualDisk).Count -eq 0){
        try {$capacity=MirrorCapacity $pool $plan}
        catch {$capacity=@{query_error=[string]$_; supported=$false}}
    }
    [pscustomobject]@{
        id=[string]$pool.UniqueId; name=[string]$pool.FriendlyName; health=[string]$pool.HealthStatus
        mirror_capacity=$capacity
        member_ids=@($pool | Get-PhysicalDisk | ForEach-Object {[string]$_.UniqueId})
        mirrors=@($pool | Get-VirtualDisk | ForEach-Object {
            $v=$_
            [pscustomobject]@{
                id=[string]$v.UniqueId; name=[string]$v.FriendlyName
                resiliency=[string]$v.ResiliencySettingName; copies=$v.NumberOfDataCopies
                columns=$v.NumberOfColumns; provisioning=[string]$v.ProvisioningType
                size=$v.Size; health=[string]$v.HealthStatus
                disks=@($v | Get-Disk | ForEach-Object {
                    $disk=$_
                    [pscustomobject]@{
                        id=[string]$disk.UniqueId; style=[string]$disk.PartitionStyle
                        partitions=@($disk | Get-Partition | ForEach-Object {
                            [pscustomobject]@{
                                id=[string]$_.Guid; type=[string]$_.GptType; size=$_.Size
                                volumes=@($_ | Get-Volume | ForEach-Object {
                                    [pscustomobject]@{id=[string]$_.UniqueId; filesystem=[string]$_.FileSystem; health=[string]$_.HealthStatus}
                                })
                            }
                        })
                    }
                })
            }
        })
    }
})
ConvertTo-Json -InputObject @{
    ownership='UNPROVEN_OBSERVATIONS_ONLY'
    pool_candidates=$candidates
    automatic_replay_allowed=$false
} -Depth 15 -Compress
"""
        )

    def prove_images(self, members, previous):
        """Read native file/image identity and current path without adopting attachments."""
        return self._prove_images(members, previous, refresh=False)

    def rediscover_attachment(self, member, previous):
        """Fresh native path + stable UniqueId proof, without adopting a detach handle."""
        slot = str(member['slot'])
        return self._prove_images({slot: member}, {slot: previous}, refresh=False, rediscover=True)[slot]

    def validate_recovery_pool(self, plan, state, proof):
        from usb_array_manager.services.deployment_attachment_staging import verify_staging_pool
        layout = layout_for_plan(plan)
        observed = self.staging_pool(state['identities']['pool_id'])
        if observed is None:
            raise ProductionError('The discovered recovery pool disappeared.')
        ids = list(map(token, observed['virtual_ids']))
        if ids not in ([], [token(state['identities']['mirror_id'])]):
            raise ProductionError('Unexpected mirror in the existing recovery pool.')
        # The staging validator remains strict for original deployments. Recovery
        # separately proves the existing mirror ID before reusing member checks.
        stripped = dict(observed, virtual_ids=[])
        verify_staging_pool(dict(backend_plan=plan, source=dict(pool_id=state['identities']['pool_id'])),
                            state, proof, stripped, allow_empty_recovery=True)
        mirror = None
        if ids:
            mirrors = self.recovery_mirrors(state['identities']['pool_id'])
            if not isinstance(mirrors, list) or len(mirrors) != 1:
                raise ProductionError('Existing recovery mirror is ambiguous.')
            mirror = mirrors[0]
            if (token(mirror['id']) != token(state['identities']['mirror_id'])
                    or type(mirror['copies']) is not int or type(mirror['columns']) is not int or type(mirror['size']) is not int
                    or mirror['resiliency'] != layout.resiliency or mirror['copies'] != layout.copies or mirror['columns'] != layout.columns
                    or mirror['provisioning'] != 'Fixed' or mirror['size'] != plan['size']):
                raise ProductionError('Existing recovery mirror geometry changed.')
        return dict(pool=observed, mirror=mirror, volume=None)

    def recovery_mirrors(self, pool_id):
        """Read metadata without requiring a disk/volume from a partial mirror."""
        return self._query(COMMON + '\n$wantedPoolId=' + ps_quote(pool_id) + r"""
$pool=One @(Get-StoragePool | Where-Object {(Key $_.UniqueId) -eq (Key $wantedPoolId)}) 'existing recovery pool'
$rows=@($pool | Get-VirtualDisk | ForEach-Object {
    [pscustomobject]@{id=[string]$_.UniqueId; resiliency=[string]$_.ResiliencySettingName
        copies=[int]$_.NumberOfDataCopies; columns=[int]$_.NumberOfColumns
        provisioning=[string]$_.ProvisioningType; size=[uint64]$_.Size
        health=[string]$_.HealthStatus; operational=@($_.OperationalStatus | ForEach-Object {[string]$_})}
})
ConvertTo-Json -InputObject $rows -Depth 8 -Compress
""")

    def recovery_attach_jobs(self, plan, identities):
        from usb_array_manager.services.recovery_continuation import validate_attach_jobs
        if self.no_storage_jobs() is True:
            return dict(mode='QUIET', jobs=[])
        jobs = self._query(r"""
$ErrorActionPreference='Stop'
$rows=@(Get-StorageJob | ForEach-Object {
    $j=$_; $v=@(Get-VirtualDisk -StorageJob $j)
    [pscustomobject]@{id=[string]$j.UniqueId; object_id=[string]$j.ObjectId; name=[string]$j.Name
        state=[string]$j.JobState; operational=@($j.OperationalStatus | ForEach-Object {[string]$_})
        percent=$j.PercentComplete; error=$j.ErrorCode; description=$j.ErrorDescription
        background=$j.IsBackgroundTask; processed=$j.BytesProcessed; total=$j.BytesTotal
        mirrors=@($v | ForEach-Object {[pscustomobject]@{id=[string]$_.UniqueId
            pool_ids=@($_ | Get-StoragePool | ForEach-Object {[string]$_.UniqueId})}})}
})
ConvertTo-Json -InputObject $rows -Depth 8 -Compress
""")
        return validate_attach_jobs(jobs, plan, identities)

    def verify_recovered(self, member, result):
        """Reuse strict read-only post-replay proof before a later attachment."""
        from usb_array_manager.services.vhdx_log_recovery_windows import WindowsLogRecoveryRunner

        verifier = WindowsLogRecoveryRunner()
        try:
            verifier.verify_recovered(member, result)
        finally:
            verifier.close()

    def capture_attachment(self, member, previous):
        if member["path"] not in self.owned_attachments or member["path"] not in self.handles:
            raise ProductionError("Only this operation's proven attachment may refresh transient addresses.")
        deadline = time.monotonic() + 10
        while True:
            try:
                return self._prove_images({str(member["slot"]): member}, {str(member["slot"]): previous}, refresh=True)[str(member["slot"])]
            except AttachmentDiscoveryPending:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)

    def _prove_images(self, members, previous, *, refresh, rediscover=False):
        physical = self._query(
            "$ErrorActionPreference='Stop'\n"
            "@(Get-PhysicalDisk | ForEach-Object { [pscustomobject]@{ "
            "id=[string]$_.UniqueId; object_id=[string]$_.ObjectId; "
            "device_id=[string]$_.DeviceId; bus=[string]$_.BusType; health=[string]$_.HealthStatus; size=[uint64]$_.Size; can_pool=$_.CanPool } })"
            " | ConvertTo-Json -Depth 5 -Compress"
        )
        if not isinstance(physical, list):
            raise ProductionError("Current physical-disk inventory is untrusted.")
        result = {}
        for slot, member in members.items():
            self.assert_owned(member)
            if not self.is_attached(member["path"]):
                raise ProductionError("Production member is no longer attached.")
            handle = self._open_image(member["path"], info_only=True)
            try:
                buffer, length = C.create_unicode_buffer(1024), W.ULONG(2048)
                self._check(self.virtual.GetVirtualDiskPhysicalPath(handle, C.byref(length), buffer),
                            "Read deployed image backing identity")
            finally:
                self.kernel.CloseHandle(handle)
            expected = previous[slot]
            matches = [p for p in physical if token(p.get("id")) == token(expected["physical_unique_id"])]
            if refresh and not matches:
                raise AttachmentDiscoveryPending("Waiting for the exact newly attached Storage UniqueId.")
            if len(matches) != 1 or (
                (not refresh and not rediscover and token(matches[0]["object_id"]) != token(expected["physical_object_id"]))
                or token(buffer.value) != token(r"\\.\PhysicalDrive" + matches[0]["device_id"])
                or matches[0]["bus"].replace(" ", "") != "FileBackedVirtual"
                or matches[0]["health"] != "Healthy"
            ):
                raise ProductionError("Deployed file/native attachment/Storage UniqueId relationship changed.")
            if refresh or rediscover:
                if (token(expected["physical_unique_id"]) != token(member["virtual_identity"]["physical_unique_id"])
                    or not matches[0]["object_id"] or matches[0]["size"] != member["logical_bytes"]
                    or (refresh and token(self._physical_path(member["path"])) != token(buffer.value))):
                    raise ProductionError("New attachment ownership, size or native handle relationship is unproven.")
                result[slot] = dict(expected, physical_object_id=matches[0]["object_id"],
                                    physical_device_id=matches[0]["device_id"], disk_number=int(matches[0]["device_id"]),
                                    device_path=buffer.value, can_pool=matches[0]["can_pool"])
        return result


class AttachmentDiscoveryPending(ProductionError):
    pass
