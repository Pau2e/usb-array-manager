"""Exact, read-only VHDX evidence used at temporary performance write boundaries.

No disk-number fallback: native file/UUID evidence and the current Storage
image-to-disk association must agree. The caller supplies any write commands.
"""

from __future__ import annotations

import json

VHDX_IMAGE_ID_KIND = "VHDX_VIRTUAL_DISK_ID"

IDENTITY_FIELDS = (
    "path",
    "image_id",
    "file_volume",
    "file_index",
    "logical_bytes",
    "disk_unique_id",
    "disk_object_id",
    "physical_object_id",
)

# Native stable VHDX ID, size and file identity evidence stays inside the
# dispatch process so a Python-side observation cannot authorize a later
# PowerShell mutation by a cached disk number.
NATIVE_SOURCE = r"""
using System;
using System.IO;
using System.Text;
using System.Runtime.InteropServices;
public static class UamWriteTarget {
    [StructLayout(LayoutKind.Sequential)] struct StorageType { public uint Type; public Guid Vendor; }
    [StructLayout(LayoutKind.Sequential)] struct OpenParameters { public uint Version; public int InfoOnly, ReadOnly; public Guid Resiliency; }
    [StructLayout(LayoutKind.Sequential)] struct FileInfo {
        public uint Attributes; public System.Runtime.InteropServices.ComTypes.FILETIME Created, Accessed, Written;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }
    public class Evidence {
        public string path, image_id, device_path;
        public ulong file_volume, file_index, logical_bytes;
    }
    [DllImport("virtdisk.dll", CharSet=CharSet.Unicode)] static extern uint OpenVirtualDisk(ref StorageType type, string path, uint access, uint flags, ref OpenParameters parameters, out IntPtr handle);
    [DllImport("virtdisk.dll")] static extern uint GetVirtualDiskInformation(IntPtr handle, ref uint size, IntPtr buffer, out uint used);
    [DllImport("virtdisk.dll", CharSet=CharSet.Unicode)] static extern uint GetVirtualDiskPhysicalPath(IntPtr handle, ref uint size, StringBuilder path);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool GetFileInformationByHandle(IntPtr handle, out FileInfo info);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern uint GetFinalPathNameByHandle(IntPtr handle, StringBuilder path, uint size, uint flags);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    static void Check(uint error) { if(error != 0) throw new IOException("VHDX identity query failed: " + error); }
    static byte[] Info(IntPtr handle, int version) {
        IntPtr buffer=Marshal.AllocHGlobal(256);
        try {
            Marshal.WriteInt32(buffer, version); uint size=256, used;
            Check(GetVirtualDiskInformation(handle, ref size, buffer, out used));
            byte[] bytes=new byte[256]; Marshal.Copy(buffer, bytes, 0, bytes.Length); return bytes;
        } finally { Marshal.FreeHGlobal(buffer); }
    }
    public static Evidence Read(string path) {
        using(var file=new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite)) {
            FileInfo info;
            if(!GetFileInformationByHandle(file.SafeFileHandle.DangerousGetHandle(), out info)) throw new IOException("File identity unavailable");
            if((info.Attributes & 0x410) != 0 || info.Links != 1) throw new IOException("Unexpected VHDX file type or hard links");
            var final=new StringBuilder(32768);
            uint length=GetFinalPathNameByHandle(file.SafeFileHandle.DangerousGetHandle(), final, 32768, 1);
            if(length == 0 || length >= 32768) throw new IOException("Final Volume GUID path unavailable");
            var type=new StorageType { Type=3, Vendor=new Guid("EC984AEC-A0F9-47E9-901F-71415A66345B") };
            var parameters=new OpenParameters { Version=2, InfoOnly=1, ReadOnly=1 };
            IntPtr handle; Check(OpenVirtualDisk(ref type, final.ToString(), 0, 0, ref parameters, out handle));
            try {
                if(BitConverter.ToUInt32(Info(handle,6),8) != 3 || BitConverter.ToUInt32(Info(handle,7),8) != 3) throw new IOException("Expected dynamic VHDX");
                // VHDX requires GET_VIRTUAL_DISK_INFO_VIRTUAL_DISK_ID (14).
                // Identifier (2) reflects DataWriteGuid and can change on writes.
                // https://github.com/microsoft/go-winio/blob/main/vhd/vhd.go
                byte[] id=new byte[16]; Array.Copy(Info(handle,14),8,id,0,16);
                var uuid=new Guid(id); if(uuid == Guid.Empty) throw new IOException("VHDX UUID unavailable");
                var physical=new StringBuilder(1024); uint size=2048;
                Check(GetVirtualDiskPhysicalPath(handle, ref size, physical));
                return new Evidence { path=final.ToString(), image_id=uuid.ToString(), device_path=physical.ToString(),
                    file_volume=info.Volume, file_index=((ulong)info.IndexHigh << 32) | info.IndexLow,
                    logical_bytes=BitConverter.ToUInt64(Info(handle,1),8) };
            } finally { CloseHandle(handle); }
        }
    }
}
"""


