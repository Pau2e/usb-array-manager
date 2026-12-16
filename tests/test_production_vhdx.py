import copy
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from test_host_preparation import member
from test_vhdx_validation_state import successful_validation
from usb_array_manager.models.saved_raid10_plan import SavedRaid10Plan
from usb_array_manager.services.host_preparation import (
    HostPreparationService,
    PreparationStore,
)
from usb_array_manager.services.production_vhdx import (
    PHRASE,
    VERIFY_PHRASE,
    ProductionConfirmation,
    ProductionError,
    ProductionManifest,
    ProductionVhdxService,
    verify_collection,
    digest,
)
from usb_array_manager.services.raid_backend import VhdxStorageSpacesBackend
from usb_array_manager.services.slot_store import SlotStore


class FakeProductionRunner:
    def __init__(self):
        self.files = {}
        self.attached = set()
        self.calls = []
        self.fail_create = None
        self.fail_attach = None
        self.fail_detach = None
        self.mutate_rows = lambda rows: rows
        self.on_snapshot = lambda: None

    def validate_hosts(self, hosts, protected):
        self.calls.append(("exclusions", tuple(h.slot for h in hosts)))

    def file_exists(self, path):
        self.calls.append(("collision", path))
        return path in self.files

    def check_paths(self, paths):
        self.calls.append(("check_paths", paths))

    def prepare_paths(self, paths):
        self.calls.append(("prepare_paths", paths))
        if any(path in self.files for path in paths):
            raise ProductionError("Collision")

    def create(self, path, size, image_id):
        self.calls.append(("create", path, size))
        if path in self.files:
            raise ProductionError("Collision; never overwrite")
        if self.fail_create == path:
            raise ProductionError("Injected creation failure")
        ownership = {
            "file_key": {"file_index": len(self.files) + 1},
            "image_id": image_id,
            "logical_bytes": size,
            "dynamic": True,
        }
        self.files[path] = copy.deepcopy(ownership)
        return ownership

    def assert_owned(self, m):
        if self.files.get(m["path"]) != m["ownership"]:
            raise ProductionError("Ownership changed or file missing")

    def is_attached(self, path):
        return path in self.attached

    def attach(self, m):
        self.calls.append(("attach", m["path"]))
        self.assert_owned(m)
        if self.fail_attach == m["path"]:
            raise ProductionError("Injected attachment failure")
        self.attached.add(m["path"])

    def inspect_together(self, members):
        self.calls.append(("snapshot", len(self.attached)))
        rows = []
        for slot, m in members.items():
            n = 50 + int(slot)
            rows.append(
                dict(
                    path=m["path"],
                    attached=m["path"] in self.attached,
                    image_id=m["ownership"]["image_id"],
                    image_type="VHDX",
                    logical_bytes=m["logical_bytes"],
                    disk_size=m["logical_bytes"],
                    physical_size=m["logical_bytes"],
                    bus_type="File Backed Virtual",
                    physical_bus_type="File Backed Virtual",
                    health="Healthy",
                    physical_health="Healthy",
                    partition_style="RAW",
                    partition_count=0,
                    is_system=False,
                    is_boot=False,
                    can_pool=True,
                    cannot_pool=[],
                    other_cannot_pool="",
                    disk_number=n,
                    disk_unique_id=f"virtual-unique-{slot}",
                    physical_unique_id=f"virtual-unique-{slot}",
                    physical_object_id=f"physical-object-{slot}",
                    physical_device_id=str(n),
                    device_path=rf"\\.\PhysicalDrive{n}",
                )
            )
        self.on_snapshot()
        return self.mutate_rows(rows)

    def detach(self, path):
        self.calls.append(("detach", path))
        if path == self.fail_detach:
            raise ProductionError("Injected detach failure")
        self.attached.discard(path)

    def close(self):
        self.calls.append(("close",))


