"""Hermetic storage-dispatch tests: no VHDX, disk, volume or pool is touched."""

import base64
import copy
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from usb_array_manager.models.vhdx_probe import VhdxDiskInfo
from usb_array_manager.services.benchmark import (
    BenchmarkSettings,
    _random_4k,
    _sequential_write,
    run_benchmark,
)
from usb_array_manager.services.vhdx_probe import (
    DiskPartVhdxRunner,
    VhdxProbeError,
    _benchmark_comparison,
)
from usb_array_manager.services.vhdx_write_target import (
    GUARD_FUNCTIONS,
    NATIVE_SOURCE,
    VHDX_IMAGE_ID_KIND,
)

IMAGE_PATH = r"\\?\Volume{11111111-1111-1111-1111-111111111111}\owned.vhdx"
VOLUME_PATH = "\\\\?\\Volume{22222222-2222-2222-2222-222222222222}\\"
EVIDENCE = {
    "path": IMAGE_PATH,
    "image_id": "33333333-3333-3333-3333-333333333333",
    "file_volume": 123,
    "file_index": 456,
    "logical_bytes": 8 * 1024**3,
    "disk_unique_id": "EXACT-VHDX-UID",
    "disk_object_id": "DISK-OBJECT",
    "physical_object_id": "PHYSICAL-OBJECT",
    "disk_number": 42,
    "partition_guid": None,
    "volume_path": None,
}

