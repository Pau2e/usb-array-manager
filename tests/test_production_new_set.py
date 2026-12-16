import copy
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_production_vhdx as fixtures
from PySide6.QtWidgets import QApplication

from usb_array_manager.services.application_logging import bind_operation
from usb_array_manager.services.mutation_receipts import MutationJournal
from usb_array_manager.services.production_vhdx import (
    NEW_SET_PHRASE,
    ProductionError,
    ProductionNewSetConfirmation,
    digest,
    historical_host_key,
)
from usb_array_manager.services.production_windows import image_path
from usb_array_manager.services.state_file import StateError, StateFile
from usb_array_manager.ui.production_vhdx import ProductionConfirmationDialog


class ProductionNewSetTests(unittest.TestCase):
    def setUp(self):
        self.domain = fixtures.ProductionVhdxTests()
        self.domain.setUp()
        self.addCleanup(self.domain.doCleanups)
        self.domain.create()
        self.old = copy.deepcopy(dict(self.domain.manifest.load()))
        self.domain.runner.files.clear()
        self.domain.runner.calls.clear()

    def confirmation(self):
        return ProductionNewSetConfirmation(
            self.domain.service.review_new_set(), NEW_SET_PHRASE
        )

    def mutations(self):
        return [
            c
            for c in self.domain.runner.calls
            if c[0] in {"prepare_paths", "create", "attach", "detach"}
        ]

    def test_review_preserves_manifest_and_requires_own_confirmation_phrase(self):
        before = self.domain.manifest.path.read_bytes()
        confirmation = self.confirmation()
        self.assertEqual(self.domain.manifest.path.read_bytes(), before)
        self.assertEqual(self.mutations(), [])
        self.assertTrue(
            all(
                p not in [m["path"] for m in self.old["members"].values()]
                for p in confirmation.review.production.paths
            )
        )
        for path in confirmation.review.production.paths:
            self.assertEqual(str(image_path(path)), path)
        with self.assertRaises(ProductionError):
            self.domain.service.create(replace(confirmation, phrase=fixtures.PHRASE))
        self.assertEqual(self.mutations(), [])

    def test_new_generation_retains_complete_history_and_uses_shared_verification(self):
        confirmation = self.confirmation()
        result = self.domain.service.create(confirmation)
        self.assertEqual(result["state"], "READY")
        self.assertEqual(result["previous_manifest"], self.old)
        self.assertEqual(result["previous_manifest_digest"], digest(self.old))
        self.assertEqual(result["generation"], confirmation.review.path_generation)
        self.assertEqual(len([c for c in self.mutations() if c[0] == "create"]), 4)
        self.assertTrue(
            all(m["detach"] == "DETACHED CLEANLY" for m in result["members"].values())
        )
        self.assertEqual(self.domain.service.inspect()["verified"], 4)

    def test_changed_manifest_after_confirmation_aborts_without_writes(self):
        confirmation = self.confirmation()
        current = self.domain.manifest.load()
        current["events"].append({"message": "concurrent change"})
        self.domain.manifest.save(current)
        with self.assertRaises(ProductionError):
            self.domain.service.create(confirmation)
        self.assertEqual(self.mutations(), [])

    def test_any_old_file_returning_after_review_blocks_new_set(self):
        confirmation = self.confirmation()
        old_member = self.old["members"]["1"]
        self.domain.runner.files[old_member["path"]] = old_member["ownership"]
        with self.assertRaises(ProductionError):
            self.domain.service.create(confirmation)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(dict(self.domain.manifest.load()), self.old)

    def test_new_target_collision_blocks_before_history_changes(self):
        confirmation = self.confirmation()
        self.domain.runner.files[confirmation.review.production.paths[3]] = {
            "foreign": True
        }
        with self.assertRaises(ProductionError):
            self.domain.service.create(confirmation)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(dict(self.domain.manifest.load()), self.old)

    def test_pending_prior_receipt_blocks_new_set(self):
        journal = MutationJournal(self.domain.root / "mutation_operations.json")
        data = journal.load()
        record = next(iter(data["operations"].values()))
        record["status"] = "MUTATING"
        StateFile(journal.path).commit(data)
        with self.assertRaises(ProductionError):
            self.confirmation()
        self.assertEqual(self.mutations(), [])

    def test_partial_new_set_retains_both_generations_and_owned_created_files(self):
        confirmation = self.confirmation()
        self.domain.runner.fail_create = confirmation.review.production.paths[2]
        with self.assertRaises(ProductionError):
            self.domain.service.create(confirmation)
        result = self.domain.manifest.load()
        self.assertEqual(result["state"], "INCOMPLETE")
        self.assertEqual(result["previous_manifest"], self.old)
        self.assertEqual(len(self.domain.runner.files), 2)
        self.assertEqual(
            MutationJournal(self.domain.root / "mutation_operations.json").summary()[
                "status"
            ],
            "NEEDS_REVIEW",
        )

    def test_dialog_cancellation_default_and_new_phrase_only(self):
        application = QApplication.instance() or QApplication([])
        confirmation = self.confirmation()
        dialog = ProductionConfirmationDialog(confirmation.review)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.execute_button.isEnabled())
        dialog.phrase.setText(fixtures.PHRASE)
        self.assertFalse(dialog.execute_button.isEnabled())
        dialog.phrase.setText(NEW_SET_PHRASE)
        self.assertTrue(dialog.execute_button.isEnabled())
        self.assertIsInstance(dialog.confirmation(), ProductionNewSetConfirmation)
        self.assertEqual(self.mutations(), [])
        application.processEvents()

    def test_duplicate_operation_id_preserves_original_receipt(self):
        confirmation = self.confirmation()
        with bind_operation("create", operation_id="repeat-id"):
            with self.assertRaises(ProductionError):
                self.domain.service.create(replace(confirmation, phrase="WRONG"))
            with self.assertRaises(StateError):
                self.domain.service.create(confirmation)
        self.assertEqual(self.mutations(), [])

    def test_old_file_returning_between_members_stops_further_creation(self):
        confirmation = self.confirmation()
        create = self.domain.runner.create
        old = self.old["members"]["1"]

        def create_and_restore_old(*args):
            result = create(*args)
            self.domain.runner.files[old["path"]] = old["ownership"]
            return result

        with (
            patch.object(
                self.domain.runner, "create", side_effect=create_and_restore_old
            ),
            self.assertRaises(ProductionError),
        ):
            self.domain.service.create(confirmation)
        self.assertEqual(len([c for c in self.mutations() if c[0] == "create"]), 1)
        self.assertEqual(self.domain.runner.files[old["path"]], old["ownership"])

    def test_gui_button_uses_review_worker_then_typed_confirmation(self):
        from test_production_ui import ProductionWindowTests

        fixture = ProductionWindowTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.domain.create()
        fixture.domain.runner.files.clear()
        legacy = fixture.domain.manifest.load()
        for member in legacy["members"].values():
            member["host_key"]["physical"]["location_paths"] = ["PREVIOUS PORT"]
        fixture.domain.manifest.save(legacy)
        prior = copy.deepcopy(dict(fixture.domain.manifest.load()))
        fixture.page.set_snapshot(fixture.domain.service.inspect())
        self.assertFalse(fixture.page.snapshot["inspection_complete"])
        fixture.page.set_prerequisites(True, "Current proof", hosts_ready=True)
        self.assertTrue(fixture.page.new_set_button.isEnabled())
        with patch(
            "usb_array_manager.ui.main_window.ProductionConfirmationDialog"
        ) as dialog:
            dialog.return_value.exec.return_value = 1
            dialog.return_value.confirmation.side_effect = lambda: (
                ProductionNewSetConfirmation(dialog.call_args.args[0], NEW_SET_PHRASE)
            )
            fixture.page.new_set_button.click()
            fixture.finish()
        self.assertEqual(fixture.page.snapshot["state"], "READY")
        self.assertEqual(fixture.domain.manifest.load()["previous_manifest"], prior)

    def test_legacy_braces_and_port_paths_reconcile_without_losing_strong_proof(self):
        data = self.domain.manifest.load()
        for member in data["members"].values():
            physical = member["host_key"]["physical"]
            if physical["container_id"]:
                physical["container_id"] = (
                    "{" + physical["container_id"].strip("{}") + "}"
                )
            physical["location_paths"] = ["OLD USB PORT"]
            physical.pop("serial_number", None)
        self.domain.manifest.save(data)
        self.confirmation().check()
        canonical = copy.deepcopy(data["members"]["1"]["host_key"])
        canonical["physical"]["container_id"] = "12345678-1234-1234-1234-123456789012"
        braced = copy.deepcopy(canonical)
        braced["physical"]["container_id"] = "{12345678-1234-1234-1234-123456789012}"
        self.assertEqual(historical_host_key(canonical), historical_host_key(braced))
        for conflicting in ("OTHER", 0, False):
            braced["physical"]["serial_number"] = conflicting
            with self.assertRaises(ProductionError):
                historical_host_key(braced)
        self.assertEqual(self.mutations(), [])
        changed = self.domain.manifest.load()
        changed["members"]["1"]["host_key"]["physical"]["pnp_device_id"] = "CONFLICTING"
        self.domain.manifest.save(changed)
        with self.assertRaises(ProductionError):
            self.confirmation()
        self.assertEqual(self.mutations(), [])
