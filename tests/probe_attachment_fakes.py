"""Native/provider stand-ins for the real probe attachment proof, no storage I/O."""

from pathlib import Path
from types import SimpleNamespace

from usb_array_manager.services.probe_attachment import ProbeAttachment
from usb_array_manager.services.vhdx_write_target import VHDX_IMAGE_ID_KIND


class FakeProbeNative:
    def __init__(self, runner, path):
        self.runner, self.path = runner, path
        self.handles = {}
        self.handle = object()
        self.attached = False
        self.image_id = "11111111-2222-3333-4444-555555555555"
        self.data_write_id = self.image_id
        self.logical_bytes = getattr(runner, "size_bytes", None) or runner.created_size
        self.number = 42
        self.unique_id = getattr(runner, "probe_unique", "VHDX-UNIQUE")
        self.query_overrides = {}
        self.detaches = []
        self.closed = []
        self.after_query = None
        self.keep_attached = False
        self.virtual = SimpleNamespace(
            GetVirtualDiskPhysicalPath=self.physical,
            DetachVirtualDisk=self.detach,
        )
        self.kernel = SimpleNamespace(CloseHandle=self.close)

    def _open_image(self, path):
        assert Path(path) == self.path
        return self.handle

    def _image_info(self, path):
        assert self.handles[path] is self.handle
        return {
            "image_id": self.data_write_id,
            "logical_bytes": self.logical_bytes,
            "dynamic": True,
            "vhdx": True,
            "attached": self.attached,
        }

    def _probe_image_info(self, path):
        return {**self._image_info(path), "image_id": self.image_id,
                "image_id_kind": VHDX_IMAGE_ID_KIND}

    def physical(self, handle, _size, buffer):
        assert handle is self.handle
        buffer.value = rf"\\.\PhysicalDrive{self.number}"
        return 0

    def detach(self, handle, flags, provider):
        assert handle is self.handle and flags == provider == 0
        self.detaches.append(handle)
        dispatch = getattr(self.runner, "detach_native", None) or self.runner.detach
        dispatch(self.path)
        if not self.keep_attached:
            self.attached = False
        return 0

    def close(self, handle):
        self.closed.append(handle)
        return True

    @staticmethod
    def _check(error, action):
        if error:
            raise OSError(f"{action}: {error}")


def capture_fake_probe_attachment(runner, path, owner, *, configure_native=None):
    native = FakeProbeNative(runner, path)
    if configure_native is not None:
        configure_native(native)
    runner.attachment_native = native

    def query(_path, _expected, _operation):
        identity = owner.identity
        result = {
            "path": identity.canonical_path,
            "file_volume": identity.legacy_volume,
            "file_index": identity.legacy_index,
            "image_id": native.image_id,
            "image_id_kind": VHDX_IMAGE_ID_KIND,
            "logical_bytes": native.logical_bytes,
            "disk_unique_id": native.unique_id,
            "disk_object_id": "DISK-OBJECT",
            "physical_object_id": "PHYSICAL-OBJECT",
            "disk_number": native.number,
        }
        result.update(native.query_overrides)
        if native.after_query:
            native.after_query()
        return result

    receipt = ProbeAttachment(owner, query, native=native)
    runner.attachment_receipt = receipt
    return receipt
