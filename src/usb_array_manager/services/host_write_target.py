"""Read-only authorization for temporary writes on a physical USB volume.

The immutable device/volume snapshot is the one shown before confirmation.
Letters and disk numbers are observations, never saved identity anchors.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
from pathlib import Path

from usb_array_manager.services.application_logging import logged_operation, run_logged, safety_failure

from usb_array_manager.models.storage_device import StorageDevice
from usb_array_manager.services.benchmark import BenchmarkSafetyError
from usb_array_manager.services.physical_identity import reconcile_physical
from usb_array_manager.services.windows_cim import detect_usb_storage_devices

VOLUME_GUID = re.compile(
    r"\\\\\?\\Volume\{[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\}\\", re.IGNORECASE
)


def volume_link_script(device: StorageDevice, volume: str) -> str:
    """Corroborate the fresh physical proof using the volume's actual extents."""
    evidence = {
        "volume": volume,
        "pnp": device.pnp_device_id,
        "serial": device.serial_number,
        "storage": device.storage_unique_id,
        "filesystem": next(
            v.filesystem
            for v in device.host_volumes
            if (v.identity or "").casefold() == volume.casefold()
        ),
    }
    payload = base64.b64encode(json.dumps(evidence).encode("utf-8")).decode("ascii")
    return (
        "$ErrorActionPreference='Stop'; $e=[Text.Encoding]::UTF8.GetString("
        f"[Convert]::FromBase64String('{payload}'))|ConvertFrom-Json;\n"
        + VOLUME_LINK_SCRIPT
    )


VOLUME_LINK_SCRIPT = r"""
function Norm($s) { ([string]$s).Trim().ToUpperInvariant() }
$v=@(Get-Volume -FilePath $e.volume -ErrorAction Stop)
if($v.Count -ne 1 -or $v[0].Path -ine $e.volume -or
   $v[0].FileSystem -ine $e.filesystem -or -not $v[0].ObjectId) { throw 'Volume identity changed' }
$p=@($v[0] | Get-Partition -ErrorAction Stop)
$d=@($p | Get-Disk -ErrorAction Stop)
if($p.Count -ne 1 -or $d.Count -ne 1 -or $d[0].BusType -ne 'USB' -or
   $d[0].IsSystem -ne $false -or $d[0].IsBoot -ne $false -or
   $d[0].IsReadOnly -ne $false -or $d[0].IsOffline -ne $false) { throw 'USB volume relationship/safety unproven' }
# A number is used only to join this live association back to its strong identity.
$w=@(Get-CimInstance Win32_DiskDrive -ErrorAction Stop | Where-Object { $_.Index -eq $d[0].Number })
if($w.Count -ne 1 -or (Norm $w[0].PNPDeviceID) -ne (Norm $e.pnp) -or
   (Norm $w[0].SerialNumber) -ne (Norm $e.serial)) { throw 'Volume belongs to another physical device' }
if($e.storage) {
    $s=@(Get-PhysicalDisk -ErrorAction Stop | Where-Object { [string]$_.DeviceId -eq [string]$d[0].Number })
    if($s.Count -ne 1 -or (Norm $s[0].UniqueId) -ne (Norm $e.storage)) { throw 'Storage identity changed' }
}
'PROVEN'
"""


def _assert_volume_link(device: StorageDevice, volume: str) -> None:
    encoded = base64.b64encode(
        volume_link_script(device, volume).encode("utf-16-le")
    ).decode("ascii")
    result = run_logged(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            encoded,
        ],
        capture_output=True,
        timeout=30,
        check=False,
    )
    if (
        result.returncode
        or result.stdout.decode("utf-8-sig", errors="replace").strip() != "PROVEN"
    ):
        raise BenchmarkSafetyError(
            "Exact USB physical-to-volume relationship is unproven; no write authorized."
        )


class HostWriteTarget:
    def __init__(self, expected: StorageDevice) -> None:
        self.expected = expected
        if not expected.drive_letters:
            raise BenchmarkSafetyError("No authorized mounted USB volume.")
        matches = [
            v
            for v in expected.host_volumes
            if (v.drive_letter or "").casefold() == expected.drive_letters[0].casefold()
        ]
        if len(matches) != 1 or not VOLUME_GUID.fullmatch(matches[0].identity or ""):
            raise BenchmarkSafetyError(
                "Exact USB Volume GUID evidence is missing or ambiguous; review the target again."
            )
        self.volume = matches[0]
        self.root = Path(self.volume.identity)

    @logged_operation
    @safety_failure("write_target_revalidation_failed", precondition="host_write_target")
    def revalidate(self) -> None:
        try:
            devices = detect_usb_storage_devices()
            proof = reconcile_physical(self.expected.slot or 0, self.expected, devices)
            current = proof.target
            if current is None:
                raise BenchmarkSafetyError(
                    "USB target changed or is ambiguous: " + proof.reason
                )
            volumes = [
                v
                for v in current.host_volumes
                if (v.identity or "").casefold() == self.volume.identity.casefold()
            ]
            owners = [
                v
                for d in devices
                for v in d.host_volumes
                if (v.identity or "").casefold() == self.volume.identity.casefold()
            ]
            if (
                len(volumes) != 1
                or len(owners) != 1
                or not self.volume.filesystem
                or (volumes[0].filesystem or "").casefold()
                != self.volume.filesystem.casefold()
            ):
                raise BenchmarkSafetyError(
                    "Authorized USB volume changed, disappeared or has ambiguous ownership."
                )
            # Check the actual volume -> partition -> disk association, rather than
            # trusting inventory's drive-letter association on its own.
            _assert_volume_link(current, self.volume.identity)
        except BenchmarkSafetyError:
            raise
        except Exception as error:
            raise BenchmarkSafetyError(
                f"USB target proof unavailable; no write authorized: {error}"
            ) from error