# Every Storage/native command used by the guard is replaced here. The only
# executable operations are object construction, identity assertions and counters.
FIXTURE = r"""
$script:writes=0; $script:reads=0
$script:native=[pscustomobject]@{path=$request.expected.path; image_id=$request.expected.image_id;
 file_volume=123; file_index=456; logical_bytes=8589934592; device_path='\\.\PhysicalDrive42'}
$script:disk=[pscustomobject]@{Number=42; UniqueId='EXACT-VHDX-UID'; ObjectId='DISK-OBJECT';
 BusType='File Backed Virtual'; Size=8589934592; IsBoot=$false; IsSystem=$false;
 IsReadOnly=$false; IsOffline=$false; HealthStatus='Healthy'; PartitionStyle='RAW'; NumberOfPartitions=0;
 LogicalSectorSize=512; PhysicalSectorSize=4096}
$script:image=[pscustomobject]@{ImagePath=$request.expected.path; Attached=$true; StorageType='VHDX';
 DevicePath='\\.\PhysicalDrive42'; Size=8589934592}
$script:physical=[pscustomobject]@{UniqueId='EXACT-VHDX-UID'; ObjectId='PHYSICAL-OBJECT';
 BusType='File Backed Virtual'; Size=8589934592; HealthStatus='Healthy'; CanPool=$true}
$script:msrType='{E3C9E316-0B5C-4DB8-817D-F92DF00215AE}'
$script:dataType='{EBD0A0A2-B9E5-4433-87C0-68B6B72699C7}'
# Actual Nov 7 MSR. Its last byte precedes the 16 MiB boundary.
$script:msr=[pscustomobject]@{Guid='{77777777-7777-7777-7777-777777777777}'; GptType=$script:msrType;
 DiskNumber=42; PartitionNumber=1; Offset=17408; Size=16759808; Type='Reserved';
 DriveLetter=[char]0; AccessPaths=@(); IsBoot=$false; IsSystem=$false; IsReadOnly=$false; IsOffline=$false}
$script:partition=[pscustomobject]@{Guid='44444444-4444-4444-4444-444444444444'; GptType=$script:dataType;
 DiskNumber=42; PartitionNumber=2; Offset=16777216; Size=8571052032; Type='Basic';
 DriveLetter=[char]0; AccessPaths=@(); IsBoot=$false; IsSystem=$false; IsReadOnly=$false; IsOffline=$false}
$script:children=@(); $script:layoutReads=0; $script:mutations=@(); $script:formatted=$false
if($request.expected.volume_path){
 $script:disk.PartitionStyle='GPT'; $script:disk.NumberOfPartitions=2
 $script:children=@($script:msr,$script:partition); $script:formatted=$true
}
$script:volume=[pscustomobject]@{Path='\\?\Volume{22222222-2222-2222-2222-222222222222}\'; FileSystem='NTFS'; HealthStatus='Healthy'}
function Read-NativeTarget($path) {
 $script:reads++
 if($scenario -eq 'during-query' -and $script:reads -ge 3){$script:native.device_path='\\.\PhysicalDrive90'}
 return $script:native.psobject.Copy()
}
function Get-DiskImage {param($ImagePath) if($scenario -eq 'missing-image'){return}; $script:image; if($scenario -eq 'ambiguous-image'){$script:image} }
function Get-Disk {param([Parameter(ValueFromPipeline=$true)]$InputObject)
 process {
  if($null -eq $InputObject -and $scenario -eq 'conflicting-peer'){$peer=$script:disk.psobject.Copy(); $peer.Number=90; $peer}
  else {$script:disk}
  if($null -eq $InputObject -and $scenario -eq 'ambiguous-disk'){$script:disk}
 }
}
function Get-PhysicalDisk {$script:physical; if($scenario -eq 'ambiguous-physical'){$script:physical}}
function Get-Partition {param([Parameter(ValueFromPipeline=$true)]$InputObject)
 process {
  if($script:disk.PartitionStyle -eq 'GPT' -and $script:mutations -notcontains 'New'){
   $script:layoutReads++
   if($scenario -eq 'delayed-msr' -and $script:layoutReads -ge 2){
    $script:children=@($script:msr); $script:disk.NumberOfPartitions=1
   }
  }
  $script:children
 }
}
function Get-Volume {param([Parameter(ValueFromPipeline=$true)]$InputObject)
 process {if($script:formatted -and $InputObject.Guid -eq $script:partition.Guid){$script:volume}}
}
function Initialize-Disk {param([Parameter(ValueFromPipeline=$true)]$InputObject,$PartitionStyle)
 process {
  $script:writes++; $script:mutations+='Initialize'; $script:disk.PartitionStyle='GPT'
  $script:children=@($script:msr)
  switch($scenario) {
   'after-initialize' {$script:native.image_id=[guid]::NewGuid().ToString()}
   'empty-gpt' {$script:children=@()}
   'delayed-msr' {$script:children=@()}
   'existing-data' {$script:children=@($script:partition)}
   'data-count-zero' {$script:children=@($script:partition)}
   'foreign-partition' {$script:msr.DiskNumber=90}
   'multiple-partitions' {$second=$script:msr.psobject.Copy(); $second.PartitionNumber=2; $script:children+= $second}
   'unsafe-msr' {$script:msr.IsSystem=$true}
   'oversized-msr' {$script:msr.Size=2147483648}
  }
  $script:disk.NumberOfPartitions=$script:children.Count
  if($scenario -eq 'data-count-zero'){$script:disk.NumberOfPartitions=0}
 }
}
function New-Partition {param([Parameter(ValueFromPipeline=$true)]$InputObject,[switch]$UseMaximumSize,$GptType)
 process {
  $script:writes++; $script:mutations+='New'
  if($scenario -eq 'delayed-msr' -and $script:layoutReads -lt 2){throw 'New-Partition preceded MSR discovery'}
  if($scenario -eq 'empty-gpt' -and $script:layoutReads -lt 2){throw 'Empty GPT was not rechecked'}
  if($script:children.Count -eq 0){$script:partition.PartitionNumber=1}
  $script:children+=$script:partition; $script:disk.NumberOfPartitions=$script:children.Count
  $observed=$script:partition.psobject.Copy()
  switch($scenario) {
   'new-returned-reserved' {$observed.GptType=$script:msrType}
   'new-returned-foreign' {$observed.DiskNumber=91}
   'new-returned-invalid-guid' {$observed.Guid='not-a-partition-guid'}
   'changed-data-role' {$script:partition.GptType=$script:msrType}
  }
  $observed
 }
}
function Format-Volume {param([Parameter(ValueFromPipeline=$true)]$InputObject,$FileSystem,$NewFileSystemLabel,[switch]$Confirm)
 process {$script:writes++; $script:mutations+='Format'; $script:formatted=$true}
}
function Add-PartitionAccessPath {param([Parameter(ValueFromPipeline=$true)]$InputObject,[switch]$AssignDriveLetter)
 process {$script:writes++; $script:mutations+='AssignDriveLetter'}
}
switch($scenario) {
 'renumber' {$script:disk.Number=99; $script:msr.DiskNumber=99; $script:partition.DiskNumber=99; $script:native.device_path='\\.\PhysicalDrive99'; $script:image.DevicePath='\\.\PhysicalDrive99'; $script:disk.ObjectId='NEW-DISK-INSTANCE'; $script:physical.ObjectId='NEW-PHYSICAL-INSTANCE'}
 'stale' {$script:image.DevicePath='\\.\PhysicalDrive90'}
 'wrong-disk' {$script:disk.UniqueId='OTHER-VHDX-UID'}
 'after-confirmation' {$script:native.image_id='55555555-5555-5555-5555-555555555555'}
 'missing-uid' {$script:disk.UniqueId=''}
 'missing-object' {$script:physical.ObjectId=''}
 'missing-uuid' {$script:native.image_id='00000000-0000-0000-0000-000000000000'}
 'missing-file-volume' {$script:native.file_volume=$null}
 'wrong-file' {$script:native.file_index=999}
 'wrong-bus' {$script:disk.BusType='USB'}
 'wrong-volume' {$script:volume.Path='\\?\Volume{66666666-6666-6666-6666-666666666666}\'}
}
"""