class ProductionVhdxTests(unittest.TestCase):
    def setUp(self):
        # Fake members use real-looking letters; the checkout's own drive must not block them.
        patcher = patch("usb_array_manager.services.raid_backend.running_application_drives", return_value=frozenset())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.devices = [member(slot, "NTFS") for slot in range(1, 5)]
        self.slots = SlotStore(self.root / "slots.json")
        for d in self.devices:
            self.slots.assign(d, d.slot)
        self.preparation = HostPreparationService(
            self.slots,
            PreparationStore(self.root / "prepared.json"),
            detector=lambda: self.devices,
            formatter=Mock(),
            elevated=lambda: True,
            protected=(),
        )
        for slot in range(1, 5):
            self.preparation.recheck(slot)
        self.plan = SavedRaid10Plan(((1, 2), (3, 4)), "2026-10-16")
        self.backend = VhdxStorageSpacesBackend()
        self.temporary_proof()
        self.runner = FakeProductionRunner()
        self.manifest = ProductionManifest(self.root / "production.json")
        self.service = self.make_service()

    def temporary_proof(self):
        result = successful_validation()
        self.backend.record_together(result, self.devices, self.plan)
        self.preparation.record_validation(self.devices, result)

    def make_service(self):
        return ProductionVhdxService(
            self.preparation,
            self.backend,
            lambda: self.plan,
            self.manifest,
            runner_factory=lambda: self.runner,
            detector=lambda: self.devices,
        )

    def create(self):
        review = self.service.review()
        return self.service.create(ProductionConfirmation(review, PHRASE))

    def test_success_equal_calculated_dynamic_raw_files_shared_canpool_then_detach(
        self,
    ):
        with patch("subprocess.run") as commands:
            result = self.create()
            commands.assert_not_called()
        self.assertEqual(result["state"], "READY")
        self.assertEqual(len(self.runner.files), 4)
        sizes = {call[2] for call in self.runner.calls if call[0] == "create"}
        self.assertEqual(
            sizes, {self.backend.production_plan(self.plan, self.devices).logical_bytes}
        )
        self.assertNotEqual(sizes, {8 * 1024**3})
        self.assertTrue(all(file["dynamic"] for file in self.runner.files.values()))
        self.assertFalse(self.runner.attached)
        self.assertTrue(
            all(m["detach"] == "DETACHED CLEANLY" for m in result["members"].values())
        )
        self.assertTrue(
            all(
                m["virtual_identity"]["partition_style"] == "RAW"
                for m in result["members"].values()
            )
        )
        snapshots = [c for c in self.runner.calls if c[0] == "snapshot"]
        self.assertEqual(snapshots, [("snapshot", 4), ("snapshot", 4)])
        self.assertTrue(
            all(
                m["created_at"]
                and m["host_key"]["physical"]
                and m["ownership"]
                and m["role"]
                for m in result["members"].values()
            )
        )
        self.assertEqual(self.service.inspect()["verified"], 4)
        self.preparation.formatter.format.assert_not_called()

    def test_creation_requires_all_prepared_and_temporary_session_proof(self):
        self.preparation._record(2, "NEEDS REVIEW", "failed prior operation")
        with self.assertRaises(ProductionError):
            self.service.review()
        self.preparation.recheck(2)
        with self.assertRaises(ProductionError):
            self.service.review()  # Recheck invalidated temporary proof.
        self.temporary_proof()
        self.service.review()
        self.backend.record_together(None)
        with self.assertRaises(ProductionError):
            self.service.review()
        self.assertFalse(self.runner.files)

    def test_cleanup_or_canpool_failure_cannot_authorize_production(self):
        result = successful_validation()
        broken = replace(
            result,
            members=(
                replace(result.members[0], may_remain_attached=True),
                *result.members[1:],
            ),
        )
        self.backend.record_together(broken, self.devices, self.plan)
        with self.assertRaises(ProductionError):
            self.service.review()
        self.assertFalse(self.manifest.path.exists())

    def test_typed_confirmation_no_single_click_execution(self):
        review = self.service.review()
        self.assertFalse(self.runner.files)
        for phrase in ("", PHRASE.lower(), PHRASE + " ", "CREATE POOL"):
            with self.subTest(phrase=phrase), self.assertRaises(ProductionError):
                self.service.create(ProductionConfirmation(review, phrase))
        self.assertFalse(self.manifest.path.exists())

    def test_paths_are_authoritative_guids_not_letters(self):
        review = self.service.review()
        for host, path in zip(self.devices, review.paths):
            self.assertEqual(
                path,
                host.host_volumes[0].identity
                + f"USBArrayManager\\slot{host.slot}.vhdx",
            )
            self.assertNotIn(host.drive_letters[0], path)
        self.assertIn("VHDX FILE CREATION ONLY", review.describe())

    def test_existing_last_target_blocks_every_creation_and_never_changes_file(self):
        path = self.service.review().paths[3]
        original = {"unowned": "existing user file"}
        self.runner.files[path] = original.copy()
        with self.assertRaisesRegex(ProductionError, "EXISTING PRODUCTION FILE"):
            self.service.review()
        self.assertEqual(self.runner.files, {path: original})
        self.assertFalse(any(c[0] == "create" for c in self.runner.calls))
        self.assertFalse(self.manifest.path.exists())

    def test_collision_after_review_also_blocks_before_any_modification(self):
        review = self.service.review()
        self.runner.files[review.paths[0]] = {"unowned": True}
        with self.assertRaises(ProductionError):
            self.service.create(ProductionConfirmation(review, PHRASE))
        self.assertFalse(self.manifest.path.exists())
        self.assertFalse(any(c[0] == "create" for c in self.runner.calls))

    def test_partial_creation_stops_retains_files_and_manifest_no_retry(self):
        review = self.service.review()
        self.runner.fail_create = review.paths[2]
        with self.assertRaises(ProductionError):
            self.service.create(ProductionConfirmation(review, PHRASE))
        data = self.manifest.load()
        self.assertEqual(data["state"], "INCOMPLETE")
        self.assertEqual(len(self.runner.files), 2)
        self.assertEqual(
            {s for s, m in data["members"].items() if m["created_at"]}, {"1", "2"}
        )
        self.assertFalse(any(c[0] == "attach" for c in self.runner.calls))
        self.assertFalse(
            any(c[0] == "create" and c[1] == review.paths[3] for c in self.runner.calls)
        )
        with self.assertRaises(ProductionError):
            self.service.create(ProductionConfirmation(review, PHRASE))
        self.assertEqual(self.service.inspect()["state"], "NEEDS REVIEW")

    def test_changed_size_shows_new_size_and_requires_new_review(self):
        review = self.service.review()
        self.devices = [
            replace(
                d,
                host_volumes=(
                    replace(
                        d.host_volumes[0],
                        capacity_bytes=25 * 1024**3,
                        free_bytes=25 * 1024**3,
                    ),
                ),
            )
            for d in self.devices
        ]
        for slot in range(1, 5):
            self.preparation.recheck(slot)
        self.temporary_proof()
        with self.assertRaisesRegex(ProductionError, "size changed from"):
            self.service.create(ProductionConfirmation(review, PHRASE))
        self.assertFalse(self.runner.files)

    def test_changed_free_space_rechecked_and_blocks_without_shrinking_size(self):
        review = self.service.review()
        first = self.devices[0]
        self.devices[0] = replace(
            first, host_volumes=(replace(first.host_volumes[0], free_bytes=1024**3),)
        )
        with self.assertRaisesRegex(ProductionError, "Free-space requirement"):
            self.service.create(ProductionConfirmation(review, PHRASE))
        self.assertFalse(self.runner.files)

    def test_changed_host_guid_or_identity_never_gets_recreated(self):
        review = self.service.review()
        self.devices[0] = replace(self.devices[0], serial_number="CHANGED")
        with self.assertRaises(Exception):
            self.service.create(ProductionConfirmation(review, PHRASE))
        self.assertFalse(self.runner.files)

    def test_every_destination_is_checked_before_first_create(self):
        self.create()
        first_creation = next(
            i for i, c in enumerate(self.runner.calls) if c[0] == "create"
        )
        checks = {
            c[1] for c in self.runner.calls[:first_creation] if c[0] == "collision"
        }
        self.assertEqual(checks, set(self.runner.files))

    def test_attach_failure_stops_and_detaches_owned_members_without_deleting_files(
        self,
    ):
        self.runner.fail_attach = self.service.review().paths[1]
        with self.assertRaises(ProductionError):
            self.create()
        self.assertEqual(len(self.runner.files), 4)
        self.assertFalse(self.runner.attached)
        self.assertEqual(len([c for c in self.runner.calls if c[0] == "attach"]), 2)
        self.assertNotEqual(self.manifest.load()["state"], "READY")

    def test_bad_shared_identity_type_size_path_health_canpool_and_raw_state_rejected(
        self,
    ):
        for field, value in (
            ("path", "wrong"),
            ("disk_size", 123),
            ("physical_size", 123),
            ("bus_type", "USB"),
            ("physical_bus_type", "USB"),
            ("can_pool", False),
            ("cannot_pool", ["Not Healthy"]),
            ("health", "Unknown"),
            ("physical_health", "Warning"),
            ("partition_style", "GPT"),
            ("partition_count", 1),
            ("attached", False),
            ("disk_unique_id", "wrong"),
            ("device_path", r"\\.\PhysicalDrive999"),
        ):
            with self.subTest(field=field):
                # Isolated artifact store for each failure, never real disk operations.
                self.manifest = ProductionManifest(self.root / (field + ".json"))
                self.runner = FakeProductionRunner()
                self.service = self.make_service()
                self.runner.mutate_rows = lambda rows, f=field, v=value: [
                    dict(rows[0], **{f: v}),
                    *rows[1:],
                ]
                with self.assertRaises(ProductionError):
                    self.create()
                self.assertEqual(len(self.runner.files), 4)
                self.assertFalse(self.runner.attached)
                self.assertIsNone(self.service.verified_generation)

    def test_duplicate_virtual_identity_or_extra_member_is_ambiguous(self):
        result = self.create()
        rows = self.runner.inspect_together(result["members"])
        for r in rows:
            r["attached"] = True
        for bad in (
            rows[:3],
            rows + [rows[0]],
            [dict(rows[0], image_id=rows[1]["image_id"]), *rows[1:]],
        ):
            with self.assertRaises(ProductionError):
                verify_collection(bad, result["members"])

    def test_detach_failure_reports_review_and_attempts_all_others(self):
        self.runner.fail_detach = self.service.review().paths[2]
        with self.assertRaisesRegex(ProductionError, "detach failure"):
            self.create()
        self.assertEqual(len(self.runner.files), 4)
        self.assertEqual(len([c for c in self.runner.calls if c[0] == "detach"]), 4)
        self.assertNotEqual(self.manifest.load()["state"], "READY")

    def test_restart_inspects_files_without_attaching_and_explicit_verification_required(
        self,
    ):
        self.create()
        self.runner.calls.clear()
        restarted = self.make_service()
        result = restarted.inspect()
        self.assertEqual(result["state"], "STALE")
        self.assertEqual(result["created"], 4)
        self.assertEqual(result["verified"], 0)
        self.assertFalse(
            any(c[0] in {"attach", "create", "detach"} for c in self.runner.calls)
        )
        with self.assertRaises(ProductionError):
            restarted.verify_existing("", result["generation"])
        restarted.verify_existing(VERIFY_PHRASE, result["generation"], expected_manifest_digest=digest(self.manifest.load()))
        self.assertEqual(restarted.inspect()["verified"], 4)
        self.assertEqual(len(self.runner.files), 4)

    def test_missing_replaced_resized_file_or_manifest_identity_is_stale_no_recreation(
        self,
    ):
        data = self.create()
        path = data["members"]["1"]["path"]
        original = copy.deepcopy(self.runner.files[path])
        for replacement in (
            None,
            dict(original, image_id="CHANGED"),
            dict(original, logical_bytes=123),
        ):
            if replacement is None:
                self.runner.files.pop(path, None)
            else:
                self.runner.files[path] = replacement
            state = self.service.inspect()
            self.assertEqual(state["state"], "NEEDS REVIEW")
            self.assertEqual(state["verified"], 0)
            self.runner.files[path] = copy.deepcopy(original)
        self.assertEqual(self.service.inspect()["state"], "STALE")
        self.assertEqual(len([c for c in self.runner.calls if c[0] == "create"]), 4)

    def test_virtual_disk_numbers_are_volatile_not_persistent_identity(self):
        data = self.create()
        generation = data["generation"]

        def renumber(rows):
            return [
                dict(
                    r,
                    disk_number=r["disk_number"] + 20,
                    physical_device_id=str(r["disk_number"] + 20),
                    device_path=rf"\\.\PhysicalDrive{r['disk_number'] + 20}",
                )
                for r in rows
            ]

        self.runner.mutate_rows = renumber
        self.service.verify_existing(VERIFY_PHRASE, generation, expected_manifest_digest=digest(self.manifest.load()))
        self.assertEqual(self.service.inspect()["verified"], 4)

    def test_unsafe_observation_invalidates_old_temporary_proof_until_new_validation(
        self,
    ):
        old = self.devices[0]
        self.devices[0] = replace(old, health_status="Warning")
        self.service.observe(self.devices)
        self.devices[0] = old
        with self.assertRaises(ProductionError):
            self.service.review()
        self.temporary_proof()
        self.service.review()

    def test_bad_manifest_is_never_treated_as_absent(self):
        self.manifest.path.write_text('{"schema_version":99}')
        with self.assertRaises(ProductionError):
            self.service.review()
        self.assertFalse(self.runner.files)

    def test_host_guid_and_filesystem_change_invalidate_existing_verification(self):
        self.create()
        original = self.devices[0]
        for changed in (
            replace(original, filesystem_types=("FAT32",)),
            replace(
                original,
                host_volumes=(replace(original.host_volumes[0], identity="unproven"),),
            ),
            replace(original, is_system_disk=True),
        ):
            self.devices[0] = changed
            self.assertEqual(self.service.inspect()["state"], "NEEDS REVIEW")
        self.assertEqual(len(self.runner.files), 4)

    def test_host_change_during_final_detach_never_publishes_ready(self):
        original_detach = self.runner.detach

        def detach(path):
            original_detach(path)
            if not self.runner.attached:
                self.devices[0] = replace(self.devices[0], health_status="Warning")

        self.runner.detach = detach
        with self.assertRaises(Exception):
            self.create()
        self.assertFalse(self.runner.attached)
        self.assertEqual(len(self.runner.files), 4)
        self.assertNotEqual(self.manifest.load()["state"], "READY")

    def test_saved_plan_change_invalidates_production_proof_immediately(self):
        self.create()
        self.plan = replace(self.plan, saved_at="2026-10-17")
        self.assertFalse(self.service.observe(self.devices))
        self.assertIsNone(self.service.verified_generation)
        self.assertEqual(self.service.inspect()["state"], "NEEDS REVIEW")
        self.assertEqual(len(self.runner.files), 4)

    def test_admin_and_backing_exclusion_failures_create_nothing(self):
        self.preparation.elevated = lambda: False
        with self.assertRaises(ProductionError):
            self.service.review()
        self.preparation.elevated = lambda: True
        with patch.object(
            self.runner, "validate_hosts", side_effect=ProductionError("protected disk")
        ):
            with self.assertRaises(ProductionError):
                self.service.review()
        self.assertFalse(self.runner.files)
        self.assertFalse(self.manifest.path.exists())

    def test_atomic_manifest_status_readers_do_not_block_windows_commit(self):
        from concurrent.futures import ThreadPoolExecutor

        data = self.create()

        def write():
            for index in range(20):
                # Each commit must be based on the latest loaded revision.
                value = self.manifest.load()
                value["status_counter"] = index
                self.manifest.save(value)

        def read():
            for _ in range(60):
                value = self.manifest.load()
                self.assertEqual(value["generation"], data["generation"])
                self.assertEqual(set(value["members"]), {"1", "2", "3", "4"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            writer, reader = pool.submit(write), pool.submit(read)
            writer.result()
            reader.result()
        self.assertEqual(self.manifest.load()["status_counter"], 19)
