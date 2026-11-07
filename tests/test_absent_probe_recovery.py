"""Legacy recovery against disposable PC metadata and injected storage observations."""

import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, call

from usb_array_manager.models.vhdx_probe import VhdxProbeResult
from usb_array_manager.services.host_preparation import PreparationError, PreparationStore
from usb_array_manager.services.probe_cleanup import ProbeCleanupBlocked, ProbeCleanupGate
from usb_array_manager.services.probe_recovery import ABSENT_LEGACY, recover_absent_legacy
from usb_array_manager.services.state_file import ProcessFileLock, StateError


ROOT = "\\\\?\\Volume{11111111-2222-4333-8444-555555555555}\\"
PATH = ROOT + r".usb-array-manager-vhdx-test\probe-0123456789abcdef0123456789abcdef.vhdx"
RECORD_ID = "0123456789abcdef0123456789abcdef"
SOURCE_ID = "{11111111-2222-4333-8444-666666666666}"
FILE_ID = 0x0007000000000031
VOLUME_SERIAL = 0x1111222233334444


def legacy_result():
    """A synthetic pre-namespace, failed performance probe with no Storage UniqueId."""
    return VhdxProbeResult(
        slot=1, status="PROBE FAILED", vhdx_path=PATH, leftover_path=PATH,
        attach_status="Not attached", virtual_disk=None, filesystem="NTFS",
        cleanup_status="FAILED to detach: UNPROVEN / INCOMPLETE: No proven attachment receipt; detach is forbidden",
        explanation="Windows storage inspection failed.",
        blockers=("Windows storage inspection failed.",),
        source_identity=SOURCE_ID,
        diagnostic_details="VHDX target identity changed: image_id",
        cleanup_identity={
            "canonical_path": PATH.casefold(),
            "volume": VOLUME_SERIAL, "legacy_volume": VOLUME_SERIAL & 0xffffffff,
            "file_id": FILE_ID.to_bytes(16, "little").hex(),
            "legacy_index": FILE_ID, "created": 133000000000000001,
        },
        cleanup_attachment_identity={
            "path": PATH.casefold(), "file_volume": VOLUME_SERIAL & 0xffffffff,
            "file_index": FILE_ID, "image_id": "22222222-3333-4444-8555-666666666666",
            "logical_bytes": 8 * 1024**3, "attachment_verified": False,
        },
    )


def change_field(record, dotted_name, value):
    keys = dotted_name.split(".")
    container = record
    for key in keys[:-1]:
        container = container[key]
    container[keys[-1]] = value


class AbsentProbeRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = PreparationStore(Path(temp.name) / "host_preparation.json")
        self.gate = ProbeCleanupGate(self.store)
        self.result = legacy_result()
        self.record = {
            "id": RECORD_ID, "state": "UNRESOLVED", "resolution": "",
            "started": "2026-01-01T12:00:00+00:00", "performance": True,
            "source": {
                "slot": 1, "container_id": SOURCE_ID, "storage_unique_id": None,
                "pnp_device_id": r"USBSTOR\SYNTHETIC", "serial_number": "SYNTHETIC",
                "bus_type": "USB", "is_boot_disk": False, "is_system_disk": False,
                "host_volumes": [{"identity": ROOT, "filesystem": "NTFS"}],
            },
            "result": asdict(self.result),
        }
        prior = {
            "id": "a" * 32, "state": "RESOLVED", "source": {"slot": 2},
            "result": {"slot": 2, "cleanup_status": "Not needed"},
            "resolution": "No artifact created",
        }
        metadata = self.store.load()
        metadata["probe_cleanup"] = {"version": 1, "records": [prior, self.record]}
        self.store.save(metadata)
        self.reader = Mock(spec=["absent"])
        self.reader.absent.return_value = True
        self.loopbacks = Mock(return_value=True)
        self.inventory = Mock(return_value={"disks": 3, "physical": 3})

    def recover(self, record_id=RECORD_ID, **kwargs):
        return recover_absent_legacy(
            self.gate, record_id, reader=self.reader, no_loopbacks=self.loopbacks,
            physical_inventory=self.inventory, **kwargs,
        )

    def set_record(self, record):
        data = self.store.load()
        data["probe_cleanup"]["records"][-1] = record
        self.store.save(data)

    def test_recovery_preserves_original_result_and_unrelated_state_across_reload(self):
        before = self.store.load()
        self.assertIn(RECORD_ID, self.gate.block_reason())
        checks = Mock()
        checks.attach_mock(self.reader.absent, "file")
        checks.attach_mock(self.loopbacks, "attachments")
        checks.attach_mock(self.inventory, "inventory")
        proof = self.recover(authorized=True)
        identity = self.result.cleanup_identity
        self.assertEqual(checks.mock_calls, [
            call.file(identity, require_ntfs_record=True), call.attachments(),
            call.inventory(ROOT.casefold()), call.attachments(),
            call.file(identity, require_ntfs_record=True),
        ])
        after = self.store.load()
        records = after["probe_cleanup"]["records"]
        self.assertEqual(records[0], before["probe_cleanup"]["records"][0])
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1]["state"], "RESOLVED")
        self.assertEqual(records[1]["resolution"], ABSENT_LEGACY)
        self.assertEqual(records[1]["recovery"], proof)
        for key in ("id", "source", "performance", "started", "result"):
            self.assertEqual(records[1][key], before["probe_cleanup"]["records"][1][key])
        for key in ("generation", "members", "validation"):
            self.assertEqual(after[key], before[key])
        for gate in (self.gate, ProbeCleanupGate(PreparationStore(self.store.path))):
            self.assertEqual(gate.block_reason(), "")
            self.assertTrue(gate.reconciled(self.result))
            self.assertFalse(gate.reconciled(replace(self.result, source_identity="other")))
        with self.assertRaises(ProbeCleanupBlocked):
            self.recover(authorized=True)
        self.assertEqual(self.reader.absent.call_count, 2)

    def test_recovering_one_record_keeps_another_interrupted_probe_blocked(self):
        other = {
            "id": "b" * 32, "state": "RUNNING", "source": {"slot": 3},
            "started": "2026-01-02T12:00:00+00:00", "performance": False,
        }
        metadata = self.store.load()
        metadata["probe_cleanup"]["records"].append(other)
        self.store.save(metadata)
        self.assertIn(other["id"], self.gate.block_reason())
        self.recover(authorized=True)
        self.assertEqual(self.store.load()["probe_cleanup"]["records"][-1], other)
        for gate in (self.gate, ProbeCleanupGate(self.store)):
            self.assertTrue(gate.reconciled(self.result))
            reason = gate.block_reason()
            self.assertIn(other["id"], reason)
            self.assertNotIn(RECORD_ID, reason)

    def test_authorization_requires_literal_true_and_the_original_unresolved_id(self):
        before = self.store.path.read_bytes()
        attempts = [({}, RECORD_ID), ({"authorized": False}, RECORD_ID),
                    ({"authorized": 1}, RECORD_ID), ({"authorized": "yes"}, RECORD_ID),
                    ({"authorized": True}, "a" * 32), ({"authorized": True}, "missing")]
        for kwargs, record_id in attempts:
            with self.subTest(kwargs=kwargs, record_id=record_id), self.assertRaises(ProbeCleanupBlocked):
                self.recover(record_id, **kwargs)
        self.reader.absent.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_wrong_original_path_receipt_or_identity_never_queries_storage(self):
        fake_path = ROOT + r"USBArrayManager\slot1.vhdx"
        changes = [
            ("result.vhdx_path", fake_path), ("result.leftover_path", fake_path),
            ("result.cleanup_identity.canonical_path", fake_path),
            ("result.cleanup_attachment_identity.path", fake_path),
            ("source.host_volumes", [{"identity": ROOT.replace("11111111", "77777777"), "filesystem": "NTFS"}]),
            ("source.slot", 2), ("result.slot", True), ("source.is_system_disk", True),
            ("result.source_identity", "{00000000-1111-4222-8333-444444444444}"),
            ("result.cleanup_identity.legacy_index", FILE_ID + 1),
            ("result.cleanup_identity.file_id", "f0" * 16),
            ("result.cleanup_identity.volume", VOLUME_SERIAL + 1),
            ("result.cleanup_attachment_identity.file_volume", 100),
            ("result.cleanup_attachment_identity.file_index", FILE_ID - 1),
            ("result.cleanup_attachment_identity.image_id", "0" * 32),
            ("result.cleanup_attachment_identity.attachment_verified", True),
            ("result.cleanup_attachment_identity.disk_unique_id", "unexpected"),
            ("result.virtual_disk", {"storage_unique_id": "unexpected"}),
        ]
        for key, value in changes:
            with self.subTest(field=key):
                conflicting = deepcopy(self.record)
                change_field(conflicting, key, value)
                self.set_record(conflicting)
                before = self.store.path.read_bytes()
                with self.assertRaises(ValueError):
                    self.recover(authorized=True)
                self.reader.absent.assert_not_called()
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_absence_and_attachment_checks_must_succeed_on_each_side_of_inventory(self):
        before = self.store.path.read_bytes()
        for observer in (self.reader.absent, self.loopbacks):
            for invalid in (False, 1, None, OSError("query denied")):
                for observations in ([invalid], [True, invalid]):
                    with self.subTest(observer=observer, observations=observations):
                        self.reader.absent.side_effect = None
                        self.loopbacks.side_effect = None
                        observer.side_effect = observations
                        with self.assertRaises((OSError, ProbeCleanupBlocked)):
                            self.recover(authorized=True)
                        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertIn(RECORD_ID, self.gate.block_reason())

    def test_ambiguous_or_incomplete_physical_inventory_keeps_gate_closed(self):
        before = self.store.path.read_bytes()
        for value in (OSError("ambiguous original volume"), None, {},
                      {"disks": 3, "physical": 0}, {"disks": True, "physical": 1},
                      {"disks": 3, "physical": 2}):
            with self.subTest(value=value):
                self.inventory.side_effect = [value]
                with self.assertRaises((OSError, ValueError)):
                    self.recover(authorized=True)
                self.assertEqual(self.store.path.read_bytes(), before)
        self.assertIn(RECORD_ID, self.gate.block_reason())

    def test_stale_commit_preserves_concurrent_change_and_unresolved_record(self):
        def save_other_change(_volume):
            current = self.store.load()
            current["generation"] += 1
            self.store.save(current)
            return {"disks": 3, "physical": 3}

        self.inventory.side_effect = save_other_change
        with self.assertRaisesRegex(PreparationError, "stale"):
            self.recover(authorized=True)
        after = self.store.load()
        self.assertEqual(after["generation"], 1)
        self.assertEqual(after["probe_cleanup"]["records"][-1]["state"], "UNRESOLVED")
        self.assertIn(RECORD_ID, self.gate.block_reason())

    def test_held_application_writer_prevents_checks_and_changes(self):
        before = self.store.path.read_bytes()
        with ProcessFileLock(self.store.path.parent / "application.writer.lock"):
            with self.assertRaises(StateError):
                self.recover(authorized=True)
        self.reader.absent.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_tampered_recovery_evidence_or_original_operation_blocks_after_reload(self):
        self.recover(authorized=True)
        clean = self.store.load()["probe_cleanup"]["records"][-1]
        for key, value in (
            ("id", "bad-operation"), ("result.diagnostic_details", "altered"),
            ("started", "2020-01-01T00:00:00+00:00"), ("recovery.record_id", "other"),
            ("recovery.original_operation_sha256", "0" * 64),
            ("recovery.ntfs_file_record_absence_checks", 1),
            ("recovery.empty_loopback_enumerations", 1),
            ("recovery.verified_at", "other"), ("recovery.physical_inventory", {}),
            ("resolution", "Same-operation proven cleanup"),
        ):
            with self.subTest(field=key):
                tampered = deepcopy(clean)
                change_field(tampered, key, value)
                self.set_record(tampered)
                gate = ProbeCleanupGate(PreparationStore(self.store.path))
                self.assertTrue(gate.block_reason())
                self.assertFalse(gate.reconciled(self.result))


if __name__ == "__main__":
    unittest.main()
