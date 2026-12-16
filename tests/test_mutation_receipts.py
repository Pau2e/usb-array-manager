import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_host_preparation as hosts
import test_production_vhdx as production

from usb_array_manager.services.application_logging import start_logging
from usb_array_manager.services.host_preparation import PreparationError
from usb_array_manager.services.mutation_receipts import MutationJournal
from usb_array_manager.services.probe_cleanup import ProbeCleanupBlocked
from usb_array_manager.services.state_file import StateError, StateFile


class MutationReceiptTests(unittest.TestCase):
    def setUp(self):
        self.domain = hosts.HostPreparationTests()
        self.domain.setUp()
        self.addCleanup(self.domain.doCleanups)
        self.journal = MutationJournal(self.domain.root / "mutation_operations.json")

    def test_intent_is_durable_before_format_and_final_outcome_correlates(self):
        session = start_logging(self.domain.root / "logs", install_hooks=False)
        self.addCleanup(session.close)
        intent_message = (
            "Intent recorded for Format-Volume NTFS. Outcome unverified. "
            "Inspect the target before resuming an interrupted operation."
        )

        def inspect_intent(*args, **kwargs):
            record = next(iter(self.journal.load()["operations"].values()))
            self.assertEqual(record["status"], "MUTATING")
            self.assertEqual(record["recovery"], intent_message)
            self.assertEqual(record["steps"][-1]["command"], "Format-Volume NTFS")
            self.assertEqual(record["target_slot"], 1)
            self.assertEqual(record["session_id"], session.session_id)

        self.domain.formatter.format.side_effect = inspect_intent
        self.domain.service.prepare(self.domain.confirmation)
        record = next(iter(self.journal.load()["operations"].values()))
        self.assertEqual(record["status"], "SUCCEEDED")
        self.assertEqual(
            record["postcondition"]["host_volumes"][0]["filesystem"], "NTFS"
        )
        events = [
            json.loads(line) for line in session.events_path.read_text().splitlines()
        ]
        self.assertEqual(
            [
                (e["result"], e["details"]["recovery"])
                for e in events
                if e["operation_id"] == record["operation_id"]
                and e["event_type"] == "mutation_receipt"
            ],
            [
                ("PRECHECK", "No storage command dispatched"),
                ("MUTATING", intent_message),
                ("SUCCEEDED", "Postconditions verified by production service"),
            ],
        )

    def test_target_changed_during_stage_commit_aborts_before_dispatch(self):
        self.domain.detector.side_effect = [
            [self.domain.before],
            [replace(self.domain.before, serial_number="OTHER")],
        ]
        with self.assertRaises(PreparationError):
            self.domain.service.prepare(self.domain.confirmation)
        self.domain.formatter.format.assert_not_called()
        self.assertEqual(
            next(iter(self.journal.load()["operations"].values()))["status"], "ABORTED"
        )

    def test_pending_cleanup_blocks_format(self):
        with (
            patch(
                "usb_array_manager.services.probe_cleanup.ProbeCleanupGate.require_clear",
                side_effect=ProbeCleanupBlocked("unresolved"),
            ),
            self.assertRaises(PreparationError),
        ):
            self.domain.service.prepare(self.domain.confirmation)
        self.domain.formatter.format.assert_not_called()

    def test_unwritable_receipt_blocks_format(self):
        with (
            patch.object(StateFile, "commit", side_effect=StateError("disk full")),
            self.assertRaises(StateError),
        ):
            self.domain.service.prepare(self.domain.confirmation)
        self.domain.formatter.format.assert_not_called()

    def test_failure_is_durable_and_restart_blocks_another_format(self):
        self.domain.formatter.format.side_effect = RuntimeError("uncertain format")
        with self.assertRaises(RuntimeError):
            self.domain.service.prepare(self.domain.confirmation)
        record = next(iter(self.journal.load()["operations"].values()))
        self.assertEqual(record["status"], "NEEDS_REVIEW")
        self.assertIn("uncertain format", record["traceback"])
        self.assertEqual(
            MutationJournal(self.journal.path).summary()["status"], "NEEDS_REVIEW"
        )
        with self.assertRaises(PreparationError):
            self.domain.service.prepare(self.domain.confirmation)
        self.assertEqual(self.domain.formatter.format.call_count, 1)

    def test_missing_terminal_receipt_survives_restart_as_pending(self):
        self.domain.service.prepare(self.domain.confirmation)
        data = self.journal.load()
        record = next(iter(data["operations"].values()))
        record.update(
            status="MUTATING",
            postcondition=None,
            recovery="No storage command dispatched",
        )
        StateFile(self.journal.path).commit(data)
        original = self.journal.path.read_bytes()
        summary = MutationJournal(self.journal.path).summary()
        self.assertEqual(summary["status"], "NEEDS_REVIEW")
        self.assertIn(
            "Format-Volume NTFS. Outcome unverified.", summary["pending"][0]["recovery"]
        )
        self.assertEqual(
            summary["pending"][0], summary["operations"][record["operation_id"]]
        )
        self.assertEqual(self.journal.path.read_bytes(), original)

    def test_corrupt_journal_blocks_before_format(self):
        for payload in (
            '{"schema_version":1,"operations":{"x":{}}}',
            '{"schema_version":true,"operations":{}}',
        ):
            self.journal.path.write_text(payload)
            with self.assertRaises(StateError):
                self.domain.service.prepare(self.domain.confirmation)
        self.domain.formatter.format.assert_not_called()

    def test_production_receipt_retains_verified_ownership_and_clean_detach(self):
        domain = production.ProductionVhdxTests()
        domain.setUp()
        self.addCleanup(domain.doCleanups)
        session = start_logging(domain.root / "logs", install_hooks=False)
        self.addCleanup(session.close)
        result = domain.create()
        journal = MutationJournal(domain.root / "mutation_operations.json")
        record = next(iter(journal.load()["operations"].values()))
        self.assertEqual(record["status"], "SUCCEEDED")
        self.assertEqual(record["postcondition"]["state"], "READY")
        events = [
            json.loads(line) for line in session.events_path.read_text().splitlines()
        ]
        intents = [
            e["details"]
            for e in events
            if e["operation_id"] == record["operation_id"]
            and e["event_type"] == "mutation_receipt"
            and e["result"] == "MUTATING"
        ]
        self.assertEqual(len(intents), len(record["steps"]))
        for intent, step in zip(intents, record["steps"], strict=True):
            self.assertIn(
                f"Intent recorded for {step['command']}. Outcome unverified.",
                intent["recovery"],
            )
        self.assertEqual(
            len(
                [s for s in record["steps"] if s["command"] == "create production VHDX"]
            ),
            4,
        )
        self.assertTrue(
            all(m["detach"] == "DETACHED CLEANLY" for m in result["members"].values())
        )

    def test_cleanup_blocks_production_review_and_no_runner_mutates(self):
        domain = production.ProductionVhdxTests()
        domain.setUp()
        self.addCleanup(domain.doCleanups)
        with (
            patch(
                "usb_array_manager.services.probe_cleanup.ProbeCleanupGate.require_clear",
                side_effect=ProbeCleanupBlocked("unresolved"),
            ),
            self.assertRaises(ProbeCleanupBlocked),
        ):
            domain.service.review()
        self.assertEqual(domain.runner.files, {})

    def test_same_generation_manifest_change_after_confirmation_blocks_attachment(self):
        domain = production.ProductionVhdxTests()
        domain.setUp()
        self.addCleanup(domain.doCleanups)
        result = domain.create()
        expected = production.digest(result)
        changed = domain.manifest.load()
        changed["events"].append({"message": "changed after confirmation"})
        domain.manifest.save(changed)
        domain.runner.calls.clear()
        with self.assertRaises(production.ProductionError):
            domain.service.verify_existing(
                production.VERIFY_PHRASE,
                result["generation"],
                expected_manifest_digest=expected,
            )
        self.assertFalse(
            any(c[0] in {"attach", "detach", "create"} for c in domain.runner.calls)
        )
