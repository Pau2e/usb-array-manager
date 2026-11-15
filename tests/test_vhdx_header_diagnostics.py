"""Synthetic header observations: no native VHDX APIs or storage mutation."""

import json
import struct
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from usb_array_manager.services.vhdx_header_diagnostics import (
    HEADER_BYTES, HEADER_OFFSETS, MIB, crc32c, inspect_vhdx_headers,
)


def header(sequence, log_guid=None, *, version=1, log_version=0, offset=MIB, length=MIB):
    value = bytearray(HEADER_BYTES)
    value[:4] = b"head"
    struct.pack_into("<Q", value, 8, sequence)
    value[48:64] = (log_guid or uuid.UUID(int=0)).bytes_le
    struct.pack_into("<HHIQ", value, 64, log_version, version, length, offset)
    struct.pack_into("<I", value, 4, crc32c(value))
    return bytes(value)


class VhdxHeaderDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "synthetic.vhdx"

    def image(self, first, second, signature=b"vhdxfile"):
        with self.path.open("wb") as stream:
            stream.write(signature)
            for offset, value in zip(HEADER_OFFSETS, (first, second)):
                stream.seek(offset)
                stream.write(value)
            stream.truncate(2 * MIB)

    def test_crc32c_known_vector(self):
        self.assertEqual(crc32c(b"123456789"), 0xE3069283)
        self.assertEqual(crc32c(b""), 0)

    def test_newest_valid_header_nonzero_log_is_observation_only(self):
        log = uuid.uuid4()
        self.image(header(12), header(13, log))
        before = self.path.read_bytes()
        result = inspect_vhdx_headers(self.path)
        self.assertEqual(result["status"], "NONZERO_LOG_GUID")
        self.assertEqual(result["selected_header"]["sequence"], 13)
        self.assertEqual(result["selected_header"]["log_guid"], str(log))
        self.assertFalse(result["ownership_proven"])
        self.assertFalse(result["full_integrity_proven"])
        self.assertFalse(result["active_log_entries_proven"])
        self.assertFalse(result["automatic_recovery_allowed"])
        self.assertEqual(result["risk"], "READ_ONLY")
        self.assertEqual(result["bytes_read"], 8 + 2 * HEADER_BYTES)
        json.dumps(result, allow_nan=False)
        self.assertEqual(self.path.read_bytes(), before)

    def test_older_nonzero_log_does_not_override_current_zero_guid(self):
        self.image(header(1, uuid.uuid4()), header(2))
        self.assertEqual(inspect_vhdx_headers(self.path)["status"], "NO_LOG_INDICATOR")

    def test_corrupt_new_header_falls_back_to_only_checksum_valid_header(self):
        bad = bytearray(header(20))
        bad[100] ^= 1
        self.image(header(19, uuid.uuid4()), bad)
        result = inspect_vhdx_headers(self.path)
        self.assertEqual(result["status"], "NONZERO_LOG_GUID")
        self.assertEqual(result["selected_header"]["sequence"], 19)
        self.assertFalse(result["headers"][1]["valid"])

    def test_two_corrupt_headers_never_select_current(self):
        bad = bytearray(header(2))
        bad[100] ^= 1
        self.image(bad, bad)
        result = inspect_vhdx_headers(self.path)
        self.assertEqual(result["status"], "UNTRUSTED_HEADER")
        self.assertIsNone(result["selected_header"])

    def test_equal_valid_sequence_is_ambiguous(self):
        self.image(header(2), header(2, uuid.uuid4()))
        result = inspect_vhdx_headers(self.path)
        self.assertEqual(result["status"], "UNTRUSTED_HEADER")
        self.assertIsNone(result["selected_header"])

    def test_unsupported_newest_header_never_falls_back(self):
        for options in ({"version": 2}, {"log_version": 1}):
            with self.subTest(options=options):
                self.image(header(1), header(2, **options))
                result = inspect_vhdx_headers(self.path)
                self.assertEqual(result["status"], "UNTRUSTED_HEADER")
                self.assertEqual(result["selected_header"]["sequence"], 2)

    def test_untrusted_log_region_alignment_or_bounds(self):
        for options in ({"offset": MIB + 1}, {"offset": 0}, {"length": MIB + 1}, {"length": 0}, {"offset": 2 * MIB}):
            with self.subTest(options=options):
                self.image(header(1), header(2, uuid.uuid4(), **options))
                self.assertEqual(inspect_vhdx_headers(self.path)["status"], "UNTRUSTED_HEADER")

    def test_invalid_file_identifier_never_accepts_valid_headers(self):
        self.image(header(1), header(2), signature=b"not-vhdx")
        self.assertEqual(inspect_vhdx_headers(self.path)["status"], "UNTRUSTED_HEADER")

    def test_truncated_headers_are_untrusted(self):
        self.path.write_bytes(b"vhdxfile")
        result = inspect_vhdx_headers(self.path)
        self.assertEqual(result["status"], "UNTRUSTED_HEADER")
        self.assertTrue(all("truncated" in h["errors"][0] for h in result["headers"]))

    def test_missing_or_denied_file_is_unavailable(self):
        self.assertEqual(inspect_vhdx_headers(self.path)["status"], "UNAVAILABLE")
        with patch.object(Path, "open", side_effect=PermissionError("Read denied")):
            result = inspect_vhdx_headers(self.path)
        self.assertEqual(result["status"], "UNAVAILABLE")
        self.assertIn("Read denied", result["errors"])

    def test_file_is_opened_readonly_and_only_bounded_regions_are_read(self):
        self.image(header(1), header(2))
        real_open = Path.open
        with patch.object(Path, "open", autospec=True, side_effect=real_open) as opened:
            result = inspect_vhdx_headers(self.path)
        opened.assert_called_once_with(self.path, "rb", buffering=0)
        self.assertEqual(result["bytes_read"], 8200)


if __name__ == "__main__":
    unittest.main()
