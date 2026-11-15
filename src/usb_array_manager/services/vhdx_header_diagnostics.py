"""Bounded read-only VHDX header observations, never ownership or recovery proof.

MS-VHDX 2.2.2 defines the redundant header selection and CRC-32C checksum.
Only the file signature and the two headers are read; log contents and other
metadata are deliberately not interpreted or replayed.
"""

import os
import struct
import uuid
from pathlib import Path

HEADER_OFFSETS = (64 * 1024, 128 * 1024)
HEADER_BYTES = 4096
MIB = 1024 * 1024


def crc32c(data):
    """CRC-32C (Castagnoli), including the standard initial/final complements."""
    crc = 0xFFFFFFFF
    for value in data:
        crc ^= value
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


def _header(data, offset, file_size):
    result = dict(offset=offset, valid=False, supported=False, errors=[])
    if len(data) != HEADER_BYTES:
        result["errors"].append("Header is truncated.")
        return result
    checksum = struct.unpack_from("<I", data, 4)[0]
    result.update(signature=data[:4].decode("ascii", errors="replace"), checksum=checksum,
                  sequence=struct.unpack_from("<Q", data, 8)[0],
                  log_guid=str(uuid.UUID(bytes_le=data[48:64])),
                  log_version=struct.unpack_from("<H", data, 64)[0],
                  version=struct.unpack_from("<H", data, 66)[0],
                  log_length=struct.unpack_from("<I", data, 68)[0],
                  log_offset=struct.unpack_from("<Q", data, 72)[0])
    computed = crc32c(data[:4] + b"\0\0\0\0" + data[8:])
    result["computed_checksum"] = computed
    if data[:4] != b"head":
        result["errors"].append("Invalid header signature.")
    if computed != checksum:
        result["errors"].append("Header CRC-32C mismatch.")
    # Current-header selection uses signature and checksum only. An unsupported
    # newer header must never cause a fallback to a supported older header.
    result["valid"] = not result["errors"]
    result["supported"] = result["version"] == 1 and result["log_version"] == 0
    if not result["supported"]:
        result["errors"].append("Unsupported VHDX or log version.")
    result["log_region_plausible"] = (
        result["log_offset"] >= MIB and result["log_offset"] % MIB == 0
        and result["log_length"] >= MIB and result["log_length"] % MIB == 0
        and result["log_offset"] + result["log_length"] <= file_size
    )
    if not result["log_region_plausible"]:
        result["errors"].append("Log region bounds or alignment are untrusted.")
    return result


def inspect_vhdx_headers(path):
    """Observe header/log indicators without native opening, mutation or replay.

    NONZERO_LOG_GUID means only that the selected supported header contains a
    log identifier. Active entries, repairability and full integrity are unknown.
    No result from this function authorizes attachment or replaces native proof.
    """
    result = dict(schema_version=1, risk="READ_ONLY", path=str(path), status="UNAVAILABLE",
                  ownership_proven=False, full_integrity_proven=False,
                  active_log_entries_proven=False, automatic_recovery_allowed=False,
                  headers=[], selected_header=None, errors=[], bytes_read=0)
    try:
        with Path(path).open("rb", buffering=0) as stream:
            result["file_size"] = os.fstat(stream.fileno()).st_size
            signature = stream.read(8)
            result["bytes_read"] += len(signature)
            result["file_signature"] = signature.decode("ascii", errors="replace")
            for offset in HEADER_OFFSETS:
                stream.seek(offset)
                data = stream.read(HEADER_BYTES)
                result["bytes_read"] += len(data)
                result["headers"].append(_header(data, offset, result["file_size"]))
    except (OSError, ValueError, TypeError) as error:
        result["errors"].append(str(error))
        return result
    result["status"] = "UNTRUSTED_HEADER"
    if signature != b"vhdxfile":
        result["errors"].append("Invalid VHDX file identifier.")
        return result
    valid = [header for header in result["headers"] if header["valid"]]
    if not valid:
        result["errors"].append("No checksum-valid VHDX header.")
        return result
    if len(valid) == 2 and valid[0]["sequence"] == valid[1]["sequence"]:
        result["errors"].append("Equal header sequence numbers leave the current header unproven.")
        return result
    selected = max(valid, key=lambda header: header["sequence"])
    result["selected_header"] = dict(selected)
    if not selected["supported"] or not selected["log_region_plausible"]:
        result["errors"].append("Current header has unsupported fields or untrusted log bounds.")
        return result
    result["status"] = "NO_LOG_INDICATOR" if uuid.UUID(selected["log_guid"]).int == 0 else "NONZERO_LOG_GUID"
    return result
