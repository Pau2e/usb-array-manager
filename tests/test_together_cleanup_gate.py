"""Four-member write-ahead metadata; no USB/VHDX operations are performed."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from test_batch_operations import device, probe_result
from test_vhdx_together import virtual_disk
from usb_array_manager.models.vhdx_probe import VhdxTogetherMember, VhdxTogetherResult
from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.probe_cleanup import ProbeCleanupBlocked, ProbeCleanupGate


def member(slot, *, failed=False):
    path = rf"\\?\Volume{{11111111-1111-1111-1111-111111111111}}\together-test\slot{slot}.vhdx"
    identity = {
        "canonical_path": path, "volume": 123, "file_id": f"{slot:032x}",
        "legacy_volume": 123, "legacy_index": slot, "created": 1,
    }
    attachment = {
        "path": path, "file_volume": 123, "file_index": slot,
        "image_id": f"11111111-2222-3333-4444-{slot:012d}",
        "logical_bytes": 8192 * 1024**2, "disk_unique_id": f"VIRTUAL-{slot}",
        "disk_object_id": f"DISK-{slot}", "physical_object_id": f"PHYSICAL-{slot}",
        "disk_number": slot + 7, "attachment_verified": True,
    }
    return VhdxTogetherMember(
        slot=slot, vhdx_path=path, disk=virtual_disk(slot), identity_verified=True,
        status="CLEANUP FAILED" if failed else "READY", reason="",
        cleanup_status="FAILED: UNPROVEN / INCOMPLETE" if failed else "Detached and temporary file deleted",
        leftover_path=path if failed else None, may_remain_attached=failed,
        cleanup_identity=identity, cleanup_attachment_identity=attachment,
        source_identity=f"UNIQUE-{slot}",
    )


def result(*, failed_slot=None):
    return VhdxTogetherResult(
        status="FAILED" if failed_slot else "READY", explanation="Test result",
        members=tuple(member(slot, failed=slot == failed_slot) for slot in range(1, 5)),
        simultaneous_verified=True,
    )


class TogetherCleanupGateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = PreparationStore(Path(directory.name) / "host_preparation.json")
        self.gate = ProbeCleanupGate(self.store)
        self.devices = tuple(device(slot) for slot in range(1, 5))

    def records(self):
        return self.store.load()["probe_cleanup"]["records"]

    def test_begin_records_four_running_members_in_one_commit(self):
        with patch.object(self.store, "save", wraps=self.store.save) as save:
            tokens = self.gate.begin_together(self.devices)
        save.assert_called_once()
        self.assertEqual(set(tokens), {1, 2, 3, 4})
        records = self.records()
        self.assertEqual(len({r["group"] for r in records}), 1)
        self.assertEqual({r["id"] for r in records}, set(tokens.values()))
        self.assertEqual({r["state"] for r in records}, {"RUNNING"})
        self.assertEqual([r["source"]["storage_unique_id"] for r in records],
                         [d.storage_unique_id for d in self.devices])

    def test_begin_rejects_missing_duplicate_or_noninteger_slots_without_writes(self):
        for devices in (self.devices[:3], self.devices[:3] + (self.devices[0],),
                        (replace(self.devices[0], slot=True), *self.devices[1:])):
            with self.subTest(devices=devices), self.assertRaises(ProbeCleanupBlocked):
                self.gate.begin_together(devices)
            self.assertFalse(self.store.path.exists())

    def test_running_records_survive_restart_and_block_single_and_together(self):
        self.gate.begin_together(self.devices)
        restarted = ProbeCleanupGate(PreparationStore(self.store.path))
        self.assertIn("RUNNING", restarted.block_reason())
        before = self.store.path.read_bytes()
        with self.assertRaises(ProbeCleanupBlocked):
            restarted.begin(device(1))
        with self.assertRaises(ProbeCleanupBlocked):
            restarted.begin_together(self.devices)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_existing_single_probe_safety_latch_cannot_be_erased(self):
        self.gate.begin(device(1))
        before = self.store.path.read_bytes()
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.begin_together(self.devices)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_intent_save_failure_never_returns_authorization(self):
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.gate.begin_together(self.devices)
        self.assertFalse(self.store.path.exists())

    def test_normal_success_completes_all_members_in_one_commit_and_allows_next_probe(self):
        tokens = self.gate.begin_together(self.devices)
        with patch.object(self.store, "save", wraps=self.store.save) as save:
            self.gate.complete_together(tokens, result())
        save.assert_called_once()
        self.assertEqual({r["state"] for r in self.records()}, {"RESOLVED"})
        self.assertFalse(ProbeCleanupGate(self.store).block_reason())
        self.assertTrue(self.gate.begin(device(1)))

    def test_one_failed_member_stays_unresolved_after_restart_with_recovery_evidence(self):
        tokens = self.gate.begin_together(self.devices)
        self.gate.complete_together(tokens, result(failed_slot=3))
        records = self.records()
        self.assertEqual([r["state"] for r in records], ["RESOLVED", "RESOLVED", "UNRESOLVED", "RESOLVED"])
        saved = records[2]["result"]
        self.assertEqual(saved["virtual_disk"]["storage_unique_id"], "VIRTUAL-3")
        self.assertEqual(saved["cleanup_identity"], member(3).cleanup_identity)
        self.assertEqual(saved["cleanup_attachment_identity"], member(3).cleanup_attachment_identity)
        self.assertIn("Slot 3", ProbeCleanupGate(self.store).block_reason())

    def test_checkpoint_keeps_running_and_retains_original_identity_after_restart(self):
        tokens = self.gate.begin_together(self.devices)
        checkpoint = replace(member(2), cleanup_status="Pending", status="ATTACHED")
        self.gate.update_together(tokens, checkpoint)
        saved = self.records()[1]
        self.assertEqual(saved["state"], "RUNNING")
        self.assertEqual(saved["result"]["cleanup_identity"], checkpoint.cleanup_identity)
        self.assertEqual(saved["result"]["virtual_disk"]["storage_unique_id"], "VIRTUAL-2")
        self.assertTrue(ProbeCleanupGate(self.store).block_reason())

    def test_checkpoint_identity_change_cannot_replace_saved_evidence(self):
        tokens = self.gate.begin_together(self.devices)
        self.gate.update_together(tokens, member(1))
        before = self.store.path.read_bytes()
        changed = replace(member(1), cleanup_identity={**member(1).cleanup_identity, "file_id": "foreign"})
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.update_together(tokens, changed)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_completion_identity_change_or_loss_cannot_erase_original_receipt(self):
        for field, value in (
            ("cleanup_identity", None), ("cleanup_attachment_identity", None),
            ("disk", replace(virtual_disk(1), storage_unique_id="FOREIGN")),
        ):
            with self.subTest(field=field):
                store = PreparationStore(self.store.path.with_name(field + ".json"))
                gate = ProbeCleanupGate(store)
                tokens = gate.begin_together(self.devices)
                gate.update_together(tokens, member(1))
                before = store.path.read_bytes()
                changed = replace(result(), members=(replace(member(1), **{field: value}), *result().members[1:]))
                with self.assertRaises(ProbeCleanupBlocked):
                    gate.complete_together(tokens, changed)
                self.assertEqual(store.path.read_bytes(), before)

    def test_disk_number_change_with_original_identity_is_not_a_conflict(self):
        tokens = self.gate.begin_together(self.devices)
        self.gate.update_together(tokens, member(1))
        changed = replace(member(1), disk=replace(virtual_disk(1), disk_number=99),
                          cleanup_attachment_identity={**member(1).cleanup_attachment_identity, "disk_number": 99})
        self.gate.complete_together(tokens, replace(result(), members=(changed, *result().members[1:])))
        self.assertFalse(self.gate.block_reason())

    def test_result_missing_or_duplicated_member_never_resolves_partial_snapshot(self):
        tokens = self.gate.begin_together(self.devices)
        before = self.store.path.read_bytes()
        for members in (result().members[:3], result().members[:3] + (member(1),)):
            with self.subTest(members=members), self.assertRaises(ProbeCleanupBlocked):
                self.gate.complete_together(tokens, replace(result(), members=members))
            self.assertEqual(self.store.path.read_bytes(), before)

    def test_wrong_token_or_mixed_operation_receipts_fail_closed(self):
        tokens = self.gate.begin_together(self.devices)
        before = self.store.path.read_bytes()
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.complete_together({**tokens, 1: "other-operation"}, result())
        self.assertEqual(self.store.path.read_bytes(), before)
        data = self.store.load()
        data["probe_cleanup"]["records"][0]["group"] = "different-operation"
        self.store.save(data)
        before = self.store.path.read_bytes()
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.complete_together(tokens, result())
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_completion_or_checkpoint_save_failure_preserves_running_block(self):
        for operation in ("complete", "checkpoint"):
            with self.subTest(operation=operation):
                store = PreparationStore(self.store.path.with_name(operation + ".json"))
                gate = ProbeCleanupGate(store)
                tokens = gate.begin_together(self.devices)
                before = store.path.read_bytes()
                with patch.object(store, "save", side_effect=OSError("disk full")):
                    with self.assertRaises(ProbeCleanupBlocked):
                        if operation == "complete":
                            gate.complete_together(tokens, result())
                        else:
                            gate.update_together(tokens, member(1))
                self.assertEqual(store.path.read_bytes(), before)
                self.assertIn("RUNNING", ProbeCleanupGate(store).block_reason())

    def test_stale_completion_cannot_overwrite_newer_safety_state(self):
        tokens = self.gate.begin_together(self.devices)
        original_save = self.store.save

        def concurrent_save(data):
            newer = self.store.load()
            newer["newer_safety_evidence"] = "KEEP"
            original_save(newer)
            original_save(data)

        with patch.object(self.store, "save", side_effect=concurrent_save):
            with self.assertRaises(ProbeCleanupBlocked):
                self.gate.complete_together(tokens, result())
        self.assertEqual(self.store.load()["newer_safety_evidence"], "KEEP")
        self.assertEqual({r["state"] for r in self.records()}, {"RUNNING"})

    def test_no_artifact_created_and_owned_never_attached_cleanup_can_resolve(self):
        tokens = self.gate.begin_together(self.devices)
        members = [replace(member(1), status="FAILED", disk=None,
                           cleanup_status="Temporary file deleted; never attached",
                           cleanup_attachment_identity=None)]
        members.extend(replace(member(slot), status="NOT TESTED", vhdx_path="", disk=None,
                               cleanup_status="No temporary file created", cleanup_identity=None,
                               cleanup_attachment_identity=None) for slot in (2, 3, 4))
        self.gate.complete_together(tokens, replace(result(), status="FAILED", members=tuple(members)))
        self.assertFalse(self.gate.block_reason())

    def test_false_ready_with_incomplete_cleanup_cannot_resolve_any_member(self):
        tokens = self.gate.begin_together(self.devices)
        before = self.store.path.read_bytes()
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.complete_together(tokens, replace(result(failed_slot=3), status="READY"))
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_missing_or_foreign_source_identity_cannot_complete_or_checkpoint(self):
        for source_identity in ("", "FOREIGN"):
            for operation in ("checkpoint", "complete"):
                with self.subTest(source_identity=source_identity, operation=operation):
                    store = PreparationStore(self.store.path.with_name(f"{operation}-{source_identity}.json"))
                    gate = ProbeCleanupGate(store)
                    tokens = gate.begin_together(self.devices)
                    before = store.path.read_bytes()
                    changed = replace(member(1), source_identity=source_identity)
                    with self.assertRaises(ProbeCleanupBlocked):
                        if operation == "checkpoint":
                            gate.update_together(tokens, changed)
                        else:
                            gate.complete_together(tokens, replace(result(), members=(changed, *result().members[1:])))
                    self.assertEqual(store.path.read_bytes(), before)

    def test_unproven_deletion_cannot_resolve_from_success_message_alone(self):
        variants = (
            replace(member(1), cleanup_identity=None),
            replace(member(1), cleanup_identity={}),
            replace(member(1), cleanup_attachment_identity=None),
            replace(member(1), cleanup_attachment_identity={**member(1).cleanup_attachment_identity, "attachment_verified": False}),
            replace(member(1), cleanup_attachment_identity={**member(1).cleanup_attachment_identity, "disk_unique_id": "FOREIGN"}),
            replace(member(1), cleanup_attachment_identity={**member(1).cleanup_attachment_identity, "file_index": 99}),
            replace(member(1), disk=replace(virtual_disk(1), storage_unique_id="UNKNOWN")),
        )
        for index, changed in enumerate(variants):
            with self.subTest(index=index):
                store = PreparationStore(self.store.path.with_name(f"unproven-{index}.json"))
                gate = ProbeCleanupGate(store)
                tokens = gate.begin_together(self.devices)
                completion = replace(result(), status="FAILED", members=(changed, *result().members[1:]))
                gate.complete_together(tokens, completion)
                self.assertEqual(store.load()["probe_cleanup"]["records"][0]["state"], "UNRESOLVED")
                self.assertTrue(ProbeCleanupGate(store).block_reason())

    def test_cleanup_failed_cannot_claim_no_artifact_created(self):
        tokens = self.gate.begin_together(self.devices)
        changed = replace(member(1), status="CLEANUP FAILED", disk=None,
                          cleanup_status="No owned temporary file", cleanup_identity=None,
                          cleanup_attachment_identity=None)
        self.gate.complete_together(tokens, replace(result(), status="FAILED", members=(changed, *result().members[1:])))
        self.assertEqual(self.records()[0]["state"], "UNRESOLVED")

    def test_existing_readonly_absence_reconciliation_resolves_together_receipts(self):
        tokens = self.gate.begin_together(self.devices)
        self.gate.complete_together(tokens, result(failed_slot=2))
        reader = Mock(absent=Mock(return_value=True))
        runner = Mock(_run_powershell=Mock(return_value=json.dumps({
            "disks": ["OS-DISK"], "physical": ["OS-DISK"],
        })))
        self.gate.reconcile(reader, runner)
        self.assertEqual(reader.absent.call_count, 2)
        self.assertEqual(reader.absent.call_args.args[0], member(2).cleanup_identity)
        self.assertFalse(ProbeCleanupGate(self.store).block_reason())
        script = runner._run_powershell.call_args.args[0]
        for command in ("Detach", "Remove-", "Format-", "New-", "Repair-"):
            self.assertNotIn(command, script)

    def test_path_disappearance_or_still_attached_identity_does_not_clear(self):
        tokens = self.gate.begin_together(self.devices)
        self.gate.complete_together(tokens, result(failed_slot=4))
        before = self.store.path.read_bytes()
        reader = Mock(absent=Mock(return_value=True))
        runner = Mock(_run_powershell=Mock(return_value=json.dumps({
            "disks": ["OS-DISK", "VIRTUAL-4"], "physical": ["OS-DISK"],
        })))
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.reconcile(reader, runner)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertTrue(ProbeCleanupGate(self.store).block_reason())

    def test_unknown_fields_and_previous_resolved_records_survive_together(self):
        token = self.gate.begin(device(1))
        self.gate.complete(token, probe_result(1))
        old_record = self.records()[0]
        data = self.store.load()
        data["future_field"] = {"preserve": True}
        self.store.save(data)
        tokens = self.gate.begin_together(self.devices)
        self.gate.complete_together(tokens, result())
        self.assertEqual(self.records()[0], old_record)
        self.assertEqual(self.store.load()["future_field"], {"preserve": True})


if __name__ == "__main__":
    unittest.main()
