import ctypes as C
import hashlib
import struct
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from usb_array_manager.services.production_windows import (
    CreateParameters,
    CreateV2,
    Guid,
    OpenParameters,
    WindowsProductionRunner,
    image_path,
    inspection_script,
)
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.vhdx_probe import (
    ELIGIBILITY_PROBE_BYTES,
    VhdxProbeSettings,
)

PATH = r"\\?\Volume{12345678-1234-1234-1234-123456789012}\USBArrayManager\slot1.vhdx"


class NativeProductionAdapterTests(unittest.TestCase):
    def runner(self):
        runner = object.__new__(WindowsProductionRunner)
        runner.kernel, runner.virtual = Mock(), Mock()
        runner.directories, runner.files, runner.handles, runner.owned_attachments = (
            {},
            {},
            {},
            set(),
        )
        runner.storage_type = Mock()  # Replaced by actual structure where marshalled.
        runner._enable_privilege = Mock()
        return runner

    def test_native_structures_match_windows_sdk_layout(self):
        self.assertEqual(C.sizeof(Guid), 16)
        self.assertEqual(CreateParameters.v2.offset, 8)
        self.assertEqual(C.sizeof(CreateV2), 120)
        self.assertEqual(C.sizeof(CreateParameters), 128)
        self.assertEqual(C.sizeof(OpenParameters), 28)

    def test_create_only_dynamic_vhdx_no_parent_source_and_no_overwrite(self):
        from usb_array_manager.services.production_windows import StorageType

        r = self.runner()
        r.storage_type = StorageType(
            3, Guid.parse("EC984AEC-A0F9-47E9-901F-71415A66345B")
        )
        r.directories[str(Path(PATH).parent)] = 1
        r.file_exists = Mock(return_value=False)
        r._file_handle = Mock(return_value=(222, {"file_index": 44}))
        identifier = str(uuid.uuid4())
        size = 17 * 1024**3
        r._image_info = Mock(
            return_value=dict(
                image_id=identifier,
                logical_bytes=size,
                dynamic=True,
                vhdx=True,
                attached=False,
            )
        )

        def create(*args):
            self.assertEqual(args[0]._obj.device_id, 3)
            self.assertEqual(args[1], PATH)
            self.assertEqual(args[2], 0)
            self.assertEqual(args[4], 0)  # No FULL_PHYSICAL_ALLOCATION.
            parameters = args[6]._obj
            self.assertEqual(parameters.version, 2)
            self.assertEqual(parameters.v2.maximum_size, size)
            self.assertEqual(parameters.v2.sector_size, 512)
            self.assertEqual(parameters.v2.physical_sector_size, 4096)
            self.assertEqual(parameters.v2.block_size, 0)
            self.assertIsNone(parameters.v2.source)
            self.assertIsNone(parameters.v2.parent)
            args[8]._obj.value = 777
            return 0

        r.virtual.CreateVirtualDisk.side_effect = create
        with patch("subprocess.run") as process:
            result = r.create(PATH, size, identifier)
            process.assert_not_called()
        self.assertTrue(result["dynamic"])
        self.assertEqual(result["image_id"], identifier)
        r.file_exists.return_value = True
        with self.assertRaises(ProductionError):
            r.create(PATH, size, identifier)
        self.assertEqual(r.virtual.CreateVirtualDisk.call_count, 1)

    def test_attachment_is_no_drive_letter_session_only_and_detach_uses_owned_handle(
        self,
    ):
        r = self.runner()
        r.assert_owned = Mock()
        r.is_attached = Mock(return_value=False)
        r._open_image = Mock(return_value=999)
        r._physical_path = Mock(return_value=r"\\.\PhysicalDrive17")
        r.virtual.AttachVirtualDisk.return_value = 0
        r.virtual.DetachVirtualDisk.return_value = 0
        r.attach({"path": PATH})
        arguments = r.virtual.AttachVirtualDisk.call_args.args
        self.assertEqual(arguments[0], 999)
        self.assertEqual(arguments[2], 2)  # NO_DRIVE_LETTER, not PERMANENT_LIFETIME.
        self.assertIn(PATH, r.owned_attachments)
        r.detach(PATH)
        r.virtual.DetachVirtualDisk.assert_called_once_with(999, 0, 0)
        self.assertNotIn(PATH, r.owned_attachments)
        r.is_attached.return_value = True
        with self.assertRaises(ProductionError):
            r.detach(PATH)  # Never detach an unexpected external attachment.

    def test_get_info_reads_native_logical_size_identifier_subtype_and_loaded_state(
        self,
    ):
        r = self.runner()
        r._open_image = Mock(return_value=999)
        identifier = uuid.uuid4()

        def query(handle, size, buffer, used):
            version = struct.unpack_from("<I", buffer, 0)[0]
            if version == 1:
                struct.pack_into("<Q", buffer, 8, 19 * 1024**3)
            elif version == 2:
                C.memmove(C.addressof(buffer) + 8, identifier.bytes_le, 16)
            elif version in {6, 7}:
                struct.pack_into("<I", buffer, 8, 3)
            elif version == 13:
                struct.pack_into("<I", buffer, 8, 0)
            return 0

        r.virtual.GetVirtualDiskInformation.side_effect = query
        info = r._image_info(PATH)
        self.assertEqual(info["logical_bytes"], 19 * 1024**3)
        self.assertEqual(info["image_id"], str(identifier))
        self.assertTrue(info["dynamic"] and info["vhdx"])
        self.assertFalse(info["attached"])
        r._open_image.assert_called_once_with(PATH, info_only=True)
        r.kernel.CloseHandle.assert_called_once_with(999)

    def test_authoritative_paths_reject_letters_networks_traversal_and_wrong_roles(
        self,
    ):
        self.assertEqual(str(image_path(PATH)), PATH)
        generated = PATH.replace(".vhdx", "-" + "a" * 32 + ".vhdx")
        self.assertEqual(str(image_path(generated)), generated)
        for suffix in ("-short", "-../foreign", "-" + "A" * 32):
            with self.assertRaises(ProductionError):
                image_path(PATH.replace(".vhdx", suffix + ".vhdx"))
        for path in (
            r"J:\USBArrayManager\slot1.vhdx",
            r"\\server\share\slot1.vhdx",
            PATH.replace("slot1", "slot5"),
            PATH.replace("USBArrayManager", "USBArrayManager\\.."),
            PATH.replace("slot1.vhdx", "other.vhdx"),
        ):
            with self.subTest(path=path), self.assertRaises(ProductionError):
                image_path(path)

    def test_file_guard_rejects_reparse_hardlinks_and_redirected_final_paths(self):
        for attrs, links, final_path in (
            (0x400, 1, PATH),
            (0, 2, PATH),
            (0, 1, PATH.replace("slot1", "slot2")),
        ):
            r = self.runner()
            r.kernel.CreateFileW.return_value = 123

            def info(handle, output):
                output._obj.attributes = attrs
                output._obj.links = links
                return True

            def final(handle, buffer, size, flags):
                buffer.value = final_path
                return len(final_path)

            r.kernel.GetFileInformationByHandle.side_effect = info
            r.kernel.GetFinalPathNameByHandleW.side_effect = final
            with (
                self.subTest(attrs=attrs, links=links),
                self.assertRaises(ProductionError),
            ):
                r._file_handle(PATH)
            self.assertEqual(
                r.kernel.CreateFileW.call_args.args[2], 3
            )  # No delete sharing.
            r.kernel.CloseHandle.assert_called_once_with(123)

    def test_shared_windows_query_is_readonly_and_handles_raw_disks_without_partition_query(
        self,
    ):
        paths = [PATH.replace("slot1", f"slot{s}") for s in range(1, 5)]
        script = inspection_script(paths)
        for forbidden in (
            "Initialize-Disk",
            "New-Partition",
            "Format-Volume",
            "New-StoragePool",
            "New-VirtualDisk",
            "Remove-Item",
            "Mount-DiskImage",
            "Dismount-DiskImage",
            "Set-Disk",
        ):
            self.assertNotIn(forbidden, script)
        self.assertIn("$disk.NumberOfPartitions", script)
        prefix = r"""
function Get-PhysicalDisk { [pscustomobject]@{UniqueId='virtual1';DeviceId='5';ObjectId='object1';BusType='File Backed Virtual';Size=18253611008;HealthStatus='Healthy';CanPool=$true;CannotPoolReason=@()} }
function Get-DiskImage { param($ImagePath) [pscustomobject]@{ImagePath=$ImagePath;Size=18253611008;DevicePath='\\.\PhysicalDrive5';Attached=$true;StorageType='VHDX'} }
function Get-Disk { param([Parameter(ValueFromPipeline=$true)]$InputObject) process { [pscustomobject]@{Number=5;Size=18253611008;UniqueId='virtual1';BusType='File Backed Virtual';HealthStatus='Healthy';PartitionStyle='RAW';NumberOfPartitions=0;IsSystem=$false;IsBoot=$false;IsOffline=$false;IsReadOnly=$false} } }
"""
        # Every storage getter is synthetic; no image or physical disk is touched.
        runner = WindowsProductionRunner()
        self.addCleanup(runner.close)
        rows = runner._query(prefix + script)
        self.assertEqual(len(rows), 4)
        self.assertTrue(
            all(
                r["partition_count"] == 0 and r["partition_style"] == "RAW"
                for r in rows
            )
        )
        self.assertTrue(all(r["physical"][0]["can_pool"] is True for r in rows))

    def test_frozen_probe_backend_and_formatting_sources_unchanged(self):
        root = Path(__file__).resolve().parents[1] / "src/usb_array_manager/services"
        expected = {
            # v0.8.2 adds observation decorators to two existing VHDX guards.
            # Their checks and all storage commands retain their v0.8.1 bodies.
            "vhdx_probe.py": "750A91301FB4123B0B22CB294A7C64C1A960242DDB410EB6BFAC7B5D3A3E6192",
            # Simultaneous native detach ownership and durable member receipts.
            # Creation, 8192 MiB sizing and CanPool behavior remain pinned.
            "vhdx_together.py": "41E0D9921D77F65283C13D6CA684801538DCB8142F3B30E0FC8CA7E446B06892",
            "raid_backend.py": "4B9E2E567AB9A90D4D1DA6D1F2FCB97531F1A2C721FD505B1D791AC666D69F8D",
            "host_preparation.py": "F13E0AF06AE42DB793BBE7C3880F6A47096A1FFB7411BA10B2C6BB5834F6BAF8",
        }
        # v0.8.3 adds durable receipts, cleanup gating and final host reinspection.
        # Pin the reviewed source bytes, including the lifecycle and logging
        # boundaries; other backend/host-formatting checkpoints are unchanged.
        for name, sha in expected.items():
            self.assertEqual(
                hashlib.sha256((root / name).read_bytes()).hexdigest().upper(),
                sha,
                name,
            )
        self.assertEqual(ELIGIBILITY_PROBE_BYTES, 8192 * 1024**2)
        self.assertEqual(VhdxProbeSettings().vhdx_size_bytes, 8192 * 1024**2)

    def test_production_code_has_no_diskpart_delete_pool_or_format_dispatch(self):
        root = Path(__file__).resolve().parents[1] / "src/usb_array_manager/services"
        source = "\n".join(
            (root / name).read_text()
            for name in ("production_vhdx.py", "production_windows.py")
        )
        for forbidden in (
            "Format-Volume",
            "Initialize-Disk",
            "New-Partition",
            "New-StoragePool",
            "New-VirtualDisk",
            "Register-ScheduledTask",
            ".unlink(",
            "shutil.rmtree",
            "diskpart.exe",
        ):
            self.assertNotIn(forbidden, source)
