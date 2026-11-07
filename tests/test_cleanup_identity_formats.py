"""Windows VHDX UniqueId spelling must not change cleanup authorization."""

import json
import tempfile
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import test_together_cleanup_gate as fixtures
from test_batch_operations import device
from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.probe_cleanup import ProbeCleanupBlocked, ProbeCleanupGate


# Shapes observed from Get-Disk and retained attachment receipts, respectively.
IDS = (
    "6002248079957CCC5528FB8BE4D44733",
    "600224800138FFD846395B63F09BB441",
    "60022480E115AF21810696FCEBDEB37A",
    "60022480280AA47D4709D92ECF189D10",
)


def spelling(value, style):
    value = uuid.UUID(value)
    return (value.hex.upper(), str(value).upper(), str(value).lower(),
            "{" + str(value).upper() + "}")[style]


def member(slot, disk_style=0, attachment_style=1):
    original = fixtures.member(slot)
    disk_id = spelling(IDS[slot - 1], disk_style)
    return replace(
        original,
        disk=replace(original.disk, identity=disk_id, storage_unique_id=disk_id),
        cleanup_attachment_identity={
            **original.cleanup_attachment_identity,
            "disk_unique_id": spelling(IDS[slot - 1], attachment_style),
        },
    )


def result():
    return replace(fixtures.result(), members=tuple(member(slot) for slot in range(1, 5)))


class CleanupIdentityFormatTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.devices = tuple(device(slot) for slot in range(1, 5))
        self.store, self.gate, self.tokens = self.new_gate("initial")

    def new_gate(self, name):
        store = PreparationStore(self.root / (name + ".json"))
        gate = ProbeCleanupGate(store)
        return store, gate, gate.begin_together(self.devices)

    @staticmethod
    def records(store):
        return store.load()["probe_cleanup"]["records"]

    def checkpoint(self, *, disk_style=0, attachment_style=1):
        for slot in range(1, 5):
            self.gate.update_together(
                self.tokens, replace(member(slot, disk_style, attachment_style),
                                     status="NOT TESTED", cleanup_status="Not needed"),
            )

    @staticmethod
    def absence_tools(inventory=None, *, absent=True):
        reader = Mock(absent=Mock(return_value=absent))
        runner = Mock(_run_powershell=Mock(return_value=json.dumps(
            inventory if inventory is not None else
            {"disks": ["OS-DISK"], "physical": ["OS-DISK"]}
        )))
        return reader, runner

    def test_four_actual_windows_id_pairs_complete_successfully(self):
        self.checkpoint()
        self.gate.complete_together(self.tokens, result())
        self.assertEqual([r["state"] for r in self.records(self.store)], ["RESOLVED"] * 4)
        self.assertFalse(ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())
        self.assertTrue(self.gate.begin(device(1)))

    def test_equivalent_compact_hyphen_case_and_brace_forms_complete(self):
        for disk_style in range(4):
            for attachment_style in range(4):
                with self.subTest(disk=disk_style, attachment=attachment_style):
                    store, gate, tokens = self.new_gate(f"formats-{disk_style}-{attachment_style}")
                    members = tuple(member(slot, disk_style, attachment_style) for slot in range(1, 5))
                    gate.complete_together(tokens, replace(result(), members=members))
                    self.assertEqual({r["state"] for r in self.records(store)}, {"RESOLVED"})

    def test_same_virtual_id_can_change_spelling_between_checkpoints_and_completion(self):
        self.checkpoint()
        for slot in range(1, 5):
            changed = member(slot, 3, 0)
            self.gate.update_together(self.tokens, replace(changed, cleanup_status="Pending"))
        self.gate.complete_together(self.tokens, result())
        self.assertFalse(self.gate.block_reason())

    def test_same_image_uuid_can_change_spelling_without_changing_ownership(self):
        self.checkpoint()
        changed_members = []
        for slot in range(1, 5):
            original = member(slot)
            receipt = dict(original.cleanup_attachment_identity)
            receipt["image_id"] = uuid.UUID(receipt["image_id"]).hex.upper()
            changed = replace(original, cleanup_attachment_identity=receipt)
            self.gate.update_together(self.tokens, replace(changed, cleanup_status="Pending"))
            changed_members.append(changed)
        self.gate.complete_together(self.tokens, replace(result(), members=tuple(changed_members)))
        self.assertFalse(self.gate.block_reason())

    def test_changed_virtual_id_cannot_replace_checkpoint_or_authorize_completion(self):
        self.checkpoint()
        before = self.store.path.read_bytes()
        original = member(1)
        foreign = replace(original, cleanup_attachment_identity={
            **original.cleanup_attachment_identity, "disk_unique_id": spelling(IDS[1], 1),
        })
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.update_together(self.tokens, foreign)
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.complete_together(self.tokens, replace(result(), members=(foreign, *result().members[1:])))
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_null_missing_and_zero_virtual_ids_never_prove_deletion(self):
        invalid = (None, "", "UNKNOWN", "none", "null", "{}", "{UNKNOWN}", "{null}", "0" * 32,
                   "00000000-0000-0000-0000-000000000000", "{" + "0" * 32 + "}", 123, {})
        for value in invalid:
            for field in ("disk", "attachment"):
                with self.subTest(value=value, field=field):
                    original = member(1)
                    if field == "disk":
                        changed = replace(original, disk=replace(original.disk, identity=value, storage_unique_id=value))
                    else:
                        changed = replace(original, cleanup_attachment_identity={
                            **original.cleanup_attachment_identity, "disk_unique_id": value,
                        })
                    self.assertFalse(ProbeCleanupGate._together_deletion_proven(changed))

    def test_matching_null_virtual_ids_still_cannot_resolve(self):
        for index, value in enumerate(("0" * 32, "00000000-0000-0000-0000-000000000000", "NULL")):
            with self.subTest(value=value):
                store, gate, tokens = self.new_gate(f"null-{index}")
                original = member(1)
                changed = replace(original, disk=replace(original.disk, identity=value, storage_unique_id=value),
                                  cleanup_attachment_identity={**original.cleanup_attachment_identity, "disk_unique_id": value})
                outcome = replace(result(), status="FAILED", members=(changed, *result().members[1:]))
                gate.complete_together(tokens, outcome)
                self.assertEqual(self.records(store)[0]["state"], "UNRESOLVED")

    def test_uuid_normalization_does_not_relax_file_path_or_native_file_identity(self):
        original = member(1)
        for field, value in (
            ("path", original.cleanup_attachment_identity["path"].replace("11111111", "22222222")),
            ("file_volume", 999), ("file_index", 999), ("logical_bytes", 8192 * 1024**2 - 1),
            ("attachment_verified", False),
        ):
            with self.subTest(field=field):
                changed = replace(original, cleanup_attachment_identity={**original.cleanup_attachment_identity, field: value})
                self.assertFalse(ProbeCleanupGate._together_deletion_proven(changed))

    def test_file_id_and_original_image_id_conflicts_preserve_saved_evidence(self):
        self.checkpoint()
        before = self.store.path.read_bytes()
        original = member(1)
        variants = (
            replace(original, cleanup_identity={**original.cleanup_identity, "file_id": "ab" * 16}),
            replace(original, cleanup_attachment_identity={**original.cleanup_attachment_identity, "image_id": str(uuid.UUID(IDS[1]))}),
        )
        for changed in variants:
            with self.subTest(changed=changed), self.assertRaises(ProbeCleanupBlocked):
                self.gate.update_together(self.tokens, changed)
            self.assertEqual(self.store.path.read_bytes(), before)

    def test_physical_source_does_not_gain_virtual_uuid_normalization(self):
        # Different physical identifiers cannot be accepted merely by stripping punctuation.
        devices = tuple(replace(d, storage_unique_id=IDS[d.slot - 1]) for d in self.devices)
        store = PreparationStore(self.root / "physical.json")
        gate = ProbeCleanupGate(store)
        tokens = gate.begin_together(devices)
        before = store.path.read_bytes()
        changed = replace(member(1), source_identity=spelling(IDS[0], 1))
        with self.assertRaises(ProbeCleanupBlocked):
            gate.update_together(tokens, changed)
        self.assertEqual(store.path.read_bytes(), before)

    def test_unrelated_non_uuid_ids_are_not_equated_by_punctuation_removal(self):
        original = member(1)
        changed = replace(original, disk=replace(original.disk, identity="VIRTUAL-AB", storage_unique_id="VIRTUAL-AB"),
                          cleanup_attachment_identity={**original.cleanup_attachment_identity, "disk_unique_id": "VIRTUALAB"})
        self.assertFalse(ProbeCleanupGate._together_deletion_proven(changed))

    def test_opaque_id_keeps_previous_outer_brace_and_case_equivalence(self):
        original = member(1)
        changed = replace(original, disk=replace(original.disk, identity="VIRTUAL-OPAQUE", storage_unique_id="VIRTUAL-OPAQUE"),
                          cleanup_attachment_identity={**original.cleanup_attachment_identity, "disk_unique_id": "{virtual-opaque}"})
        self.assertTrue(ProbeCleanupGate._together_deletion_proven(changed))
        self.gate.update_together(self.tokens, changed)
        before = self.store.path.read_bytes()
        reader, runner = self.absence_tools({"disks": ["{virtual-opaque}"], "physical": ["OS-DISK"]})
        with self.assertRaises(ProbeCleanupBlocked):
            self.gate.reconcile(reader, runner)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_reconcile_detects_present_id_in_either_provider_and_spelling(self):
        for saved_style, observed_style in ((0, 1), (1, 0), (2, 3), (3, 0)):
            for provider in ("disks", "physical"):
                with self.subTest(saved=saved_style, observed=observed_style, provider=provider):
                    store, gate, tokens = self.new_gate(f"present-{saved_style}-{provider}")
                    for slot in range(1, 5):
                        gate.update_together(tokens, member(slot, saved_style, saved_style))
                    before = store.path.read_bytes()
                    inventory = {"disks": ["OS-DISK"], "physical": ["OS-DISK"]}
                    inventory[provider].append(spelling(IDS[0], observed_style))
                    reader, runner = self.absence_tools(inventory)
                    with self.assertRaises(ProbeCleanupBlocked):
                        gate.reconcile(reader, runner)
                    self.assertEqual(store.path.read_bytes(), before)
                    self.assertTrue(ProbeCleanupGate(PreparationStore(store.path)).block_reason())

    def test_reconcile_incomplete_nonstring_and_zero_inventory_remains_blocked(self):
        invalid = (None, [], "not-a-list", [None], [123], [{}], [""], ["UNKNOWN"], ["{}"], ["{unknown}"],
                   ["0" * 32], ["00000000-0000-0000-0000-000000000000"], ["{" + "0" * 32 + "}"])
        for provider in ("disks", "physical"):
            for index, value in enumerate(invalid):
                with self.subTest(provider=provider, value=value):
                    store, gate, tokens = self.new_gate(f"inventory-{provider}-{index}")
                    for slot in range(1, 5):
                        gate.update_together(tokens, member(slot))
                    before = store.path.read_bytes()
                    inventory = {"disks": ["OS-DISK"], "physical": ["OS-DISK"], provider: value}
                    reader, runner = self.absence_tools(inventory)
                    with self.assertRaises(ProbeCleanupBlocked):
                        gate.reconcile(reader, runner)
                    self.assertEqual(store.path.read_bytes(), before)

    def test_reconcile_incomplete_or_zero_saved_virtual_id_remains_blocked(self):
        for index, value in enumerate((None, 123, {}, "", "UNKNOWN", "0" * 32,
                                       "00000000-0000-0000-0000-000000000000")):
            with self.subTest(value=value):
                store, gate, tokens = self.new_gate(f"saved-invalid-{index}")
                original = member(1)
                gate.update_together(tokens, replace(original, disk=replace(original.disk, storage_unique_id=value)))
                before = store.path.read_bytes()
                reader, runner = self.absence_tools()
                with self.assertRaises(ProbeCleanupBlocked):
                    gate.reconcile(reader, runner)
                reader.absent.assert_not_called()
                self.assertEqual(store.path.read_bytes(), before)

    def test_strong_file_and_virtual_absence_resolves_running_real_format_receipts(self):
        self.checkpoint()
        reader, runner = self.absence_tools()
        self.gate.reconcile(reader, runner)
        self.assertEqual(reader.absent.call_count, 8)
        self.assertEqual({r["state"] for r in self.records(self.store)}, {"RESOLVED"})
        self.assertFalse(ProbeCleanupGate(PreparationStore(self.store.path)).block_reason())
        for call in runner._run_powershell.call_args_list:
            for command in ("Remove-", "Detach", "Format-", "Initialize-", "New-", "Repair-"):
                self.assertNotIn(command, call.args[0])

    def test_reconcile_conflicting_available_disk_or_attachment_identity_blocks(self):
        for field in ("disk_identity", "attachment_identity"):
            with self.subTest(field=field):
                store, gate, tokens = self.new_gate("conflicting-" + field)
                for slot in range(1, 5):
                    gate.update_together(tokens, member(slot))
                data = store.load()
                receipt = data["probe_cleanup"]["records"][0]["result"]
                if field == "disk_identity":
                    receipt["virtual_disk"]["identity"] = IDS[1]
                else:
                    receipt["cleanup_attachment_identity"]["disk_unique_id"] = IDS[1]
                store.save(data)
                before = store.path.read_bytes()
                reader, runner = self.absence_tools()
                with self.assertRaises(ProbeCleanupBlocked):
                    gate.reconcile(reader, runner)
                reader.absent.assert_not_called()
                runner._run_powershell.assert_not_called()
                self.assertEqual(store.path.read_bytes(), before)

    def test_reconcile_legacy_optional_identity_fields_can_be_absent(self):
        self.checkpoint()
        data = self.store.load()
        for record in data["probe_cleanup"]["records"]:
            record["result"]["virtual_disk"].pop("identity")
            record["result"].pop("cleanup_attachment_identity")
        self.store.save(data)
        reader, runner = self.absence_tools()
        self.gate.reconcile(reader, runner)
        self.assertEqual(reader.absent.call_count, 8)
        self.assertEqual({r["state"] for r in self.records(self.store)}, {"RESOLVED"})

    def test_file_presence_or_unavailable_proof_still_blocks_after_uuid_normalization(self):
        self.checkpoint()
        before = self.store.path.read_bytes()
        for unavailable in (False, OSError("volume unavailable")):
            with self.subTest(unavailable=unavailable):
                reader, runner = self.absence_tools(absent=False)
                if isinstance(unavailable, Exception):
                    reader.absent.side_effect = unavailable
                with self.assertRaises((ProbeCleanupBlocked, OSError)):
                    self.gate.reconcile(reader, runner)
                runner._run_powershell.assert_not_called()
                self.assertEqual(self.store.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