@unittest.skipUnless(os.name == "nt", "Windows PowerShell dispatch tests")
class ExactTargetDispatchTests(unittest.TestCase):
    def dispatch(self, scenario="correct", expected=None, script=None):
        expected = copy.deepcopy(EVIDENCE if expected is None else expected)
        prefix = "$ErrorActionPreference='Stop'\n$scenario='" + scenario + "'\n"
        if script is None:
            request = json.dumps({"path": IMAGE_PATH, "expected": expected}).replace(
                "'", "''"
            )
            script = (
                "$request='"
                + request
                + "'|ConvertFrom-Json\n"
                + GUARD_FUNCTIONS
                + FIXTURE
                + "\ntry {$target=Assert-VhdxTarget -RequireRaw; $script:writes++; "
                + "$evidence=$target.Evidence} catch {$failure=$_.Exception.Message}\n"
                + "[pscustomobject]@{writes=$script:writes; failure=$failure; evidence=$evidence}|ConvertTo-Json -Depth 5 -Compress"
            )
        # Keep this synthetic fixture off the Windows command line. Unlike the
        # shipped dispatch it includes all fake providers and mutation counters.
        bootstrap = "[Console]::InputEncoding=[Text.UTF8Encoding]::new($false); & ([scriptblock]::Create([Console]::In.ReadToEnd()))"
        encoded = base64.b64encode(bootstrap.encode("utf-16le")).decode()
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                encoded,
            ],
            input=(prefix + script).encode("utf-8"),
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return json.loads(result.stdout.decode("utf-8-sig"))

    def test_correct_exact_vhdx_target_succeeds(self):
        result = self.dispatch()
        self.assertEqual(result["writes"], 1)
        self.assertEqual(result["evidence"]["image_id"].lower(), EVIDENCE["image_id"])

    def test_disk_number_change_with_exact_identity_succeeds(self):
        result = self.dispatch("renumber")
        self.assertEqual(result["writes"], 1)
        self.assertEqual(result["evidence"]["disk_number"], 99)

    def test_stale_mapping_aborts_before_write(self):
        for scenario in ("stale", "missing-image", "during-query", "wrong-file", "conflicting-peer"):
            with self.subTest(scenario=scenario):
                result = self.dispatch(scenario)
                self.assertEqual(result["writes"], 0)
                self.assertTrue(result["failure"])

    def test_ambiguous_mapping_aborts_before_write(self):
        for scenario in ("ambiguous-image", "ambiguous-disk", "ambiguous-physical"):
            with self.subTest(scenario=scenario):
                result = self.dispatch(scenario)
                self.assertEqual(result["writes"], 0)
                self.assertIn("ambiguous", result["failure"].lower())

    def test_wrong_file_backed_virtual_disk_aborts(self):
        for scenario in ("wrong-disk", "wrong-bus"):
            with self.subTest(scenario=scenario):
                self.assertEqual(self.dispatch(scenario)["writes"], 0)

    def test_target_changes_after_confirmation_aborts(self):
        # EVIDENCE is the previously reviewed target. The actual dispatch sees
        # a different native UUID, even though number, size and bus still match.
        result = self.dispatch("after-confirmation")
        self.assertEqual(result["writes"], 0)
        self.assertIn("identity changed", result["failure"])

    def test_missing_identity_evidence_aborts(self):
        for scenario in (
            "missing-uid",
            "missing-object",
            "missing-uuid",
            "missing-file-volume",
        ):
            with self.subTest(scenario=scenario):
                result = self.dispatch(scenario)
                self.assertEqual(result["writes"], 0)
                self.assertIn("identity", result["failure"])

    def test_changed_volume_or_missing_partition_identity_aborts(self):
        for scenario, guid in (
            ("correct", "44444444-4444-4444-4444-444444444444"),
            ("wrong-volume", "44444444-4444-4444-4444-444444444444"),
            ("correct", None),
        ):
            with self.subTest(scenario=scenario, guid=guid):
                expected = dict(EVIDENCE, partition_guid=guid, volume_path=VOLUME_PATH)
                request = json.dumps({"path": IMAGE_PATH, "expected": expected})
                script = (
                    "$request='"
                    + request
                    + "'|ConvertFrom-Json\n"
                    + GUARD_FUNCTIONS
                    + FIXTURE
                )
                script += "\ntry {$null=Assert-VhdxTarget -RequireVolume; $script:writes++} catch {$failure=$_.Exception.Message}\n"
                script += "[pscustomobject]@{writes=$script:writes; failure=$failure}|ConvertTo-Json -Compress"
                result = self.dispatch(scenario, script=script)
                self.assertEqual(
                    result["writes"],
                    int(scenario == "correct" and guid is not None),
                    result,
                )

    def test_actual_preparation_revalidates_between_mutations(self):
        for scenario, writes in (
            ("correct", 3),
            ("renumber", 3),
            ("empty-gpt", 3),
            ("delayed-msr", 3),
            ("existing-data", 1),
            ("data-count-zero", 1),
            ("foreign-partition", 1),
            ("multiple-partitions", 1),
            ("unsafe-msr", 1),
            ("oversized-msr", 1),
            ("new-returned-reserved", 2),
            ("new-returned-foreign", 2),
            ("new-returned-invalid-guid", 2),
            ("changed-data-role", 2),
            ("after-confirmation", 0),
            ("after-initialize", 1),
        ):
            with (
                self.subTest(scenario=scenario),
                tempfile.TemporaryDirectory() as folder,
            ):
                path = Path(folder) / "fixture.txt"
                path.write_text("read-only file pin fixture")
                runner = DiskPartVhdxRunner()
                runner._write_targets[str(path).casefold()] = copy.deepcopy(EVIDENCE)
                with (
                    patch.object(runner, "_run_powershell", return_value="{}") as run,
                    self.assertRaises(VhdxProbeError),
                ):
                    runner._prepare_filesystem(path)
                actual = run.call_args.args[0]
                # Execute the real dispatch script and real native declaration,
                # replacing ALL native/storage calls before entering its body.
                actual = actual.replace("\n$pin=", "\n" + FIXTURE + "\n$pin=", 1)
                actual = (
                    "try {\n"
                    + actual
                    + "\n} catch {$failure=$_.Exception.Message}\n"
                    + (
                        "[pscustomobject]@{writes=$script:writes; mutations=$script:mutations; failure=$failure}|ConvertTo-Json -Compress"
                    )
                )
                # Discard the successful operation's evidence JSON; keep counters.
                actual = actual.replace(
                    ".Evidence | ConvertTo-Json -Compress", ".Evidence | Out-Null"
                )
                result = self.dispatch(scenario, script=actual)
                self.assertEqual(result["writes"], writes, result)
                self.assertEqual(bool(result["failure"]), writes != 3, result)
                self.assertEqual(result["mutations"], ["Initialize", "New", "Format"][:writes], result)
                if scenario == "after-initialize":
                    self.assertIn('"stage":"after-initialize-before-partition"', result["failure"])
                    self.assertIn('"field":"image_id"', result["failure"])
                    self.assertIn('"expected":', result["failure"])
                    self.assertIn('"observed":', result["failure"])

    def test_conflicting_identifier_namespace_aborts_before_write(self):
        result = self.dispatch(expected=dict(EVIDENCE, image_id_kind="VHDX_DATA_WRITE_GUID"))
        self.assertEqual(result["writes"], 0)
        self.assertIn("identity changed: image_id_kind", result["failure"])

    def test_native_helper_compiles_without_executing_storage(self):
        script = (
            "Add-Type -TypeDefinition @'\n"
            + NATIVE_SOURCE
            + "\n'@ -ErrorAction Stop; 'true'"
        )
        self.assertIs(self.dispatch(script=script), True)

    def test_normal_guarded_dispatch_fits_windows_command_limit(self):
        runner = DiskPartVhdxRunner()
        runner._write_targets["probe.vhdx"] = copy.deepcopy(EVIDENCE)
        with (
            patch.object(runner, "_run_powershell", return_value="{}") as run,
            self.assertRaises(VhdxProbeError),
        ):
            runner._prepare_filesystem(Path("probe.vhdx"))
        # Include the actual PowerShell wrapper and Windows argument encoding.
        with patch(
            "usb_array_manager.services.vhdx_probe.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=b"{}", stderr=b""),
        ) as launch:
            DiskPartVhdxRunner()._run_powershell(run.call_args.args[0])
        self.assertLess(len(subprocess.list2cmdline(launch.call_args.args[0])), 32767)

    def test_large_identity_dispatch_uses_stdin_without_losing_evidence(self):
        runner = DiskPartVhdxRunner()
        script = "# " + "large identity evidence " * 2000 + "\n'preserved'"
        with patch(
            "usb_array_manager.services.vhdx_probe.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=b"preserved", stderr=b""),
        ) as launch:
            self.assertEqual(runner._run_powershell(script), "preserved")
        self.assertIn(script.encode("utf-8"), launch.call_args.kwargs["input"])
        self.assertLess(len(subprocess.list2cmdline(launch.call_args.args[0])), 32767)
        # Execute only benign text through the real long-command transport.
        self.assertEqual(runner._run_powershell(script), "preserved")


