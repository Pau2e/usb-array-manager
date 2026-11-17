"""Exact existing-volume access; mutation is invoked only by GUI authorization."""
import re

from usb_array_manager.services.production_vhdx import ProductionError, token
from usb_array_manager.services.production_windows import ps_quote
from usb_array_manager.services.storage_deployment import verify_observation
from usb_array_manager.services.storage_deployment_windows import COMMON, QUIET_JOBS_QUERY


ACCESS_HELPERS = r"""
function LogicalDrivePaths { return @([Environment]::GetLogicalDrives()) }
function LetterOccupants($letter) {
    $path=([string]$letter).ToUpperInvariant()+':\'
    $rows=@()
    foreach($v in @(Get-Volume)){
        if(([string]$v.DriveLetter).ToUpperInvariant() -ceq $letter){
            $rows+=@{kind='volume'; id=[string]$v.UniqueId; address=$path}
        }
    }
    # Partition metadata can reserve letters even when no mounted volume exists.
    foreach($p in @(Get-Partition)){
        if(([string]$p.DriveLetter).ToUpperInvariant() -ceq $letter -or
           @($p.AccessPaths | Where-Object {[string]$_ -ieq $path}).Count -gt 0){
            $rows+=@{kind='partition'; id=[string]$p.Guid; address=$path}
        }
    }
    foreach($p in @(Get-PSDrive -PSProvider FileSystem)){
        if(([string]$p.Name).ToUpperInvariant() -ceq $letter){
            $rows+=@{kind='psdrive'; id=[string]$p.Name; address=[string]$p.Root}
        }
    }
    foreach($d in @(Get-CimInstance Win32_LogicalDisk)){
        if(([string]$d.DeviceID).ToUpperInvariant() -ceq ($letter+':')){
            $rows+=@{kind='logical_disk'; id=[string]$d.DeviceID; address=[string]$d.ProviderName}
        }
    }
    foreach($p in @(LogicalDrivePaths)){
        if([string]$p -ieq $path){$rows+=@{kind='dos_drive'; id=$path; address=$path}}
    }
    return @($rows | Sort-Object kind,id,address)
}
function ProvenAccessSnapshot {
    $layout=LayoutProfile $plan
    AssertOtherPools $plan $ids.pool_id
    $s=Snapshot $plan $ids
    $v=$s.volume
    $part=One @($s.partitions) 'existing final partition'
    if($s.disk.style -cne 'GPT' -or $null -eq $v -or $v.filesystem -cne 'NTFS' -or
       $v.health -cne 'Healthy' -or -not (SameIds @($v.operational) @('OK')) -or
       $v.label -cne $plan.label -or (Key $v.id) -cne (Key $ids.volume_id) -or
       (Key $v.partition_id) -cne (Key $ids.partition_id) -or
       [uint64]$v.size -lt ([uint64]$part.size-268435456) -or
       [uint64]$v.size -gt [uint64]$part.size -or [uint64]$v.free -gt [uint64]$v.size -or
       [uint64]$s.mirror.footprint -lt ($layout.copies*[uint64]$plan.size) -or
       [uint64]$s.mirror.footprint -gt [uint64](($plan.members.PSObject.Properties |
           ForEach-Object {[uint64]$_.Value.logical_bytes} | Measure-Object -Sum).Sum)){
        throw 'Existing healthy NTFS identity/geometry is unproven; access change forbidden'
    }
    return $s
}
function ExactAccessPartition {
    $pool=ResolvePool $plan $ids
    $mirror=ResolveMirror $plan $ids $pool
    $disk=ResolveDisk $plan $ids $mirror
    $part=ResolvePartition $disk $ids
    $vol=ResolveVolume $part $ids
    if($null -eq $vol.Size -or $null -eq $vol.SizeRemaining -or
       [string]$vol.FileSystem -cne 'NTFS' -or [string]$vol.HealthStatus -cne 'Healthy' -or
       -not (SameIds @($vol.OperationalStatus | ForEach-Object {[string]$_}) @('OK')) -or
       [string]$vol.FileSystemLabel -cne [string]$plan.label -or
       -not (EmptyDriveLetter $vol.DriveLetter) -or -not (EmptyDriveLetter $part.DriveLetter)){
        throw 'Target volume changed or already has a drive letter; no reassignment'
    }
    return $part
}
function EmptyDriveLetter($value) {
    return ($null -eq $value -or [string]$value -ceq '' -or [string]$value -ceq [string][char]0)
}
"""

