"""Native calls are mocked; every byte write targets isolated synthetic files."""

import ctypes as C
import hashlib
import json
import struct
import tempfile
import unittest
import uuid
from ctypes import wintypes as W
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_vhdx_header_diagnostics import header
from usb_array_manager.services.production_vhdx import ProductionError
from usb_array_manager.services.production_windows import FileInfo, OpenParameters, WindowsProductionRunner
from usb_array_manager.services.vhdx_header_diagnostics import HEADER_OFFSETS, MIB, inspect_vhdx_headers
from usb_array_manager.services.vhdx_log_recovery_windows import WindowsLogRecoveryRunner
from usb_array_manager.services.vhdx_write_target import VHDX_IMAGE_ID_KIND


class WindowsLogRecoveryTests(unittest.TestCase):
    def test_source_header_inspection_is_readonly_and_never_calls_virtual_disk_open(self):
        before=self.source.read_bytes()
        proof=self.runner.inspect_log_source(self.member)
        self.assertEqual(proof['file_key'],self.key)
        self.assertEqual(proof['headers']['status'],'NONZERO_LOG_GUID')
        self.assertEqual(proof['physical_bytes'],len(before))
        self.assertEqual(self.source.read_bytes(),before)
        self.runner.virtual.OpenVirtualDisk.assert_not_called()
        self.runner.virtual.AttachVirtualDisk.assert_not_called()
        self.runner.virtual.DetachVirtualDisk.assert_not_called()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="synthetic-vhdx-recovery-")
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.source = self.folder / "synthetic-source.vhdx"
        self.write_image(self.source, dirty=True)
        self.initial = self.source.read_bytes()
        self.key = dict(volume_serial=11, file_index=22, created=33)
        stable = str(uuid.uuid4())
        self.member = dict(
            slot=1, path=str(self.source), logical_bytes=8 * 1024**3,
            expected_image_id=stable,
            ownership=dict(file_key=dict(self.key), image_id=stable, dynamic=True),
        )
        self.native_info = dict(
            image_id=stable, image_id_kind=VHDX_IMAGE_ID_KIND,
            logical_bytes=self.member["logical_bytes"], dynamic=True, vhdx=True, attached=False,
        )
        self.runner = object.__new__(WindowsLogRecoveryRunner)
        self.runner.kernel = SimpleNamespace(CreateFileW=Mock(side_effect=self.read_lock), CloseHandle=Mock(return_value=1))
        self.runner.virtual = SimpleNamespace(OpenVirtualDisk=Mock(side_effect=self.native_open),
                                              AttachVirtualDisk=Mock(), DetachVirtualDisk=Mock())
        self.runner.storage_type = C.c_int(3)
        self.runner.handles, self.runner.files, self.runner.directories = {}, {}, {}
        self.runner.owned_attachments = set()
        self.runner._file_handle = Mock(side_effect=lambda path, directory=False: (100, dict(self.key)))
        self.runner._copy_file_handle = Mock(side_effect=lambda path, directory=False: (
            200, dict(volume_serial=99, file_index=int(hashlib.sha256(str(path).encode()).hexdigest()[:12], 16), created=55)))
        self.runner._probe_image_info = Mock(side_effect=lambda path: dict(self.native_info))
        self.runner._open_image = Mock(side_effect=AssertionError("No ordinary writable open may be used"))
        self.runner._image_info = Mock(side_effect=AssertionError("Wrong identifier namespace"))
        self.runner._check = Mock(side_effect=self.check_error)
        self.runner._safe_backup_directory = Mock(side_effect=lambda path: Path(path))
        self.native_calls, self.lock_calls = [], []
        self.allow_synthetic_source_replay = False
        self.native_error = 0
        self.next_handle = 1000
        # Only this path-validation boundary is replaced, allowing byte fixtures
        # under a disposable temp directory. No real production path is opened.
        self.path_patch = patch("usb_array_manager.services.vhdx_log_recovery_windows.image_path", side_effect=Path)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.addCleanup(self.runner.close)

    @staticmethod
    def write_image(path, *, dirty):
        log = uuid.UUID("11111111-2222-4333-8444-555555555555") if dirty else None
        with Path(path).open("wb") as stream:
            stream.write(b"vhdxfile")
            for offset, data in zip(HEADER_OFFSETS, (header(10, log), header(11, log))):
                stream.seek(offset)
                stream.write(data)
            stream.truncate(2 * MIB)

    @staticmethod
    def check_error(code, action):
        if code:
            raise ProductionError(f"{action}: Windows error {code}")

    def read_lock(self, path, access, share, security, disposition, flags, template):
        self.assertEqual(Path(path).parent, self.folder)
        self.lock_calls.append((path, access, share, disposition, flags))
        self.next_handle += 1
        return self.next_handle

    def native_open(self, storage_type, path, rights, flags, parameters, result):
        # Inspect pointer arguments during the call, before their storage expires.
        value = C.cast(parameters, C.POINTER(OpenParameters)).contents
        self.native_calls.append((path, rights, flags, value.version,
                                  bool(value.v2.info_only), bool(value.v2.read_only)))
        self.assertEqual(Path(path).parent, self.folder)
        if Path(path).name.startswith("synthetic-source"):
            self.assertTrue(self.allow_synthetic_source_replay)
            self.assertNotIn(str(self.source).upper(), self.runner._source_guards)
        else:
            self.assertTrue(path.endswith(".trial.vhdx"))
        if self.native_error:
            return self.native_error
        self.write_image(path, dirty=False)
        C.cast(result, C.POINTER(W.HANDLE)).contents.value = 777
        return 0

    def prepare(self):
        return self.runner.prepare_copy_proof(self.member, self.folder)

    def test_copy_proof_only_replays_distinct_trial_and_preserves_original_and_reference(self):
        proof = self.prepare()
        self.assertEqual(self.source.read_bytes(), self.initial)
        self.assertEqual(Path(proof["backup_path"]).read_bytes(), self.initial)
        self.assertNotEqual(Path(proof["trial_path"]).read_bytes(), self.initial)
        digest = hashlib.sha256(self.initial).hexdigest()
        self.assertEqual(proof["source_sha256"], digest)
        self.assertEqual(proof["backup_sha256"], digest)
        self.assertEqual(proof["source_file_key"], self.member["ownership"]["file_key"])
        self.assertEqual(proof["source_headers_before"], proof["source_headers_after"])
        self.assertEqual(proof["trial_headers_after"]["status"], "NO_LOG_INDICATOR")
        self.assertEqual(self.native_calls, [(proof["trial_path"], 0, 0, 2, True, False)])
        self.assertTrue(all(call[1:4] == (0x80000000, 1, 3) for call in self.lock_calls))
        self.assertIn(str(self.source).upper(), self.runner._source_guards)
        pinned_directories = [str(call.args[0]) for call in self.runner._file_handle.call_args_list
                              if len(call.args) == 2 and call.args[1] is True]
        self.assertIn(str(self.source.parent), pinned_directories)
        self.assertIn(str(Path(self.source.drive + "\\")), pinned_directories)
        self.assertNotIn(proof["trial_path"], self.runner.handles)
        json.dumps(proof, allow_nan=False)
        self.runner._open_image.assert_not_called()
        self.runner.virtual.AttachVirtualDisk.assert_not_called()
        self.runner.virtual.DetachVirtualDisk.assert_not_called()

    def test_prepare_refuses_wrong_file_key_before_copy_or_native_call(self):
        self.member["ownership"]["file_key"]["file_index"] += 1
        with self.assertRaises(ProductionError):
            self.prepare()
        self.assertEqual(list(self.folder.glob("*.reference.vhdx")), [])
        self.assertEqual(self.native_calls, [])
        self.assertEqual(self.source.read_bytes(), self.initial)

    def test_real_stable_identity_reader_reuses_retained_replay_handle_and_id14(self):
        versions = []
        def native_info(handle, version):
            self.assertEqual(handle.value, 777)
            versions.append(version)
            buffer = bytearray(256)
            if version == 14:
                buffer[8:24] = uuid.UUID(self.member["expected_image_id"]).bytes_le
            elif version == 1:
                struct.pack_into("<Q", buffer, 8, self.member["logical_bytes"])
            elif version in (6, 7):
                struct.pack_into("<I", buffer, 8, 3)
            elif version != 13:
                self.fail(f"Unexpected native info version {version}")
            return bytes(buffer)
        self.runner._info = Mock(side_effect=native_info)
        self.runner._probe_image_info = WindowsProductionRunner._probe_image_info.__get__(self.runner)
        proof = self.prepare()
        self.assertEqual(proof["trial_native_info"]["image_id"], self.member["expected_image_id"])
        self.assertIn(14, versions)
        self.assertNotIn(2, versions)
        self.runner._open_image.assert_not_called()

    def test_existing_writer_blocks_proof_before_any_copy_or_native_call(self):
        self.runner.kernel.CreateFileW.side_effect = None
        self.runner.kernel.CreateFileW.return_value = None
        with self.assertRaisesRegex(ProductionError, "exclude writers"):
            self.prepare()
        self.assertEqual(list(self.folder.glob("*.reference.vhdx")), [])
        self.assertEqual(self.native_calls, [])
        self.assertEqual(self.source.read_bytes(), self.initial)

    def test_initial_copy_identity_pins_overlap_exclusive_creation_streams(self):
        open_creations, first_pins = set(), set()
        real_open, real_pin = Path.open, self.runner._pin_copy_file
        class TrackedCreation:
            def __init__(self, path, stream):
                self.path, self.stream = path, stream

            def __enter__(self):
                self.stream.__enter__()
                open_creations.add(self.path)
                return self.stream

            def __exit__(self, *args):
                try:
                    return self.stream.__exit__(*args)
                finally:
                    open_creations.remove(self.path)

        def track_open(path, mode="r", *args, **kwargs):
            stream = real_open(path, mode, *args, **kwargs)
            return TrackedCreation(path, stream) if mode == "xb" else stream

        def pin_created(path):
            if path not in first_pins:
                self.assertIn(path, open_creations, "Initial key capture must precede creation-stream close")
                first_pins.add(path)
            return real_pin(path)

        self.runner._pin_copy_file = Mock(side_effect=pin_created)
        with patch.object(Path, "open", track_open):
            proof = self.prepare()
        self.assertEqual(first_pins, {Path(proof["backup_path"]), Path(proof["trial_path"])})
        self.assertEqual(open_creations, set())
        self.assertEqual(self.native_calls[0][0], proof["trial_path"])
        self.assertEqual(self.source.read_bytes(), self.initial)

    def test_prepare_rejects_clean_corrupt_or_unexpected_expected_identity(self):
        for condition in ("clean", "corrupt", "identity"):
            with self.subTest(condition=condition):
                self.write_image(self.source, dirty=condition != "clean")
                if condition == "corrupt":
                    with self.source.open("r+b") as stream:
                        for offset in HEADER_OFFSETS:
                            stream.seek(offset + 100)
                            stream.write(b"x")
                if condition == "identity":
                    self.member["expected_image_id"] = str(uuid.uuid4())
                with self.assertRaises(ProductionError):
                    self.prepare()
                self.assertEqual(self.native_calls, [])

    def test_trial_rejects_changed_stable_id_size_type_and_attached_state(self):
        for field, value in (("image_id", str(uuid.uuid4())), ("logical_bytes", 1024),
                             ("dynamic", False), ("vhdx", False), ("attached", True),
                             ("attached", None), ("image_id_kind", "GET_VIRTUAL_DISK_INFO_IDENTIFIER")):
            original = self.native_info[field]
            with self.subTest(field=field, value=value):
                self.native_info[field] = value
                with self.assertRaises(ProductionError):
                    self.prepare()
                self.assertEqual(self.source.read_bytes(), self.initial)
                self.assertTrue(all(call[0].endswith(".trial.vhdx") for call in self.native_calls))
            self.native_info[field] = original

    def test_copy_detects_original_bytes_changed_during_synthetic_copy(self):
        real_copy = self.runner._copy
        def malicious_copy(source, backup, trial):
            digest = real_copy(source, backup, trial)
            with self.source.open("r+b") as stream:
                stream.seek(512 * 1024)
                stream.write(b"synthetic external write")
            return digest
        self.runner._copy = malicious_copy
        with self.assertRaises(ProductionError):
            self.prepare()
        self.assertEqual(Path(next(self.folder.glob("*.reference.vhdx"))).read_bytes(), self.initial)

    def test_verify_source_and_backup_tampering_never_invokes_native_open(self):
        proof = self.prepare()
        self.native_calls.clear()
        self.runner.verify_recovery_source(self.member, proof)
        self.assertEqual(self.native_calls, [])
        with self.source.open("r+b") as stream:
            stream.seek(512 * 1024)
            stream.write(b"changed source")
        with self.assertRaises(ProductionError):
            self.runner.verify_recovery_source(self.member, proof)
        self.source.write_bytes(self.initial)
        Path(proof["backup_path"]).write_bytes(b"changed reference")
        with self.assertRaises(ProductionError):
            self.runner.verify_recovery_source(self.member, proof)
        self.assertEqual(self.native_calls, [])

    def test_tampered_trial_bytes_native_id_path_or_key_blocks_original_replay(self):
        proof = self.prepare()
        trial = Path(proof["trial_path"])
        clean = trial.read_bytes()
        self.native_calls.clear()
        with trial.open("r+b") as stream:
            stream.seek(512 * 1024)
            stream.write(b"tampered trial")
        with self.assertRaises(ProductionError):
            self.runner.replay_log(self.member, proof)
        trial.write_bytes(clean)
        self.native_info["image_id"] = str(uuid.uuid4())
        with self.assertRaises(ProductionError):
            self.runner.replay_log(self.member, proof)
        self.native_info["image_id"] = self.member["expected_image_id"]
        bad_path = dict(proof, trial_path=str(self.folder.parent / trial.name))
        with self.assertRaises(ProductionError):
            self.runner.replay_log(self.member, bad_path)
        bad_key = dict(proof, trial_file_key=self.key)
        with self.assertRaises(ProductionError):
            self.runner.replay_log(self.member, bad_key)
        self.assertEqual(self.native_calls, [])
        self.assertEqual(self.source.read_bytes(), self.initial)

    def test_copy_handle_rejects_hardlinks_reparse_points_and_final_path_redirection(self):
        self.runner._copy_file_handle = WindowsLogRecoveryRunner._copy_file_handle.__get__(self.runner)
        attributes, links, final_path = 0, 1, r"\\?\C:\protected\trial.vhdx"
        self.runner.kernel.CreateFileW = Mock(return_value=444)
        def file_info(handle, result):
            value = C.cast(result, C.POINTER(FileInfo)).contents
            value.attributes, value.links = attributes, links
            value.volume, value.index_low, value.creation.dwLowDateTime = 50, 60, 70
            return 1
        def final(handle, buffer, capacity, flags):
            buffer.value = final_path
            return len(final_path)
        self.runner.kernel.GetFileInformationByHandle = Mock(side_effect=file_info)
        self.runner.kernel.GetFinalPathNameByHandleW = Mock(side_effect=final)
        path = Path(r"C:\protected\trial.vhdx")
        handle, key = self.runner._copy_file_handle(path)
        self.assertEqual(handle, 444)
        self.assertEqual(key, dict(volume_serial=50, file_index=60, created=70))
        self.assertEqual(self.runner.kernel.CreateFileW.call_args.args[2], 3)
        for attributes, links, final_path in (
                (0, 2, r"\\?\C:\protected\trial.vhdx"),
                (0x400, 1, r"\\?\C:\protected\trial.vhdx"),
                (0, 1, r"\\?\C:\elsewhere\original.vhdx")):
            with self.subTest(attributes=attributes, links=links, path=final_path):
                with self.assertRaises(ProductionError):
                    self.runner._copy_file_handle(path)

    def test_local_copy_ancestry_is_pinned_from_root_and_reused(self):
        self.runner._safe_backup_directory = WindowsLogRecoveryRunner._safe_backup_directory.__get__(self.runner)
        self.runner._safe_backup_directory(self.folder)
        expected = list(reversed((self.folder, *self.folder.parents)))
        self.assertEqual([call.args for call in self.runner._copy_file_handle.call_args_list],
                         [(parent, True) for parent in expected])
        self.runner._safe_backup_directory(self.folder)
        self.assertEqual(self.runner._copy_file_handle.call_count, len(expected))

    def test_confirmed_replay_uses_one_exact_info_only_writable_open_and_verifies_readonly(self):
        proof = self.prepare()
        self.native_calls.clear()
        self.allow_synthetic_source_replay = True
        result = self.runner.replay_log(self.member, proof)
        self.assertEqual(self.native_calls, [(str(self.source), 0, 0, 2, True, False)])
        self.assertEqual(result["source_file_key"], self.key)
        self.assertEqual(result["source_sha256_before"], proof["source_sha256"])
        self.assertNotEqual(result["source_sha256_after"], proof["source_sha256"])
        self.assertEqual(Path(proof["backup_path"]).read_bytes(), self.initial)
        self.assertEqual(inspect_vhdx_headers(self.source)["status"], "NO_LOG_INDICATOR")
        self.assertIn(str(self.source).upper(), self.runner._source_guards)
        self.assertNotIn(str(self.source), self.runner.handles)
        self.runner.verify_recovered(self.member, result)
        self.assertEqual(len(self.native_calls), 1)
        with self.assertRaises(ProductionError):
            self.runner.replay_log(self.member, proof)
        self.assertEqual(len(self.native_calls), 1)
        json.dumps(result, allow_nan=False)

    def test_native_failure_preserves_files_and_prohibits_automatic_retry(self):
        proof = self.prepare()
        self.native_calls.clear()
        self.native_error = 5
        self.allow_synthetic_source_replay = True
        with self.assertRaisesRegex(ProductionError, "completion is unproven"):
            self.runner.replay_log(self.member, proof)
        self.assertEqual(self.source.read_bytes(), self.initial)
        self.assertEqual(Path(proof["backup_path"]).read_bytes(), self.initial)
        with self.assertRaisesRegex(ProductionError, "already attempted"):
            self.runner.replay_log(self.member, proof)
        self.assertEqual(len(self.native_calls), 1)
        self.assertIn(str(self.source).upper(), self.runner._source_guards)
        self.runner._open_image.assert_not_called()

    def test_guard_reacquisition_failure_marks_attempt_uncertain_and_never_retries(self):
        proof = self.prepare()
        self.native_calls.clear()
        self.allow_synthetic_source_replay = True
        real_lock = self.runner._read_lock
        def reacquire(path):
            if Path(path) == self.source:
                raise ProductionError("new writer raced native open")
            return real_lock(path)
        self.runner._read_lock = Mock(side_effect=reacquire)
        with self.assertRaisesRegex(ProductionError, "completion is unproven"):
            self.runner.replay_log(self.member, proof)
        with self.assertRaisesRegex(ProductionError, "already attempted"):
            self.runner.replay_log(self.member, proof)
        self.assertEqual(len(self.native_calls), 1)
        self.assertEqual(Path(proof["backup_path"]).read_bytes(), self.initial)

    def test_recovered_verification_detects_changed_bytes_key_and_readonly_native_identity(self):
        proof = self.prepare()
        self.allow_synthetic_source_replay = True
        result = self.runner.replay_log(self.member, proof)
        self.native_info["attached"] = True
        with self.assertRaises(ProductionError):
            self.runner.verify_recovered(self.member, result)
        self.native_info["attached"] = False
        with self.source.open("r+b") as stream:
            stream.seek(512 * 1024)
            stream.write(b"changed after replay")
        with self.assertRaises(ProductionError):
            self.runner.verify_recovered(self.member, result)
        self.key["file_index"] += 1
        with self.assertRaises(ProductionError):
            self.runner.verify_recovered(self.member, result)

    def test_all_four_guards_remain_except_current_native_replay_window(self):
        members, proofs = {}, {}
        for slot in range(1, 5):
            member = dict(self.member, slot=slot)
            source = self.folder / f"synthetic-source-{slot}.vhdx"
            self.write_image(source, dirty=True)
            member["path"] = str(source)
            members[str(slot)] = member
            proofs[str(slot)] = self.runner.prepare_copy_proof(member, self.folder)
        self.runner.pin_recovery_set(members, proofs)
        self.assertEqual(len(self.runner._source_guards), 4)
        saved_open = self.runner.virtual.OpenVirtualDisk.side_effect
        def open_current(*args):
            source = Path(args[1])
            self.assertNotIn(str(source).upper(), self.runner._source_guards)
            self.assertEqual(len(self.runner._source_guards), 3)
            for member in members.values():
                if Path(member["path"]) != source:
                    self.assertIn(member["path"].upper(), self.runner._source_guards)
            return saved_open(*args)
        self.runner.virtual.OpenVirtualDisk.side_effect = open_current
        self.allow_synthetic_source_replay = True
        self.runner.replay_log(members["1"], proofs["1"])
        self.assertEqual(len(self.runner._source_guards), 4)
        self.runner.close()
        self.assertEqual(self.runner._source_guards, {})
        self.assertEqual(self.runner._backup_pins, {})
        self.runner.virtual.DetachVirtualDisk.assert_not_called()

    def test_safe_detachment_enum_never_passes_or_opens_source_path(self):
        api = Mock(return_value=0)
        self.runner.virtual.GetAllAttachedVirtualDiskPhysicalPaths = api
        self.assertTrue(self.runner.is_detached_recovery(self.member))
        self.assertIsNone(api.call_args.args[1])
        self.assertEqual(self.native_calls, [])
        self.runner._file_handle.assert_not_called()
        calls = []
        def attached(length, buffer):
            calls.append(buffer)
            C.cast(length, C.POINTER(W.ULONG)).contents.value = 128
            if buffer is None:
                return 122
            buffer.value = r"\\.\PhysicalDrive123"
            return 0
        api.side_effect = attached
        self.assertFalse(self.runner.is_detached_recovery(self.member))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.native_calls, [])

    def test_safe_detachment_enum_missing_failed_oversized_and_racing_fail_closed(self):
        with self.assertRaises(ProductionError):
            self.runner.is_detached_recovery(self.member)
        api = Mock(return_value=5)
        self.runner.virtual.GetAllAttachedVirtualDiskPhysicalPaths = api
        with self.assertRaises(ProductionError):
            self.runner.is_detached_recovery(self.member)
        def too_large(length, buffer):
            C.cast(length, C.POINTER(W.ULONG)).contents.value = 2 * 1024 * 1024
            return 122
        api.side_effect = too_large
        with self.assertRaises(ProductionError):
            self.runner.is_detached_recovery(self.member)
        def keeps_changing(length, buffer):
            C.cast(length, C.POINTER(W.ULONG)).contents.value = 128
            return 122
        api.side_effect = keeps_changing
        with self.assertRaises(ProductionError):
            self.runner.is_detached_recovery(self.member)

    def test_safe_detachment_enum_accepts_native_empty_multisz(self):
        def empty(length, buffer):
            C.cast(length, C.POINTER(W.ULONG)).contents.value = 4
            return 122 if buffer is None else 0
        self.runner.virtual.GetAllAttachedVirtualDiskPhysicalPaths = Mock(side_effect=empty)
        self.assertTrue(self.runner.is_detached_recovery(self.member))

    def test_unpatched_production_path_boundary_rejects_temporary_file(self):
        self.path_patch.stop()
        with self.assertRaises(ProductionError):
            self.runner._member_path(self.member)


if __name__ == "__main__":
    unittest.main()
