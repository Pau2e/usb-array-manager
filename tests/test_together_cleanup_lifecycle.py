"""Real file ownership and durable receipts around fake virtual-disk operations."""

import os
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_vhdx_together as fixtures
from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate
from usb_array_manager.services.production_vhdx import token as virtual_disk_token


@unittest.skipUnless(os.name == "nt", "Windows-native file ownership")
class TogetherCleanupLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.TogetherWorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.store = PreparationStore(self.fixture.root / "state.json")
        self.gate = ProbeCleanupGate(self.store)
        self.tokens = self.gate.begin_together(self.fixture.devices)

    def records(self):
        return self.store.load()["probe_cleanup"]["records"]

    def run_validation(self, runner, receipt=None):
        result = self.fixture.run_validation(
            runner, receipt=receipt or (lambda member: self.gate.update_together(self.tokens, member)),
        )
        self.gate.complete_together(self.tokens, result)
        return result

    def test_service_receipts_resolve_normal_cleanup_and_keep_eight_gib(self):
        runner = fixtures.FakeTogetherRunner()
        checkpoints = []

        def checkpoint(member):
            self.gate.update_together(self.tokens, member)
            saved = self.records()[member.slot - 1]
            self.assertEqual(saved["state"], "RUNNING")
            self.assertEqual(saved["result"]["cleanup_identity"], member.cleanup_identity)
            checkpoints.append(member)

        result = self.run_validation(runner, checkpoint)
        self.assertEqual(result.status, "READY", result.diagnostic_details)
        self.assertEqual(len(checkpoints), 8)
        self.assertEqual({record["state"] for record in self.records()}, {"RESOLVED"})
        self.assertTrue(all(member.cleanup_attachment_identity["logical_bytes"] == 8192 * 1024**2
                            for member in checkpoints[4:]))
        self.assertFalse(ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())
        self.fixture.assert_clean()

    def test_native_uuid_spelling_and_compact_storage_ids_complete_real_lifecycle(self):
        runner = fixtures.FakeTogetherRunner()
        attach = runner.attach
        capture = runner.capture_probe_attachment

        def attach_compact_id(path, *, prepare_filesystem):
            disk = attach(path, prepare_filesystem=prepare_filesystem)
            # Windows Storage exposes compact IDs; the native proof serializes
            # the same 128-bit value as a UUID. Exercise both adapters together.
            unique = f"{0x600224800138FFD846395B63F09BB441 + int(path.stem[4:]):032X}"
            disk = replace(disk, identity=unique, storage_unique_id=unique)
            runner.attached[path] = disk
            return disk

        def capture_formatted_id(path, owner):
            attachment = capture(path, owner)
            attachment.native.unique_id = virtual_disk_token(attachment.native.unique_id)
            return attachment

        runner.attach = attach_compact_id
        runner.capture_probe_attachment = capture_formatted_id
        result = self.run_validation(runner)
        self.assertEqual(result.status, "READY", result.diagnostic_details)
        for member in result.members:
            raw = member.disk.storage_unique_id
            receipt = member.cleanup_attachment_identity["disk_unique_id"]
            self.assertNotEqual(raw, receipt)
            self.assertEqual(virtual_disk_token(raw), virtual_disk_token(receipt))
        self.assertEqual({record["state"] for record in self.records()}, {"RESOLVED"})
        self.assertFalse(ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())
        self.fixture.assert_clean()

    def test_one_native_detach_failure_persists_only_that_member_unresolved(self):
        result = self.run_validation(fixtures.FakeTogetherRunner(detach_failure=2))
        self.assertEqual(result.status, "FAILED")
        self.assertEqual([record["state"] for record in self.records()],
                         ["RESOLVED", "UNRESOLVED", "RESOLVED", "RESOLVED"])
        saved = self.records()[1]["result"]
        self.assertEqual(saved["cleanup_attachment_identity"], result.members[1].cleanup_attachment_identity)
        self.assertEqual(saved["cleanup_identity"], result.members[1].cleanup_identity)
        self.assertIn("Slot 2", ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())

    def test_partial_attach_preserves_file_evidence_and_blocks_restart(self):
        result = self.run_validation(fixtures.FakeTogetherRunner(attach_failure=3))
        self.assertEqual(result.status, "FAILED")
        self.assertEqual([record["state"] for record in self.records()],
                         ["RESOLVED", "RESOLVED", "UNRESOLVED", "RESOLVED"])
        self.assertIsNotNone(self.records()[2]["result"]["cleanup_identity"])
        self.assertIsNone(self.records()[2]["result"]["cleanup_attachment_identity"])
        self.assertTrue(ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())

    def test_creation_failure_without_owner_cannot_be_recorded_as_clean(self):
        result = self.run_validation(fixtures.FakeTogetherRunner(create_failure=2))
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(self.records()[1]["state"], "UNRESOLVED")
        self.assertIsNone(self.records()[1]["result"]["cleanup_identity"])
        self.assertTrue(ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())

    def test_file_receipt_save_failure_stops_before_attach_and_cleans_owned_file(self):
        runner = fixtures.FakeTogetherRunner()
        before = self.store.path.read_bytes()
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            result = self.fixture.run_validation(
                runner, receipt=lambda member: self.gate.update_together(self.tokens, member),
            )
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(runner.events, [("create", 1)])
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertIn("RUNNING", ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())
        self.fixture.assert_clean()

    def test_attached_receipt_save_failure_still_cleans_exact_owned_attachment(self):
        runner = fixtures.FakeTogetherRunner()

        def checkpoint(member):
            if member.disk is not None:
                with patch.object(self.store, "save", side_effect=OSError("disk full")):
                    self.gate.update_together(self.tokens, member)
            else:
                self.gate.update_together(self.tokens, member)

        result = self.fixture.run_validation(runner, receipt=checkpoint)
        self.assertEqual(result.status, "FAILED")
        self.assertEqual([event for event in runner.events if event[0] == "attach"], [("attach", 1)])
        self.assertEqual([event for event in runner.events if event[0] == "detach"], [("detach", 1)])
        self.assertEqual({record["state"] for record in self.records()}, {"RUNNING"})
        self.assertTrue(all(record["result"]["cleanup_identity"] for record in self.records()))
        self.fixture.assert_clean()


if __name__ == "__main__":
    unittest.main()
