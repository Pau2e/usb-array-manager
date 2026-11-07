"""Select the stable VHDX namespace without changing legacy production receipts."""

import struct
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

from usb_array_manager.services.production_windows import WindowsProductionRunner
from usb_array_manager.services.vhdx_write_target import NATIVE_SOURCE, VHDX_IMAGE_ID_KIND


class VhdxIdentityNamespaceTests(unittest.TestCase):
    def setUp(self):
        self.stable = "22199750-8a32-4216-a154-9f86f26b3506"
        self.written = "dfb305d2-dfb9-4c10-be53-5fd5f87c255f"
        self.path = "simulated.vhdx"
        self.handle = object()
        self.runner = object.__new__(WindowsProductionRunner)
        self.runner.handles = {self.path: self.handle}
        self.runner.kernel = SimpleNamespace(CloseHandle=Mock(return_value=True))
        self.runner._open_image = Mock(side_effect=AssertionError("Retained handle must be used"))
        self.info_ids = {2: self.written, 14: self.stable}

        def info(handle, version):
            self.assertIs(handle, self.handle)
            data = bytearray(256)
            if version in self.info_ids:
                data[8:24] = uuid.UUID(self.info_ids[version]).bytes_le
            elif version == 1:
                struct.pack_into("<Q", data, 8, 8192 * 1024**2)
            else:
                struct.pack_into("<I", data, 8, {6: 3, 7: 3, 13: 1}[version])
            return bytes(data)

        self.runner._info = Mock(side_effect=info)

    def test_probe_reads_virtual_disk_id_14_even_when_identifier_2_differs(self):
        result = self.runner._probe_image_info(self.path)
        self.assertEqual(result["image_id"], self.stable)
        self.assertEqual(result["image_id_kind"], VHDX_IMAGE_ID_KIND)
        self.assertTrue(result["attached"])
        versions = [call.args[1] for call in self.runner._info.call_args_list]
        self.assertIn(14, versions)
        self.assertNotIn(2, versions)
        self.assertIn("Array.Copy(Info(handle,14),8,id,0,16)", NATIVE_SOURCE)
        self.assertNotIn("Array.Copy(Info(handle,2)", NATIVE_SOURCE)

    def test_write_identifier_change_does_not_change_probe_identity(self):
        before = self.runner._probe_image_info(self.path)
        self.info_ids[2] = str(uuid.uuid4())
        after = self.runner._probe_image_info(self.path)
        self.assertEqual(after, before)

    def test_real_virtual_disk_id_change_is_preserved_for_conflict_checks(self):
        before = self.runner._probe_image_info(self.path)
        self.info_ids[14] = str(uuid.uuid4())
        self.assertNotEqual(self.runner._probe_image_info(self.path)["image_id"], before["image_id"])

    def test_existing_production_reader_preserves_its_original_namespace(self):
        result = self.runner._image_info(self.path)
        self.assertEqual(result["image_id"], self.written)
        self.assertNotIn("image_id_kind", result)
        self.assertNotIn(14, [call.args[1] for call in self.runner._info.call_args_list])

    def test_missing_stable_id_query_never_falls_back_to_identifier_2(self):
        read = self.runner._info.side_effect

        def missing(handle, version):
            if version == 14:
                raise OSError("Stable VHDX identity unavailable")
            return read(handle, version)

        self.runner._info.side_effect = missing
        with self.assertRaisesRegex(OSError, "Stable VHDX"):
            self.runner._probe_image_info(self.path)
        self.assertNotIn(2, [call.args[1] for call in self.runner._info.call_args_list])

    def test_temporary_info_handle_is_closed_when_query_fails(self):
        self.runner.handles.clear()
        self.runner._open_image.side_effect = None
        self.runner._open_image.return_value = self.handle
        self.runner._info.side_effect = OSError("Unavailable")
        with self.assertRaises(OSError):
            self.runner._probe_image_info(self.path)
        self.runner._open_image.assert_called_once_with(self.path, info_only=True)
        self.runner.kernel.CloseHandle.assert_called_once_with(self.handle)


if __name__ == "__main__":
    unittest.main()