class BenchmarkWriteBoundaryTests(unittest.TestCase):
    def test_initial_capture_requires_capability_unique_identity(self):
        runner = DiskPartVhdxRunner()
        for unique, identity in (("", "EXACT-VHDX-UID"), ("EXACT-VHDX-UID", "OTHER")):
            with self.subTest(unique=unique, identity=identity):
                disk = VhdxDiskInfo(
                    42,
                    identity,
                    "File Backed Virtual",
                    "SSD",
                    True,
                    "OK",
                    "Healthy",
                    storage_unique_id=unique,
                )
                with (
                    patch.object(runner, "_run_powershell") as query,
                    self.assertRaises(VhdxProbeError),
                ):
                    runner._capture_write_target(Path("probe.vhdx"), disk)
                query.assert_not_called()

    def test_initial_capture_anchors_exact_provider_identity(self):
        runner = DiskPartVhdxRunner()
        disk = VhdxDiskInfo(
            42,
            "EXACT-VHDX-UID",
            "File Backed Virtual",
            "SSD",
            True,
            "OK",
            "Healthy",
            storage_unique_id="EXACT-VHDX-UID",
            storage_object_id="PHYSICAL-OBJECT",
        )
        with patch.object(
            runner, "_query_write_target", return_value=copy.deepcopy(EVIDENCE)
        ) as query:
            runner._capture_write_target(Path("probe.vhdx"), disk)
        self.assertEqual(
            query.call_args.args[1],
            {"disk_unique_id": "EXACT-VHDX-UID"},
        )
        self.assertEqual(runner._expected_write_target(Path("probe.vhdx")), EVIDENCE)

    @staticmethod
    def performance_disk(storage_uid):
        return VhdxDiskInfo(
            42, storage_uid, "File Backed Virtual", "Unspecified", True, "OK", "Healthy",
            size_bytes=EVIDENCE["logical_bytes"], size_is_exact=True, storage_unique_id=storage_uid,
        )

    def test_capture_confirms_same_storage_id_across_provider_spellings(self):
        # Get-Disk supplied the compact ID; PowerShell serialized the same
        # value in standard GUID form in the confirmed attachment receipt.
        compact = "60022480604EB08B03A209248234D24A"
        standard = "60022480-604E-B08B-03A2-09248234D24A"
        path = Path(IMAGE_PATH)
        for inventory_id, receipt_id in (
            (compact, standard),
            ("{" + standard.lower() + "}", compact),
            ("vendor.disc:7-e", "vendor.disc:7-e"),
        ):
            with self.subTest(inventory_id=inventory_id, receipt_id=receipt_id):
                runner = DiskPartVhdxRunner()
                current = dict(EVIDENCE, disk_unique_id=receipt_id, image_id_kind=VHDX_IMAGE_ID_KIND)
                confirmed = dict(current, attachment_verified=True)
                with patch.object(runner, "_query_write_target", return_value=current) as query:
                    runner._capture_write_target(path, self.performance_disk(inventory_id), ownership=confirmed)
                query.assert_called_once()
                observed_path, expected, operation = query.call_args.args
                self.assertEqual(observed_path, path)
                self.assertIn("-RequireRaw", operation)
                allowed_ids = {inventory_id.upper(), receipt_id.upper(), receipt_id.strip("{}").upper(),
                               inventory_id.strip("{}").upper()}
                self.assertIn(expected["disk_unique_id"].upper(), allowed_ids)
                self.assertEqual(confirmed["disk_unique_id"], receipt_id)
                for field in ("path", "image_id", "image_id_kind", "file_volume", "file_index", "logical_bytes",
                              "disk_object_id", "physical_object_id"):
                    self.assertEqual(expected[field], confirmed[field])
                self.assertEqual(runner._expected_write_target(path), current)

    def test_capture_rejects_conflicting_or_incomplete_ownership_before_query(self):
        compact = "60022480604EB08B03A209248234D24A"
        standard = "60022480-604E-B08B-03A2-09248234D24A"
        for inventory_id, receipt_id, overrides in (
            (compact, standard[:-1] + "B", {}),
            (compact, "6002-2480604E-B08B-03A2-09248234D24A", {}),
            ("vendor.disc:7-e", "vendor.disc:7e", {}),
            (compact, standard, {"physical_object_id": None}),
            (compact, standard, {"attachment_verified": False}),
        ):
            with self.subTest(inventory_id=inventory_id, receipt_id=receipt_id, overrides=overrides):
                runner = DiskPartVhdxRunner()
                confirmed = dict(EVIDENCE, disk_unique_id=receipt_id, image_id_kind=VHDX_IMAGE_ID_KIND,
                                 attachment_verified=True)
                confirmed.update(overrides)
                with patch.object(runner, "_query_write_target") as query:
                    with self.assertRaises(VhdxProbeError):
                        runner._capture_write_target(Path(IMAGE_PATH), self.performance_disk(inventory_id),
                                                     ownership=confirmed)
                query.assert_not_called()
                self.assertFalse(runner._write_targets)

    def test_missing_cached_proof_fails_closed(self):
        runner = DiskPartVhdxRunner()
        with (
            patch.object(runner, "_run_powershell") as query,
            self.assertRaisesRegex(VhdxProbeError, "Missing exact"),
        ):
            runner._prepare_filesystem(Path("unknown.vhdx"))
        query.assert_not_called()

    def test_incomplete_cached_proof_cannot_authorize_preparation(self):
        for field in EVIDENCE.keys() - {"disk_number", "partition_guid", "volume_path"}:
            with self.subTest(field=field):
                runner = DiskPartVhdxRunner()
                proof = dict(EVIDENCE)
                del proof[field]
                runner._write_targets["probe.vhdx"] = proof
                with (
                    patch.object(runner, "_run_powershell") as query,
                    self.assertRaisesRegex(VhdxProbeError, "Missing exact"),
                ):
                    runner._prepare_filesystem(Path("probe.vhdx"))
                query.assert_not_called()

    def test_benchmark_checks_before_directory_creation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            guard = Mock(side_effect=VhdxProbeError("Changed after confirmation"))
            with (
                patch("usb_array_manager.services.benchmark._validate_alignment"),
                patch.object(Path, "mkdir") as mkdir,
                self.assertRaises(VhdxProbeError),
            ):
                run_benchmark(root, 1, "X:", before_write=guard)
            mkdir.assert_not_called()

    def test_sequential_and_random_check_before_writing_handles(self):
        settings = BenchmarkSettings()
        for operation, factory in (
            (_sequential_write, "create_for_sequential_write"),
            (_random_4k, "open_for_random_access"),
        ):
            with self.subTest(operation=operation.__name__):
                guard = Mock(side_effect=VhdxProbeError("Exact identity changed"))
                ownership = (
                    {"created_file_callback": Mock()}
                    if operation is _sequential_write else {"owner": Mock()}
                )
                with (
                    patch("usb_array_manager.services.benchmark.AlignedBuffer"),
                    patch(
                        "usb_array_manager.services.benchmark.UnbufferedFile." + factory
                    ) as open_file,
                    self.assertRaises(VhdxProbeError),
                ):
                    operation(
                        Path("unused"), settings, Mock(), threading.Event(), guard,
                        **ownership,
                    )
                open_file.assert_not_called()
                guard.assert_called_once()

    def test_mapping_changes_during_direct_benchmark_aborts_virtual_write(self):
        guard = Mock(side_effect=(None, VhdxProbeError("Mapping became stale")))

        @contextmanager
        def target():
            yield guard

        with (
            patch("usb_array_manager.services.vhdx_probe.run_benchmark") as run,
            self.assertRaisesRegex(VhdxProbeError, "stale"),
        ):
            _benchmark_comparison(
                SimpleNamespace(slot=1),
                Path("direct"),
                Path("virtual"),
                BenchmarkSettings(),
                None,
                target,
            )
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], Path("direct"))

    def test_missing_guard_cannot_start_either_benchmark(self):
        @contextmanager
        def target():
            yield None

        with (
            patch("usb_array_manager.services.vhdx_probe.run_benchmark") as run,
            self.assertRaisesRegex(VhdxProbeError, "Missing exact"),
        ):
            _benchmark_comparison(
                SimpleNamespace(slot=1),
                Path("direct"),
                Path("virtual"),
                BenchmarkSettings(),
                None,
                target,
            )
        run.assert_not_called()

    def test_exact_volume_root_required_without_letter_fallback(self):
        runner = DiskPartVhdxRunner()
        runner._write_targets["probe.vhdx"] = dict(
            EVIDENCE, volume_path=VOLUME_PATH, partition_guid="partition"
        )
        with (
            patch.object(runner, "revalidate_benchmark_target") as validate,
            self.assertRaisesRegex(VhdxProbeError, "differs"),
            runner.benchmark_target(Path("probe.vhdx"), Path("V:\\")),
        ):
            self.fail("Guard permitted drive-letter fallback")
        validate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
