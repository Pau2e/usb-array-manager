"""Exercise real production decisions using disposable PC state and fake devices."""

import json
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_batch_operations import device
from test_probe_cleanup_gate import failed_result

from usb_array_manager.services.application_logging import (
    operation_context,
    start_logging,
)
from usb_array_manager.services.host_preparation import PreparationStore
from usb_array_manager.services.physical_identity import NO_MATCH, reconcile_physical
from usb_array_manager.services.probe_attachment import (
    AttachmentOwnershipError,
    ProbeAttachment,
)
from usb_array_manager.services.probe_cleanup import (
    ProbeCleanupBlocked,
    ProbeCleanupGate,
)
from usb_array_manager.services.production_vhdx import (
    ProductionConfirmation,
    ProductionError,
    ProductionVhdxService,
)
from usb_array_manager.services.state_file import StateError, StateFile
from usb_array_manager.services.vhdx_probe import DiskPartVhdxRunner, VhdxProbeError


class StructuredSafetyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.session = start_logging(self.root / "logs", install_hooks=False)
        self.addCleanup(self.session.close)

    def events(self, event_type):
        with self.session.events_path.open(encoding="utf-8") as stream:
            return [row for line in stream if (row := json.loads(line))["event_type"] == event_type]

    def test_overlap_between_saved_and_conflicting_current_identity_is_observable(self):
        saved = device(1)
        with operation_context("identity") as operation:
            proof = reconcile_physical(1, saved, [replace(saved, storage_unique_id="OTHER")])
        self.assertEqual(proof.result, NO_MATCH)
        event, = self.events("identity_conflict")
        self.assertEqual((event["slot"], event["result"], event["operation_id"]), (1, NO_MATCH, operation))
        self.assertEqual(event["details"]["proven_candidates"], 0)

    def test_persisted_cleanup_failure_is_visible_on_completion_and_reload(self):
        store = PreparationStore(self.root / "preparation.json")
        gate = ProbeCleanupGate(store)
        receipt = gate.begin(device(1))
        gate.complete(receipt, failed_result())
        before = store.path.read_bytes()
        with self.assertRaisesRegex(ProbeCleanupBlocked, "Unresolved temporary VHDX cleanup"):
            ProbeCleanupGate(store).require_clear()
        self.assertEqual(store.path.read_bytes(), before)
        events = self.events("cleanup_unresolved")
        self.assertEqual([row["precondition"] for row in events],
                         ["complete_probe", "inspect_cleanup_journal", "clear_cleanup_journal"])
        self.assertEqual(events[0]["slot"], 1)
        self.assertEqual(events[0]["details"]["receipt_id"], receipt)
        self.assertEqual(events[1]["cleanup"], "UNRESOLVED")

    def test_vhdx_pre_write_guard_logs_before_any_storage_dispatch(self):
        runner = DiskPartVhdxRunner()
        with (
            operation_context("temporary_performance", slot=2) as operation,
            patch.object(runner, "_query_write_target") as dispatch,
            self.assertRaisesRegex(VhdxProbeError, "Missing Storage UniqueId"),
        ):
            runner._capture_write_target(Path("unused.vhdx"), SimpleNamespace(storage_unique_id=None))
        dispatch.assert_not_called()
        event, = self.events("write_target_revalidation_failed")
        self.assertEqual((event["slot"], event["result"], event["operation_id"]), (2, "blocked", operation))
        self.assertIn("Missing Storage UniqueId", event["traceback"])

    def test_detach_ownership_conflict_preserves_original_error_and_skips_detach(self):
        attachment = object.__new__(ProbeAttachment)
        attachment.path = "temporary.vhdx"
        attachment.native, attachment.owner = Mock(), Mock()
        attachment.owner.guard.return_value = nullcontext()
        attachment.evidence = {"disk_number": 8}
        denied = AttachmentOwnershipError("Retained image changed")
        attachment._read_mapping = Mock(side_effect=denied)
        with operation_context("cleanup", slot=3), self.assertRaises(AttachmentOwnershipError) as caught:
            attachment.detach()
        self.assertIs(caught.exception, denied)
        attachment.native.virtual.DetachVirtualDisk.assert_not_called()
        event, = self.events("detach_ownership_failed")
        self.assertEqual((event["slot"], event["result"], event["cleanup"]), (3, "blocked", "unproven"))
        self.assertIn("Retained image changed", event["traceback"])

    def test_production_gate_and_confirmation_explain_rejected_authorization(self):
        service = ProductionVhdxService(Mock(), Mock(), Mock(), Mock(), runner_factory=Mock(), detector=Mock())
        service.preparation.store.path = self.root / "host_preparation.json"
        service.manifest.load.return_value = None
        service.preparation.elevated.return_value = False
        allowed, _ = service.gate([])
        self.assertFalse(allowed)
        with self.assertRaisesRegex(ProductionError, "Type exactly"):
            service.create(ProductionConfirmation(None, "WRONG"))
        service.runner_factory.assert_not_called()
        service.detector.assert_not_called()
        events = self.events("production_authorization_blocked")
        self.assertEqual([row["precondition"] for row in events], ["administrator_token", "typed_create_confirmation"])
        self.assertIn("ProductionError", events[-1]["traceback"])

    def test_caught_missing_file_observation_remains_needs_review_with_traceback(self):
        service = ProductionVhdxService(Mock(), Mock(), Mock(), Mock(), runner_factory=Mock(), detector=Mock())
        runner = Mock()
        runner.file_exists.return_value = False
        member = {"slot": 1, "ownership": {"file_key": "earlier"}, "created_at": "earlier", "path": "missing.vhdx"}
        with patch.object(service, "_validate_members"):
            observations = service._observe_files({"members": {"1": member}}, SimpleNamespace(paths=()), runner)
        self.assertEqual(observations["1"]["status"], "NEEDS REVIEW")
        runner.attach.assert_not_called()
        runner.create.assert_not_called()
        event, = self.events("unexpected_device_state")
        self.assertEqual((event["slot"], event["result"]), (1, "needs_review"))
        self.assertIn("Previously owned file is missing", event["traceback"])

    def test_stale_state_snapshot_records_actual_revision_without_commit(self):
        store = StateFile(self.root / "state.json")
        existing, stale = store.read({}), store.read({})
        store.commit(existing)
        before = store.path.read_bytes()
        with self.assertRaisesRegex(StateError, "stale write rejected"):
            store.commit(stale)
        self.assertEqual(store.path.read_bytes(), before)
        event, = self.events("state_revision_conflict")
        self.assertEqual(event["details"]["observed"], existing._revision)
        self.assertIsNone(event["details"]["expected"])
        self.assertEqual(event["result"], "blocked")

    def test_unavailable_event_writer_does_not_override_guard_rejection(self):
        with (patch.object(self.session.events, "write", side_effect=OSError("log unavailable")),
              self.assertRaisesRegex(ProductionError, "Type exactly")):
            ProductionConfirmation(None, "WRONG").check()
        self.assertIn("log unavailable", self.session.error)
