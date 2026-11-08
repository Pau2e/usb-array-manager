"""Retained native identity for a single probe's DiskPart-created attachment.

No create/attach operation lives here. DiskPart's permanent attachment lifetime
is preserved; closing this inspection/detach handle never substitutes for proven
cleanup. Existing file ownership and Storage mapping proofs remain independent.
"""

from __future__ import annotations

import ctypes as C
import re
import uuid
from ctypes import wintypes as W

from usb_array_manager.services.application_logging import logged_operation, safety_event, safety_failure

from usb_array_manager.services.vhdx_write_target import IDENTITY_FIELDS, VHDX_IMAGE_ID_KIND


class AttachmentOwnershipError(RuntimeError):
    """The operation cannot prove its exact original attachment."""


class ProbeAttachment:
    def __init__(self, owner, query, *, native=None):
        # Lazy import avoids the production adapter's elevation-helper cycle.
        from usb_array_manager.services.production_vhdx import token
        from usb_array_manager.services.production_windows import (
            WindowsProductionRunner,
        )

        self.owner = owner
        self.path = str(owner.path)
        self.query = query
        self.native = native if native is not None else WindowsProductionRunner()
        self.key = token
        self.handle = None
        self.evidence = None
        self.image = None
        try:
            with owner.guard():
                self.handle = self.native._open_image(self.path)
                self.native.handles[self.path] = self.handle
                image = self.native._probe_image_info(self.path)
                if (
                    image.get("image_id_kind") != VHDX_IMAGE_ID_KIND
                    or not uuid.UUID(image["image_id"]).int
                    or image["dynamic"] is not True
                    or image["vhdx"] is not True
                    or image["logical_bytes"] <= 0
                ):
                    raise AttachmentOwnershipError(
                        "Native dynamic VHDX identity is unavailable"
                    )
                self.image = dict(image)
        except BaseException:
            self.close()
            raise

    @property
    def receipt(self):
        identity = self.owner.identity
        return {
            "path": identity.canonical_path,
            "file_volume": identity.legacy_volume,
            "file_index": identity.legacy_index,
            "image_id": self.image["image_id"] if self.image else None,
            "image_id_kind": VHDX_IMAGE_ID_KIND,
            "logical_bytes": self.image["logical_bytes"] if self.image else None,
            "attachment_verified": self.evidence is not None,
            **(self.evidence or {}),
        }

    def _physical_path(self):
        buffer, size = C.create_unicode_buffer(1024), W.ULONG(2048)
        self.native._check(
            self.native.virtual.GetVirtualDiskPhysicalPath(
                self.handle, C.byref(size), buffer
            ),
            "Read retained probe attachment mapping",
        )
        if not re.fullmatch(r"\\\\\.\\PhysicalDrive\d+", buffer.value, re.IGNORECASE):
            raise AttachmentOwnershipError("Retained attachment mapping is unavailable")
        return buffer.value

    def _assert_native(self, evidence, *, attached=True):
        if self.handle is None or self.native.handles.get(self.path) != self.handle:
            raise AttachmentOwnershipError(
                "Original virtual-disk handle is unavailable"
            )
        current = self.native._probe_image_info(self.path)
        if (
            current.get("image_id_kind") != VHDX_IMAGE_ID_KIND
            or current["dynamic"] is not True
            or current["vhdx"] is not True
            or current["attached"] is not attached
            or self.key(current["image_id"]) != self.key(self.image["image_id"])
            or current["logical_bytes"] != self.image["logical_bytes"]
        ):
            raise AttachmentOwnershipError(
                "Retained VHDX identity/attachment state changed"
            )
        if attached and self.key(self._physical_path()) != self.key(
            rf"\\.\PhysicalDrive{evidence['disk_number']}"
        ):
            raise AttachmentOwnershipError(
                "Native handle and current Storage mapping conflict"
            )

    def _read_mapping(self, expected):
        evidence = self.query(
            self.owner.path,
            expected,
            "(Assert-VhdxTarget).Evidence | ConvertTo-Json -Compress",
        )
        if (
            not isinstance(evidence, dict)
            or any(
                evidence.get(field) in (None, "", "Unknown")
                for field in IDENTITY_FIELDS
            )
            or type(evidence.get("disk_number")) is not int
        ):
            raise AttachmentOwnershipError(
                "Missing or ambiguous attachment mapping receipt"
            )
        # Also enforce the immutable expectations at the adapter boundary. The
        # underlying same-process guard proves the full image/disk relationship.
        for field in (
            "path",
            "image_id",
            "file_volume",
            "file_index",
            "logical_bytes",
            "disk_unique_id",
        ):
            if field in expected and self.key(evidence[field]) != self.key(
                expected[field]
            ):
                raise AttachmentOwnershipError(f"Attachment identity changed: {field}")
        self._assert_native(evidence)
        return dict(evidence)

    @logged_operation
    def confirm(self, disk):
        if self.evidence is not None:
            raise AttachmentOwnershipError("Attachment receipt cannot be replaced")
        unique = self.key(disk.storage_unique_id)
        if (
            unique in {"", "UNKNOWN", "NONE", "NULL", str(uuid.UUID(int=0))}
            or self.key(disk.identity) != unique
            or disk.bus_type.casefold() != "file backed virtual"
            or (
                disk.size_is_exact
                and disk.size_bytes is not None
                and disk.size_bytes != self.image["logical_bytes"]
            )
        ):
            raise AttachmentOwnershipError(
                "Original attached disk identity is missing or conflicting"
            )
        with self.owner.guard():
            expected = self.receipt
            expected["disk_unique_id"] = unique
            self.evidence = self._read_mapping(expected)

    @logged_operation
    @safety_failure("write_target_revalidation_failed", precondition="retained_vhdx_attachment")
    def revalidate(self):
        """Prove the retained attachment again without changing its receipt."""
        if self.evidence is None:
            raise AttachmentOwnershipError("No proven attachment receipt; revalidation is forbidden")
        with self.owner.guard():
            current = self._read_mapping(self.evidence)
            self._assert_native(current)
            return current

    @logged_operation
    def detach(self):
        stage = "verify_detach_ownership"
        try:
            if self.evidence is None:
                raise AttachmentOwnershipError(
                    "No proven attachment receipt; detach is forbidden"
                )
            with self.owner.guard():
                current = self._read_mapping(self.evidence)
                # Final native check after provider enumeration. Dispatch uses this
                # retained handle, never a newly selected path or cached disk number.
                self._assert_native(current)
                stage = "dispatch_detach"
                self.native._check(
                    self.native.virtual.DetachVirtualDisk(self.handle, 0, 0),
                    "Detach exact owned probe attachment",
                )
                # A successful return is insufficient until the original image
                # has also been proven detached using its retained handle.
                stage = "verify_detached"
                self._assert_native(current, attached=False)
        except Exception:
            before_dispatch = stage == "verify_detach_ownership"
            safety_event("detach_ownership_failed" if before_dispatch else "unexpected_device_state",
                         precondition=stage, result="blocked" if before_dispatch else "unproven",
                         cleanup="unproven", details={"path": self.path})
            raise

    def close(self):
        if self.handle is not None:
            handle, self.handle = self.handle, None
            self.native.handles.pop(self.path, None)
            if not self.native.kernel.CloseHandle(handle):
                raise AttachmentOwnershipError(
                    "Native attachment handle release is incomplete"
                )
