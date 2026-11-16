"""Explicit VHDX log replay, with byte-exact preservation and disposable proof.

This adapter does not authorize recovery. The service must durably record human
confirmation and revalidate host mappings before calling ``replay_log``. Opening
a VHDX with ReadOnly=False can itself replay its log, including an info-only
open. That operation is confined to a new trial copy until that final call.
"""

from __future__ import annotations

import ctypes as C
import hashlib
import os
import re
import uuid
from contextlib import contextmanager
from ctypes import wintypes as W
from pathlib import Path

from usb_array_manager.services.production_vhdx import ProductionError, token
from usb_array_manager.services.production_windows import (
    FileInfo, Guid, OpenParameters, OpenV2, image_path,
)
from usb_array_manager.services.storage_deployment_windows import WindowsDeploymentRunner
from usb_array_manager.services.vhdx_header_diagnostics import inspect_vhdx_headers
from usb_array_manager.services.vhdx_write_target import VHDX_IMAGE_ID_KIND


class WindowsLogRecoveryRunner(WindowsDeploymentRunner):
    """Never attach, detach, resize, format, or manually repair an image."""

    def __init__(self):
        super().__init__()
        self._backup_pins = {}
        self._source_guards = {}
        self._copy_files = {}
        self._copy_directories = {}
        self._original_replay_attempts = set()

    def _state(self):
        # Also supports explicitly constructed native-mock runners in tests.
        if not hasattr(self, "_backup_pins"):
            self._backup_pins = {}
        if not hasattr(self, "_original_replay_attempts"):
            self._original_replay_attempts = set()
        if not hasattr(self, "_source_guards"):
            self._source_guards = {}
        if not hasattr(self, "_copy_files"):
            self._copy_files = {}
        if not hasattr(self, "_copy_directories"):
            self._copy_directories = {}

    def _member_path(self, member):
        path = image_path(member["path"])
        ownership = member.get("ownership", {})
        if (type(member.get("slot")) is not int or member["slot"] not in (1, 2, 3, 4)
                or not isinstance(ownership.get("file_key"), dict)
                or not ownership.get("image_id")
                or token(ownership["image_id"]) != token(member.get("expected_image_id"))
                or type(member.get("logical_bytes")) is not int
                or member["logical_bytes"] <= 0):
            raise ProductionError("Original file ownership and expected stable VHDX identity are required.")
        return path

    def _pin_source(self, member):
        path = self._member_path(member)
        # Hashes and native opens are path based. Keep both authoritative
        # ancestors pinned as well as the file, so no directory can be renamed
        # or replaced between those operations.
        for directory in (Path(path.drive + "\\"), path.parent):
            if str(directory) not in self.directories:
                self.directories[str(directory)] = self._file_handle(directory, True)[0]
        handle, key = self._file_handle(path)
        if key != member["ownership"]["file_key"]:
            self.kernel.CloseHandle(handle)
            raise ProductionError("Original production NTFS file key changed; recovery is blocked.")
        if str(path) in self.files:
            self.kernel.CloseHandle(handle)
        else:
            self.files[str(path)] = handle
        return path, key

    def _read_lock(self, path):
        # Unlike the ownership pin (share READ|WRITE), this guard denies every
        # other writer and deletion while copying or computing the full SHA.
        handle = self.kernel.CreateFileW(
            str(path), 0x80000000, 1, None, 3, 0x00200000 | 0x08000000, None,
        )
        if handle in (None, C.c_void_p(-1).value):
            raise ProductionError("Cannot exclude writers/deletion while reading the exact recovery file.")
        return handle

    @contextmanager
    def _guard(self, path):
        self._state()
        if token(path) in self._source_guards:
            yield
            return
        handle = self._read_lock(path)
        try:
            yield
        finally:
            self.kernel.CloseHandle(handle)

    def _hold_source_guard(self, path):
        self._state()
        if token(path) not in self._source_guards:
            self._source_guards[token(path)] = self._read_lock(path)

    def pin_recovery_set(self, members, proofs):
        """Exclude external writers for all four sources until close/replay.

        Only the current target's guard is released for its native replay. Its
        no-delete ownership pin remains held, and its strict guard is reacquired
        immediately after the native handle closes. A new writer can still race
        in that necessary interval; post-replay reacquisition/verification must
        succeed before any later member may be attempted.
        """
        if (not isinstance(members, dict) or len(members) != 4
                or set(members) != set(proofs)):
            raise ProductionError("Four exact source members and matching copy proofs are required.")
        paths = [self._pin_source(member)[0] for member in members.values()]
        if len(set(map(token, paths))) != 4:
            raise ProductionError("Recovery source paths must be distinct.")
        for path in paths:
            self._hold_source_guard(path)
        for slot, member in members.items():
            self.verify_recovery_source(member, proofs[slot])

    @staticmethod
    def _sha256(path):
        digest = hashlib.sha256()
        with Path(path).open("rb", buffering=0) as stream:
            while data := stream.read(8 * 1024 * 1024):
                digest.update(data)
        return digest.hexdigest()

    @staticmethod
    def _headers(path, status):
        evidence = inspect_vhdx_headers(path)
        selected = evidence.get("selected_header")
        if (evidence.get("status") != status or not selected
                or selected.get("valid") is not True
                or selected.get("supported") is not True
                or selected.get("log_region_plausible") is not True):
            raise ProductionError("Required checksum-valid VHDX log header state is unproven.")
        return evidence

    def _copy_file_handle(self, path, directory=False):
        """Pin a local copy/directory, checking its final DOS path and NTFS key."""
        handle = self.kernel.CreateFileW(
            str(path), 0x80000000, 3, None, 3,
            0x00200000 | (0x02000000 if directory else 0), None,
        )
        if handle in (None, C.c_void_p(-1).value):
            raise ProductionError("Cannot pin the exact recovery copy or directory.")
        try:
            info = FileInfo()
            if not self.kernel.GetFileInformationByHandle(handle, C.byref(info)):
                raise C.WinError(C.get_last_error())
            if (info.attributes & 0x400 or bool(info.attributes & 0x10) != directory
                    or (not directory and info.links != 1)):
                raise ProductionError("Recovery copies/directories cannot be reparse points or hard links.")
            final = C.create_unicode_buffer(32768)
            length = self.kernel.GetFinalPathNameByHandleW(handle, final, len(final), 0)
            expected = str(path)
            if not expected.startswith("\\\\?\\"):
                expected = "\\\\?\\" + expected
            if (not length or length >= len(final)
                    or token(final.value.rstrip("\\")) != token(expected.rstrip("\\"))):
                raise ProductionError("Recovery copy resolved outside its exact local path.")
            return handle, dict(
                volume_serial=info.volume,
                file_index=(info.index_high << 32) | info.index_low,
                created=(info.creation.dwHighDateTime << 32) | info.creation.dwLowDateTime,
            )
        except Exception:
            self.kernel.CloseHandle(handle)
            raise

    def _pin_copy_file(self, path):
        self._state()
        handle, key = self._copy_file_handle(path)
        if str(path) in self._copy_files:
            self.kernel.CloseHandle(handle)
            if self._copy_files[str(path)][1] != key:
                raise ProductionError("Pinned recovery copy NTFS file key changed.")
        else:
            self._copy_files[str(path)] = (handle, key)
        return key

    def _safe_backup_directory(self, folder):
        # The service supplies a unique local state directory. No ACL ownership
        # is assumed here. Exact ancestry handles and copy keys prevent path
        # retargeting; strict read guards exclude writers while validating data.
        folder = Path(folder)
        if not folder.is_absolute() or folder.drive.upper() != "C:":
            raise ProductionError("Recovery copies require the protected local C: recovery directory.")
        self._state()
        for parent in reversed((folder, *folder.parents)):
            if str(parent) not in self._copy_directories:
                self._copy_directories[str(parent)] = self._copy_file_handle(parent, True)[0]
        return folder

    def _copy_path(self, proof, field):
        folder = self._safe_backup_directory(proof["backup_dir"])
        path = Path(proof[field])
        if path.parent != folder or token(path) == token(proof["source_path"]):
            raise ProductionError("Recovery copy lies outside the exact saved backup directory.")
        return path

    def _backup(self, proof):
        self._state()
        path = self._copy_path(proof, "backup_path")
        key = self._pin_copy_file(path)
        if (key != proof.get("backup_file_key") or key == proof["source_file_key"]
                or key == proof.get("trial_file_key")
                or token(path) == token(proof.get("trial_path"))):
            raise ProductionError("Byte-exact reference backup path is untrusted.")
        if str(path) not in self._backup_pins:
            self._backup_pins[str(path)] = self._read_lock(path)
        expected = proof.get("source_sha256")
        if (not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected)
                or proof.get("backup_sha256") != expected or self._sha256(path) != expected):
            raise ProductionError("Byte-exact reference backup SHA-256 differs from the original proof.")
        return path

    def _verify_trial(self, member, proof):
        trial = self._copy_path(proof, "trial_path")
        key = self._pin_copy_file(trial)
        if (key != proof.get("trial_file_key") or key == proof["source_file_key"]
                or key == proof.get("backup_file_key")
                or proof.get("trial_sha256_before") != proof.get("source_sha256")):
            raise ProductionError("Disposable trial copy identity or copied-byte proof changed.")
        with self._guard(trial):
            if (self._sha256(trial) != proof.get("trial_sha256_after")
                    or self._headers(trial, "NO_LOG_INDICATOR") != proof.get("trial_headers_after")):
                raise ProductionError("Disposable recovered trial bytes or clean header changed.")
            info = self._probe_image_info(trial)
            self._check_native(member, info)
            self._check_native(member, proof.get("trial_native_info", {}))
            if info != proof["trial_native_info"]:
                raise ProductionError("Disposable recovered trial native evidence changed.")

    def _copy(self, source, backup, trial):
        digest = hashlib.sha256()
        # Exclusive creation never replaces any existing file. Neither copy is
        # deleted on failure, so partial evidence also remains available.
        with Path(source).open("rb", buffering=0) as src, backup.open("xb", buffering=0) as reference, trial.open("xb", buffering=0) as disposable:
            while data := src.read(8 * 1024 * 1024):
                digest.update(data)
                for destination in (reference, disposable):
                    pending = memoryview(data)
                    while pending:
                        count = destination.write(pending)
                        if not count:
                            raise ProductionError("Recovery copy encountered a short write.")
                        pending = pending[count:]
            reference.flush()
            disposable.flush()
            os.fsync(reference.fileno())
            os.fsync(disposable.fileno())
            # The exclusive-created streams do not share deletion. Overlap
            # their lifetimes with the native no-delete pins, so a replacement
            # can never be adopted between creation and initial key capture.
            self._pin_copy_file(backup)
            self._pin_copy_file(trial)
        return digest.hexdigest()

    def _check_native(self, member, info):
        if (info.get("image_id_kind") != VHDX_IMAGE_ID_KIND
                or token(info.get("image_id")) != token(member["ownership"]["image_id"])
                or token(info.get("image_id")) != token(member["expected_image_id"])
                or type(info.get("logical_bytes")) is not int
                or info["logical_bytes"] != member["logical_bytes"]
                or info.get("dynamic") is not True or info.get("vhdx") is not True
                or info.get("attached") is not False):
            raise ProductionError("Stable VHDX ID, exact size, dynamic VHDX type or detached state changed.")

    def _open_replay_info(self, path):
        # This exact V2 combination permits native log replay without attaching.
        # Never fall back to the ordinary writable _open_image path.
        parameters = OpenParameters(2, OpenV2(True, False, Guid()))
        handle = W.HANDLE()
        error = self.virtual.OpenVirtualDisk(
            C.byref(self.storage_type), str(path), 0, 0,
            C.byref(parameters), C.byref(handle),
        )
        self._check(error, "Native info-only VHDX log replay")
        return handle

    def _native_replay_and_observe(self, member, path):
        name = str(path)
        if name in self.handles:
            raise ProductionError("Recovery requires a new detached native information handle.")
        handle = self._open_replay_info(path)
        self.handles[name] = handle
        try:
            # _probe_image_info reuses this exact retained handle and reads the
            # creation-time VirtualDiskId (14), never Identifier (2).
            info = self._probe_image_info(path)
            self._check_native(member, info)
            headers = self._headers(path, "NO_LOG_INDICATOR")
            return info, headers
        finally:
            self.handles.pop(name, None)
            self.kernel.CloseHandle(handle)

    def is_detached_recovery(self, member):
        self._member_path(member)
        # No provider query receives the dirty image path: its internal open
        # flags would be unproven. This deliberately narrow recovery workflow
        # requires there to be no attached virtual disks anywhere on the host.
        # https://github.com/microsoft/Windows-classic-samples/blob/main/Samples/Hyper-V/Storage/cpp/GetAllAttachedVirtualDiskPhysicalPaths.cpp
        try:
            api = self.virtual.GetAllAttachedVirtualDiskPhysicalPaths
        except AttributeError as error:
            raise ProductionError("Safe global virtual-disk attachment enumeration is unavailable.") from error
        api.argtypes, api.restype = [C.POINTER(W.ULONG), W.LPWSTR], W.DWORD
        length, buffer, capacity = W.ULONG(0), None, 0
        for _ in range(4):
            error = api(C.byref(length), buffer)
            if error == 0:
                if buffer is None:
                    if length.value == 0:
                        return True
                    raise ProductionError("Empty virtual-disk attachment list was not proven.")
                if length.value > capacity or length.value % C.sizeof(C.c_wchar):
                    raise ProductionError("Virtual-disk attachment list bounds are untrusted.")
                return length.value == 0 or buffer[0] == "\0"
            if error != 122:
                self._check(error, "Enumerate attached virtual disks without opening sources")
            if (length.value < C.sizeof(C.c_wchar) or length.value > 1024 * 1024
                    or length.value % C.sizeof(C.c_wchar)):
                raise ProductionError("Virtual-disk attachment enumeration size is untrusted.")
            capacity = length.value
            buffer = C.create_unicode_buffer(capacity // C.sizeof(C.c_wchar))
        raise ProductionError("Virtual-disk attachment inventory kept changing; recovery is blocked.")

    def prepare_copy_proof(self, member, backup_dir):
        self._state()
        source, key = self._pin_source(member)
        folder = self._safe_backup_directory(backup_dir)
        stem = f"slot{member['slot']}-{uuid.uuid4().hex}"
        backup, trial = folder / (stem + ".reference.vhdx"), folder / (stem + ".trial.vhdx")
        self._hold_source_guard(source)
        with self._guard(source):
            before = self._headers(source, "NONZERO_LOG_GUID")
            source_sha = self._copy(source, backup, trial)
            backup_key, trial_key = self._pin_copy_file(backup), self._pin_copy_file(trial)
            if backup_key == trial_key or key in (backup_key, trial_key):
                raise ProductionError("Original, reference and disposable trial must be distinct NTFS files.")
            proof = dict(
                schema_version=1, slot=member["slot"], source_path=str(source),
                source_file_key=dict(key), source_sha256=source_sha,
                backup_dir=str(folder), backup_path=str(backup), backup_file_key=backup_key,
                backup_sha256=source_sha, trial_path=str(trial), trial_file_key=trial_key,
                source_headers_before=before,
            )
            self._backup(proof)
            if self._sha256(trial) != source_sha:
                raise ProductionError("Disposable trial copy SHA-256 differs from the source.")
            trial_before = self._headers(trial, "NONZERO_LOG_GUID")
            native_info, trial_after = self._native_replay_and_observe(member, trial)
            after = self._headers(source, "NONZERO_LOG_GUID")
            _, after_key = self._pin_source(member)
            if after_key != key or before != after or self._sha256(source) != source_sha:
                raise ProductionError("Original bytes, file key or log headers changed during disposable proof.")
            proof.update(
                source_headers_after=after, trial_headers_before=trial_before,
                trial_headers_after=trial_after, trial_native_info=native_info,
                trial_sha256_before=source_sha, trial_sha256_after=self._sha256(trial),
            )
        return proof

    def inspect_log_source(self, member):
        """Read-only file identity/header evidence, without a virtual-disk open."""
        path, key = self._pin_source(member)
        with self._guard(path):
            return dict(file_key=key, headers=self._headers(path, 'NONZERO_LOG_GUID'), physical_bytes=path.stat().st_size)

    def _verify_source_locked(self, member, proof):
        source, key = self._pin_source(member)
        if (proof.get("slot") != member["slot"]
                or proof.get("source_path") != str(source)
                or proof.get("source_file_key") != key
                or self._sha256(source) != proof.get("source_sha256")):
            raise ProductionError("Original source differs from its byte-exact recovery proof.")
        current = self._headers(source, "NONZERO_LOG_GUID")
        if (current != proof.get("source_headers_before")
                or current != proof.get("source_headers_after")):
            raise ProductionError("Original nonzero log header evidence changed since copy proof.")
        self._backup(proof)
        self._verify_trial(member, proof)
        return source, key, current

    def verify_recovery_source(self, member, proof):
        source, _ = self._pin_source(member)
        with self._guard(source):
            self._verify_source_locked(member, proof)

    def replay_log(self, member, proof):
        self._state()
        source, _ = self._pin_source(member)
        if token(source) in self._original_replay_attempts:
            raise ProductionError("An original native replay was already attempted; automatic retry is prohibited.")
        self._hold_source_guard(source)
        # Strict guard is released immediately before the writable native open:
        # keeping it would block native replay with ERROR_SHARING_VIOLATION.
        # The exact NTFS ownership pin remains held and never shares deletion.
        with self._guard(source):
            source, key, before = self._verify_source_locked(member, proof)
        self.kernel.CloseHandle(self._source_guards.pop(token(source)))
        self._original_replay_attempts.add(token(source))
        try:
            try:
                native_info, after = self._native_replay_and_observe(member, source)
            finally:
                # A failure here also leaves completion uncertain. Never move
                # on to another original if write exclusion cannot be restored.
                self._hold_source_guard(source)
            _, after_key = self._pin_source(member)
            if after_key != key:
                raise ProductionError("Original file key changed during native replay.")
            with self._guard(source):
                after = self._headers(source, "NO_LOG_INDICATOR")
                post_sha = self._sha256(source)
                self._check_native(member, self._probe_image_info(source))
                self._backup(proof)
            return dict(
                schema_version=1, recovered=True, slot=member["slot"], source_path=str(source),
                source_file_key=dict(key), source_sha256_before=proof["source_sha256"],
                source_sha256_after=post_sha, backup_path=proof["backup_path"],
                backup_dir=proof["backup_dir"], backup_file_key=proof["backup_file_key"],
                backup_sha256=proof["backup_sha256"], native_info=native_info,
                source_headers_before=before, source_headers_after=after,
            )
        except Exception as error:
            raise ProductionError(
                "Native log replay was attempted but completion is unproven. Preserve the original and reference backup; no retry was made."
            ) from error

    def verify_recovered(self, member, result):
        source, key = self._pin_source(member)
        if (result.get("recovered") is not True or result.get("slot") != member["slot"]
                or result.get("source_path") != str(source) or result.get("source_file_key") != key):
            raise ProductionError("Recovered original file ownership is unproven.")
        with self._guard(source):
            headers = self._headers(source, "NO_LOG_INDICATOR")
            if (headers != result.get("source_headers_after")
                    or self._sha256(source) != result.get("source_sha256_after")):
                raise ProductionError("Recovered source bytes or clean log header changed.")
            self._check_native(member, self._probe_image_info(source))
            self._backup(dict(result, source_sha256=result["source_sha256_before"]))

    def close(self):
        self._state()
        for handle in self._backup_pins.values():
            self.kernel.CloseHandle(handle)
        self._backup_pins.clear()
        for handle in self._source_guards.values():
            self.kernel.CloseHandle(handle)
        self._source_guards.clear()
        for handle, _ in self._copy_files.values():
            self.kernel.CloseHandle(handle)
        self._copy_files.clear()
        for handle in self._copy_directories.values():
            self.kernel.CloseHandle(handle)
        self._copy_directories.clear()
        super().close()