GUARD_FUNCTIONS = r"""
function IdentityKey($value) {
    $text=([string]$value).Trim(); $guid=[guid]::Empty
    if([guid]::TryParse($text,[ref]$guid)){return $guid.ToString().ToUpperInvariant()}
    return $text.ToUpperInvariant()
}
function RequireIdentity($value) {
    $key=IdentityKey $value
    if(-not $key -or $key -in @('UNKNOWN','NONE','NULL','00000000-0000-0000-0000-000000000000')){throw 'Missing exact VHDX identity evidence'}
    return $key
}
function Read-NativeTarget($path) { [UamWriteTarget]::Read($path) }
function Assert-VhdxTarget {
    param([switch]$RequireRaw, [switch]$RequireVolume, [string]$Stage='identity-revalidation')
    $native=Read-NativeTarget $request.path
    if($native.path -notmatch '^\\\\\?\\Volume\{[0-9a-fA-F-]{36}\}\\' -or
       $native.device_path -notmatch '^\\\\\.\\PhysicalDrive[0-9]+$'){throw 'Authoritative VHDX mapping unavailable'}
    $null=RequireIdentity $native.image_id
    if($null -eq $native.file_volume -or $native.file_index -le 0 -or $native.logical_bytes -le 0){throw 'Native VHDX identity unavailable'}
    $images=@(Get-DiskImage -ImagePath $native.path -ErrorAction Stop)
    if($images.Count -ne 1 -or $images[0].Attached -ne $true -or
       [string]$images[0].StorageType -notin @('VHDX','3') -or
       $images[0].DevicePath -ine $native.device_path){throw 'Exact VHDX image mapping missing, changed or ambiguous'}
    $alias=Read-NativeTarget $images[0].ImagePath
    if($alias.path -ine $native.path -or $alias.file_volume -ne $native.file_volume -or
       $alias.file_index -ne $native.file_index -or $alias.image_id -ine $native.image_id){throw 'VHDX image path identity changed'}
    $disks=@($images[0] | Get-Disk -ErrorAction Stop)
    if($disks.Count -ne 1){throw 'VHDX backing disk relationship is ambiguous'}
    $disk=$disks[0]; $unique=RequireIdentity $disk.UniqueId; $object=RequireIdentity $disk.ObjectId
    $peers=@(Get-Disk -ErrorAction Stop | Where-Object { (IdentityKey $_.UniqueId) -eq $unique })
    if($peers.Count -ne 1 -or (IdentityKey $peers[0].ObjectId) -ne $object -or $peers[0].Number -ne $disk.Number -or
       $native.device_path -ine ('\\.\PhysicalDrive'+$disk.Number) -or
       [string]$disk.BusType -ne 'File Backed Virtual' -or $disk.Size -ne $native.logical_bytes -or
       $images[0].Size -ne $native.logical_bytes -or $disk.IsBoot -ne $false -or
       $disk.IsSystem -ne $false -or $disk.IsReadOnly -ne $false -or $disk.IsOffline -ne $false -or
       [string]$disk.HealthStatus -notin @('Healthy','OK')){throw 'Exact File Backed Virtual disk identity/safety proof failed (missing, conflicting or ambiguous)'}
    $physical=@(Get-PhysicalDisk -ErrorAction Stop | Where-Object { (IdentityKey $_.UniqueId) -eq $unique })
    if($physical.Count -ne 1 -or [string]$physical[0].BusType -ne 'File Backed Virtual' -or
       $physical[0].Size -ne $native.logical_bytes -or [string]$physical[0].HealthStatus -notin @('Healthy','OK')){throw 'PhysicalDisk identity is missing, conflicting or ambiguous'}
    $physicalObject=RequireIdentity $physical[0].ObjectId
    $evidence=[ordered]@{path=$native.path; image_id=(IdentityKey $native.image_id); image_id_kind='VHDX_VIRTUAL_DISK_ID'; file_volume=$native.file_volume;
        file_index=$native.file_index; logical_bytes=$native.logical_bytes; disk_unique_id=$unique;
        disk_object_id=$object; physical_object_id=$physicalObject; disk_number=$disk.Number;
        partition_guid=$null; volume_path=$null}
    # UniqueId persists across provider instances; ObjectId identifies only the
    # current provider instance. Require it above, without treating it as a
    # persistent identifier (as with disk numbers).
    foreach($field in @('path','image_id','image_id_kind','file_volume','file_index','logical_bytes','disk_unique_id')) {
        if($null -ne $request.expected.$field -and
           (IdentityKey $request.expected.$field) -ne (IdentityKey $evidence[$field])){
            $detail=[ordered]@{stage=$Stage; field=$field; expected=$request.expected.$field;
                observed=$evidence[$field]; expected_key=(IdentityKey $request.expected.$field);
                observed_key=(IdentityKey $evidence[$field]); path=$native.path} | ConvertTo-Json -Compress
            throw "VHDX target identity changed: $field; $detail"
        }
    }
    if($RequireRaw -and ([string]$disk.PartitionStyle -ne 'RAW' -or $disk.NumberOfPartitions -ne 0 -or
       $physical[0].CanPool -ne $true)){throw 'Refusing to initialize an unproven raw pool-eligible VHDX'}
    $partition=$null
    if($request.expected.partition_guid) {
        $parts=@($disk | Get-Partition -ErrorAction Stop | Where-Object { (IdentityKey $_.Guid) -eq (IdentityKey $request.expected.partition_guid) })
        if($parts.Count -ne 1 -or $parts[0].DiskNumber -ne $disk.Number -or
           (IdentityKey $parts[0].GptType) -ne 'EBD0A0A2-B9E5-4433-87C0-68B6B72699C7' -or $parts[0].IsBoot -ne $false -or
           $parts[0].IsSystem -ne $false){throw 'Exact VHDX partition changed or is ambiguous'}
        $partition=$parts[0]; $evidence.partition_guid=RequireIdentity $partition.Guid
        if($RequireVolume -or $request.expected.volume_path) {
            $volumes=@($partition | Get-Volume -ErrorAction Stop)
            if($volumes.Count -ne 1 -or $volumes[0].Path -notmatch '^\\\\\?\\Volume\{[0-9a-fA-F-]{36}\}\\$' -or
               [string]$volumes[0].FileSystem -ne 'NTFS' -or [string]$volumes[0].HealthStatus -ne 'Healthy') {throw 'Exact VHDX NTFS volume unproven'}
            $evidence.volume_path=[string]$volumes[0].Path
            if($request.expected.volume_path -and $evidence.volume_path -ine $request.expected.volume_path){throw 'VHDX benchmark volume changed'}
        }
    } elseif($RequireVolume){throw 'Missing VHDX benchmark partition identity'}
    # Cover changes during the Storage queries. Numbers are only current links.
    $last=Read-NativeTarget $request.path
    if($last.image_id -ine $native.image_id -or $last.file_volume -ne $native.file_volume -or
       $last.file_index -ne $native.file_index -or $last.device_path -ine $native.device_path){throw 'VHDX mapping became stale during revalidation'}
    return [pscustomobject]@{Disk=$disk; Partition=$partition; Evidence=[pscustomobject]$evidence}
}
"""


def guarded_script(path: str, expected: dict, operation: str) -> str:
    """Run final assertions and the supplied operation in the same process.

    A read-only file pin prevents replacement during this dispatch. It is not
    cleanup ownership and is deliberately released before existing cleanup runs.
    """
    payload = json.dumps({"path": str(path), "expected": expected}).replace("'", "''")
    native = "\n".join(line.strip() for line in NATIVE_SOURCE.splitlines())
    guards = "\n".join(line.strip() for line in GUARD_FUNCTIONS.splitlines())
    return (
        "Add-Type -TypeDefinition @'\n"
        + native
        + "\n'@ -ErrorAction Stop\n"
        + "$request='"
        + payload
        + "'|ConvertFrom-Json\n"
        + guards
        + "\n$pin=[IO.File]::Open($request.path,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::ReadWrite)\n"
        + "try {\n"
        + operation
        + "\n} finally { $pin.Dispose() }\n"
    )