LETTER_QUERY = "\nConvertTo-Json -InputObject @(LetterOccupants $letter) -Depth 5 -Compress"
RESTORE_QUERY = r"""
$before=ProvenAccessSnapshot
$part=ExactAccessPartition
$quiet=& {
""" + QUIET_JOBS_QUERY + r"""
}
if(($quiet | ConvertFrom-Json) -ne $true){throw 'Active or unknown storage jobs block volume access restoration'}
if(@(LetterOccupants $letter).Count -ne 0){throw 'Preferred drive letter is occupied; never steal it'}
$null=ProvenAccessSnapshot
$part=ExactAccessPartition
Set-Partition -InputObject $part -NewDriveLetter ([char]$letter) -ErrorAction Stop
$after=ProvenAccessSnapshot
if(([string]$after.volume.letter).ToUpperInvariant() -cne $letter){throw 'Assigned letter is not proven on the original volume'}
@{changed=$true; letter=$letter; volume_id=[string]$after.volume.id; snapshot=$after} |
    ConvertTo-Json -Depth 12 -Compress
"""


def _letter(value):
    return value.upper() if isinstance(value, str) and re.fullmatch('[A-Za-z]', value) else ''


def access_snapshot(runner, plan, deployment, *, live=None):
    """Read-only availability; an existing different letter is retained."""
    live = runner.snapshot(plan, deployment) if live is None else live
    verify_observation(plan, deployment, live, 'FINAL_VERIFIED', require_drive_letter=False)
    preferred = _letter((deployment.get('observed') or {}).get('volume', {}).get('letter'))
    current = _letter(live['volume']['letter'])
    if live['volume']['letter'] and not current:
        raise ProductionError('Current volume letter is malformed.')
    target = current or preferred
    occupants = []
    if not current and preferred:
        occupants = runner._query(ACCESS_HELPERS + '\n$letter=' + ps_quote(preferred) + LETTER_QUERY)
        if not isinstance(occupants, list) or any(
                not isinstance(row, dict) or set(row) != {'kind', 'id', 'address'}
                or any(not isinstance(value, str) for value in row.values()) for row in occupants):
            raise ProductionError('Drive-letter ownership evidence is unavailable.')
    return dict(preferred_letter=preferred, current_letter=current, target_letter=target,
                letter_occupant=occupants, available=bool(current or (preferred and not occupants)), live=live)


def restore_letter(runner, plan, deployment, letter):
    """Caller must already have fresh explicit human authorization and intent."""
    requested = _letter(letter)
    if not requested or requested != letter:
        raise ProductionError('A reviewed uppercase drive letter is required.')
    observed = access_snapshot(runner, plan, deployment)
    if observed['current_letter']:
        if observed['current_letter'] != requested:
            raise ProductionError('An existing final volume letter must not be reassigned.')
        return dict(changed=False, letter=requested, volume_id=observed['live']['volume']['id'], snapshot=observed['live'])
    if observed['preferred_letter'] != requested or not observed['available']:
        raise ProductionError('The original preferred drive letter is missing or occupied.')
    if runner.no_storage_jobs() is not True:
        raise ProductionError('Active or unknown storage jobs block volume access restoration.')
    result = runner._query(COMMON + runner._payload(plan, deployment) + ACCESS_HELPERS
                           + '\n$letter=' + ps_quote(requested) + '\n' + RESTORE_QUERY, mutation=True)
    if (not isinstance(result, dict) or result.get('changed') is not True or result.get('letter') != requested
            or token(result.get('volume_id')) != token(deployment['identities']['volume_id'])):
        raise ProductionError('Volume access command returned unproven evidence.')
    verify_observation(plan, deployment, result['snapshot'], 'FINAL_VERIFIED')
    if _letter(result['snapshot']['volume']['letter']) != requested:
        raise ProductionError('The authorized letter was not proven on the existing volume.')
    return result
