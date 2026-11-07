"""Benchmark ownership regressions on small disposable local files, never USB/VHDX."""

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from usb_array_manager.services import benchmark
from usb_array_manager.services.temporary_file_owner import (
    FileOwnershipError,
    OwnedTemporaryFile,
)
from usb_array_manager.services.windows_unbuffered_io import UnbufferedFile


@unittest.skipUnless(os.name == "nt", "Windows-native file identity and I/O")
class BenchmarkFileOwnershipTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / ".usb_array_manager_benchmark_ownership" / "temporary-test-file.bin"
        self.settings = benchmark.BenchmarkSettings(
            file_size_bytes=65536, block_size_bytes=4096,
            sample_size_bytes=16384, burst_size_bytes=16384,
            free_space_reserve_bytes=0, random_4k_operations=8,
        )
        self.foreign = b"foreign benchmark replacement!".ljust(65536, b"!")
        token = patch.object(benchmark.uuid, "uuid4", return_value=SimpleNamespace(hex="ownership"))
        token.start()
        self.addCleanup(token.stop)

    def run_benchmark(self, **kwargs):
        return benchmark.run_benchmark(self.root, 1, "fixture", settings=self.settings, **kwargs)

    def replace_file(self):
        self.path.rename(self.path.with_suffix(".original"))
        self.path.write_bytes(self.foreign)

    def test_creation_collision_never_deletes_foreign_file(self):
        def progress(_percent, message):
            if message == "Writing temporary benchmark file":
                self.path.write_bytes(self.foreign)

        with self.assertRaises((benchmark.BenchmarkError, OSError)):
            self.run_benchmark(progress=progress)
        self.assertTrue(self.path.exists(), "Failed exclusive creation must not delete the collision")
        self.assertEqual(self.path.read_bytes(), self.foreign)

    def test_failed_creation_has_no_deletion_authorization_even_when_path_missing(self):
        with (
            patch.object(UnbufferedFile, "create_for_sequential_write", side_effect=PermissionError("create denied")),
            patch.object(OwnedTemporaryFile, "delete") as delete,
            patch.object(Path, "unlink") as unlink,
            self.assertRaisesRegex(benchmark.BenchmarkError, "UNPROVEN / INCOMPLETE"),
        ):
            self.run_benchmark()
        delete.assert_not_called()
        unlink.assert_not_called()

    def test_replacement_between_phases_receives_zero_random_writes(self):
        random_phase = benchmark._random_4k
        write = UnbufferedFile.write
        random_started = False
        random_writes = []

        def replace_before_random(*args, **kwargs):
            nonlocal random_started
            self.replace_file()
            random_started = True
            return random_phase(*args, **kwargs)

        def tracked_write(file, buffer, size):
            if random_started:
                random_writes.append(size)
            return write(file, buffer, size)

        with (
            patch.object(benchmark, "_random_4k", side_effect=replace_before_random),
            patch.object(UnbufferedFile, "write", tracked_write),
            self.assertRaises((benchmark.BenchmarkError, OSError)),
        ):
            self.run_benchmark(include_random_4k=True)
        self.assertEqual(random_writes, [], "Replacement must receive zero writes")
        self.assertEqual(self.path.read_bytes(), self.foreign)
        self.assertTrue(self.path.with_suffix(".original").exists())

    def test_replacement_before_cleanup_is_preserved(self):
        read_phase = benchmark._sequential_read

        def replace_after_read(*args, **kwargs):
            result = read_phase(*args, **kwargs)
            self.replace_file()
            return result

        with (
            patch.object(benchmark, "_sequential_read", side_effect=replace_after_read),
            self.assertRaises((benchmark.BenchmarkError, OSError)),
        ):
            self.run_benchmark()
        self.assertTrue(self.path.exists(), "Cleanup must preserve the replacement")
        self.assertEqual(self.path.read_bytes(), self.foreign)
        self.assertTrue(self.path.with_suffix(".original").exists())

    def test_renamed_owned_file_cannot_be_reported_as_complete_cleanup(self):
        read_phase = benchmark._sequential_read
        moved = self.root / "owned-moved-outside-test-directory.bin"

        def move_after_read(*args, **kwargs):
            result = read_phase(*args, **kwargs)
            self.path.rename(moved)
            return result

        with (
            patch.object(benchmark, "_sequential_read", side_effect=move_after_read),
            self.assertRaisesRegex(benchmark.BenchmarkError, "UNPROVEN / INCOMPLETE"),
        ):
            self.run_benchmark()
        self.assertTrue(moved.exists())

    def test_rename_before_random_phase_aborts_without_any_random_write(self):
        phase = benchmark._random_4k
        write = UnbufferedFile.write
        writes = []
        moved = self.root / "moved-before-random.bin"

        def move_then_run(*args, **kwargs):
            self.path.rename(moved)
            with patch.object(UnbufferedFile, "write", side_effect=AssertionError("No random writes")):
                return phase(*args, **kwargs)

        def track(file, buffer, size):
            writes.append(size)
            return write(file, buffer, size)

        with (
            patch.object(benchmark, "_random_4k", side_effect=move_then_run),
            patch.object(UnbufferedFile, "write", track),
            self.assertRaisesRegex(benchmark.BenchmarkError, "UNPROVEN / INCOMPLETE"),
        ):
            self.run_benchmark(include_random_4k=True)
        self.assertEqual(sum(writes), self.settings.file_size_bytes)
        self.assertTrue(moved.exists())

    def test_creation_identity_unavailable_prevents_first_write_and_deletion(self):
        with (
            patch.object(OwnedTemporaryFile, "_identity", side_effect=FileOwnershipError("identity unavailable")),
            patch.object(UnbufferedFile, "write") as write,
            patch.object(OwnedTemporaryFile, "delete") as delete,
            self.assertRaisesRegex(benchmark.BenchmarkError, "UNPROVEN / INCOMPLETE"),
        ):
            self.run_benchmark()
        write.assert_not_called()
        delete.assert_not_called()
        self.assertTrue(self.path.exists())
        self.assertEqual(self.path.stat().st_size, 0)

    def test_creation_handle_conflict_prevents_first_write_and_deletion(self):
        identity = OwnedTemporaryFile._identity

        def conflict(owner, handle):
            proof = identity(owner, handle)
            if owner._handle is not None and handle != owner._handle:
                return replace(proof, file_id=b"x" * 16)
            return proof

        with (
            patch.object(OwnedTemporaryFile, "_identity", conflict),
            patch.object(UnbufferedFile, "write") as write,
            patch.object(OwnedTemporaryFile, "delete") as delete,
            self.assertRaisesRegex(benchmark.BenchmarkError, "UNPROVEN / INCOMPLETE"),
        ):
            self.run_benchmark()
        write.assert_not_called()
        delete.assert_not_called()
        self.assertTrue(self.path.exists())

    def test_wrong_random_io_handle_is_rejected_even_when_original_path_is_unchanged(self):
        foreign = self.root / "foreign.bin"
        foreign.write_bytes(self.foreign)
        open_random = UnbufferedFile.open_for_random_access
        random_writes = []
        phase = benchmark._random_4k

        def run_random(*args, **kwargs):
            with patch.object(UnbufferedFile, "write", side_effect=lambda *_: random_writes.append(True)):
                return phase(*args, **kwargs)

        with (
            patch.object(UnbufferedFile, "open_for_random_access", side_effect=lambda _path: open_random(foreign)),
            patch.object(benchmark, "_random_4k", side_effect=run_random),
            patch.object(OwnedTemporaryFile, "delete") as delete,
            self.assertRaisesRegex(benchmark.BenchmarkError, "I/O identity changed.*UNPROVEN / INCOMPLETE"),
        ):
            self.run_benchmark(include_random_4k=True)
        self.assertEqual(random_writes, [])
        delete.assert_not_called()
        self.assertEqual(foreign.read_bytes(), self.foreign)
        self.assertTrue(self.path.exists())

    def test_reopened_identity_lookup_failure_is_latched_and_file_is_preserved(self):
        phase = benchmark._random_4k

        def fail_lookup(*args, **kwargs):
            with (
                patch.object(OwnedTemporaryFile, "_identity", side_effect=FileOwnershipError("lookup failed")),
                patch.object(UnbufferedFile, "write") as write,
            ):
                try:
                    return phase(*args, **kwargs)
                finally:
                    write.assert_not_called()

        with (
            patch.object(benchmark, "_random_4k", side_effect=fail_lookup),
            patch.object(OwnedTemporaryFile, "delete") as delete,
            self.assertRaisesRegex(benchmark.BenchmarkError, "UNPROVEN / INCOMPLETE"),
        ):
            self.run_benchmark(include_random_4k=True)
        delete.assert_not_called()  # A later successful lookup must not hide lost proof.
        self.assertTrue(self.path.exists())

    def test_exclusive_io_handles_block_replacement_after_proof_during_every_phase(self):
        checkpoints = {
            "Measuring sequential and sustained write speed",
            "Measuring sequential read speed",
            "Running optional random 4K write test",
            "Running optional random 4K read test",
        }
        checked = set()

        def progress(_percent, message):
            if message in checkpoints and message not in checked:
                with self.assertRaises(OSError) as blocked:
                    self.path.rename(self.path.with_suffix(".moved"))
                self.assertEqual(blocked.exception.winerror, 32)
                checked.add(message)

        self.run_benchmark(include_random_4k=True, progress=progress)
        self.assertEqual(checked, checkpoints)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cleanup_identity_lookup_failure_never_deletes_or_reports_complete(self):
        delete = OwnedTemporaryFile.delete
        messages = []

        def fail_cleanup(owner):
            with (
                patch.object(owner, "_identity", side_effect=FileOwnershipError("cleanup lookup failed")),
                patch.object(owner.kernel, "SetFileInformationByHandle") as disposition,
            ):
                try:
                    return delete(owner)
                finally:
                    disposition.assert_not_called()

        with (
            patch.object(OwnedTemporaryFile, "delete", fail_cleanup),
            self.assertRaisesRegex(benchmark.BenchmarkError, "UNPROVEN / INCOMPLETE.*original_identity=FileIdentity"),
        ):
            self.run_benchmark(progress=lambda _percent, message: messages.append(message))
        self.assertTrue(self.path.exists())
        self.assertNotIn("Benchmark complete", messages)

    def test_replacement_race_at_native_deletion_is_blocked(self):
        delete = OwnedTemporaryFile.delete
        attempts = []

        def guarded_delete(owner):
            disposition = owner.kernel.SetFileInformationByHandle

            def race(*args):
                with self.assertRaises(OSError) as blocked:
                    self.path.rename(self.path.with_suffix(".moved"))
                attempts.append(blocked.exception.winerror)
                return disposition(*args)

            with patch.object(owner.kernel, "SetFileInformationByHandle", side_effect=race):
                return delete(owner)

        with patch.object(OwnedTemporaryFile, "delete", guarded_delete):
            self.run_benchmark()
        self.assertEqual(attempts, [32])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_normal_counts_target_guards_and_handle_cleanup_remain_correct(self):
        write, read = UnbufferedFile.write, UnbufferedFile.read
        writes, reads, checks, progress = [], [], [], []

        def write_data(file, buffer, size):
            writes.append(size)
            return write(file, buffer, size)

        def read_data(file, buffer, size):
            reads.append(size)
            return read(file, buffer, size)

        def guard():
            checks.append(len(writes))

        with (
            patch.object(UnbufferedFile, "write", write_data),
            patch.object(UnbufferedFile, "read", read_data),
            patch.object(Path, "unlink", side_effect=AssertionError("No pathname deletion")),
        ):
            result = self.run_benchmark(
                include_random_4k=True, before_write=guard,
                progress=lambda percent, _message: progress.append(percent),
            )
        self.assertEqual(writes, [4096] * (16 + 8))
        self.assertEqual(reads, [4096] * (16 + 8))
        self.assertEqual(checks, [0, 0, 16])
        self.assertEqual(progress[-1], 100)
        self.assertGreater(result.sequential_write_mbps, 0)
        self.assertGreater(result.sequential_read_mbps, 0)
        self.assertGreater(result.random_4k_read_iops, 0)
        self.assertGreater(result.random_4k_write_iops, 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_target_guard_failure_before_random_reopen_still_blocks(self):
        count = 0

        def guard():
            nonlocal count
            count += 1
            if count == 3:
                raise benchmark.BenchmarkSafetyError("Physical target changed")

        with (
            patch.object(UnbufferedFile, "open_for_random_access") as reopen,
            self.assertRaisesRegex(benchmark.BenchmarkSafetyError, "Physical target changed"),
        ):
            self.run_benchmark(include_random_4k=True, before_write=guard)
        reopen.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])
