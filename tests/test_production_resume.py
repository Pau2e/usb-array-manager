import copy
import unittest
from dataclasses import replace
from unittest.mock import patch

import test_production_vhdx as domain_tests
from usb_array_manager.services.production_vhdx import (
    ProductionError,
    ProductionResumeConfirmation,
    RESUME_PHRASE,
    VERIFY_PHRASE,
    digest,
)
from usb_array_manager.services.host_preparation import PreparationError


class ProductionResumeTests(unittest.TestCase):
    def setUp(self):
        self.domain = domain_tests.ProductionVhdxTests(
            "test_typed_confirmation_no_single_click_execution"
        )
        self.domain.setUp()
        self.addCleanup(self.domain.doCleanups)
        self.service = self.domain.service
        review = self.service.review()
        self.domain.runner.fail_create = review.paths[3]
        with self.assertRaises(ProductionError):
            self.domain.create()
        self.domain.runner.fail_create = None
        self.data = self.domain.manifest.load()
        self.data["state"] = (
            "CREATING"  # Simulate a process ending before its final save.
        )
        self.data["members"]["3"]["state"] = (
            "NOT CREATED"  # Historical stale presentation field.
        )
        self.domain.manifest.save(self.data)
        self.before = copy.deepcopy(self.domain.runner.files)
        self.domain.runner.calls.clear()

    def confirmation(self):
        return ProductionResumeConfirmation(self.service.review_resume(), RESUME_PHRASE)

    def mutations(self):
        return [
            c
            for c in self.domain.runner.calls
            if c[0] in {"create", "attach", "detach", "prepare_paths"}
        ]

    def test_readonly_reconciliation_proves_three_and_corrects_stale_slot_three(self):
        before = self.domain.manifest.path.read_bytes()
        result = self.service.inspect()
        self.assertEqual(result["created"], 3)
        self.assertEqual(result["recorded_created"], 3)
        self.assertTrue(result["resume_available"])
        self.assertFalse(result["verification_available"])
        self.assertTrue(result["file_observations"]["3"]["owned"])
        self.assertEqual(result["file_observations"]["4"]["status"], "NOT CREATED")
        self.assertEqual(result["verified"], 0)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(before, self.domain.manifest.path.read_bytes())

    def test_explicit_resume_creates_only_four_preserves_three_then_verifies_detaches(
        self,
    ):
        confirmation = self.confirmation()
        self.assertEqual(confirmation.review.existing, ("1", "2", "3"))
        self.assertEqual(confirmation.review.missing, ("4",))
        self.assertEqual(self.mutations(), [])
        with patch("subprocess.run") as commands:
            result = self.service.resume(confirmation)
        commands.assert_not_called()
        created = [c for c in self.mutations() if c[0] == "create"]
        self.assertEqual([c[1] for c in created], [self.data["members"]["4"]["path"]])
        for path, identity in self.before.items():
            self.assertEqual(identity, self.domain.runner.files[path])
        for slot in ("1", "2", "3"):
            self.assertEqual(
                result["members"][slot]["ownership"],
                self.data["members"][slot]["ownership"],
            )
            self.assertEqual(
                result["members"][slot]["created_at"],
                self.data["members"][slot]["created_at"],
            )
        self.assertEqual(result["generation"], self.data["generation"])
        self.assertEqual(result["state"], "READY")
        self.assertEqual(len([c for c in self.mutations() if c[0] == "attach"]), 4)
        self.assertEqual(len([c for c in self.mutations() if c[0] == "detach"]), 4)
        self.assertEqual(self.service.inspect()["verified"], 4)
        self.assertFalse(self.domain.runner.attached)

    def test_resume_phrase_is_distinct_and_exact(self):
        review = self.service.review_resume()
        for phrase in (
            "",
            "CREATE PRODUCTION VHDXS",
            RESUME_PHRASE.lower(),
            RESUME_PHRASE + " ",
        ):
            with self.subTest(phrase=phrase), self.assertRaises(ProductionError):
                self.service.resume(ProductionResumeConfirmation(review, phrase))
        self.assertEqual(self.mutations(), [])

    def test_changed_existing_file_or_native_identity_blocks_every_mutation(self):
        confirmation = self.confirmation()
        path = self.data["members"]["3"]["path"]
        self.domain.runner.files[path]["image_id"] = "changed-native-id"
        with self.assertRaises(ProductionError):
            self.service.resume(confirmation)
        state = self.service.inspect()
        self.assertFalse(state["resume_available"])
        self.assertEqual(state["created"], 2)
        self.assertEqual(state["recorded_created"], 3)
        self.assertEqual(state["file_observations"]["3"]["status"], "NEEDS REVIEW")
        self.assertEqual(self.mutations(), [])

    def test_missing_previously_owned_file_is_never_recreated(self):
        del self.domain.runner.files[self.data["members"]["2"]["path"]]
        with self.assertRaises(ProductionError):
            self.service.review_resume()
        state = self.service.inspect()
        self.assertIn("never recreate", state["file_observations"]["2"]["reason"])
        self.assertFalse(state["resume_available"])
        self.assertEqual(self.mutations(), [])

    def test_foreign_slot_four_target_blocks_without_adoption(self):
        confirmation = self.confirmation()
        self.domain.runner.files[self.data["members"]["4"]["path"]] = {"unowned": True}
        with self.assertRaises(ProductionError):
            self.service.resume(confirmation)
        self.assertFalse(self.service.inspect()["resume_available"])
        self.assertEqual(self.mutations(), [])

    def test_manifest_change_after_review_requires_fresh_confirmation(self):
        confirmation = self.confirmation()
        self.data["events"].append(dict(message="new event"))
        self.domain.manifest.save(self.data)
        with self.assertRaises(ProductionError):
            self.service.resume(confirmation)
        self.assertEqual(self.mutations(), [])

    def test_resume_requires_fresh_session_validation_and_all_prepared(self):
        self.domain.backend.record_together(None)
        with self.assertRaises(ProductionError):
            self.service.review_resume()
        self.domain.temporary_proof()
        self.domain.preparation._record(1, "NEEDS REVIEW", "host changed")
        with self.assertRaises(ProductionError):
            self.service.review_resume()
        self.assertEqual(self.mutations(), [])

    def test_host_identity_volume_size_health_or_free_space_change_blocks(self):
        originals = self.domain.devices
        for change in ("identity", "volume", "capacity", "health", "free"):
            self.domain.devices = originals
            member = originals[0]
            volume = member.host_volumes[0]
            if change == "identity":
                member = replace(
                    member, serial_number="foreign", pnp_device_id="foreign"
                )
            elif change == "volume":
                member = replace(
                    member,
                    host_volumes=(
                        replace(
                            volume,
                            identity="\\\\?\\Volume{ffffffff-1111-2222-3333-444444444444}\\",
                        ),
                    ),
                )
            elif change == "capacity":
                member = replace(
                    member,
                    host_volumes=(
                        replace(
                            volume, capacity_bytes=25 * 1024**3, free_bytes=24 * 1024**3
                        ),
                    ),
                )
            elif change == "health":
                member = replace(
                    member, host_volumes=(replace(volume, health_status="Warning"),)
                )
            else:
                member = replace(
                    member, host_volumes=(replace(volume, free_bytes=1024),)
                )
            self.domain.devices = [member, *originals[1:]]
            with (
                self.subTest(change=change),
                self.assertRaises((ProductionError, PreparationError)),
            ):
                self.service.review_resume()
        self.assertEqual(self.mutations(), [])

    def test_resume_failure_retains_all_existing_and_never_retries(self):
        confirmation = self.confirmation()
        self.domain.runner.fail_create = self.data["members"]["4"]["path"]
        with self.assertRaises(ProductionError):
            self.service.resume(confirmation)
        self.assertEqual(self.domain.runner.files, self.before)
        self.assertEqual(len([c for c in self.mutations() if c[0] == "create"]), 1)
        self.assertFalse(any(c[0] == "attach" for c in self.mutations()))
        self.assertEqual(self.domain.manifest.load()["state"], "INCOMPLETE")

    def test_resume_canpool_failure_detaches_all_and_never_marks_ready(self):
        def unsafe(rows):
            rows[3]["can_pool"] = False
            return rows

        self.domain.runner.mutate_rows = unsafe
        with self.assertRaises(ProductionError):
            self.service.resume(self.confirmation())
        self.assertEqual(len(self.domain.runner.files), 4)
        self.assertEqual(len([c for c in self.mutations() if c[0] == "detach"]), 4)
        self.assertFalse(self.domain.runner.attached)
        self.assertNotEqual(self.domain.manifest.load()["state"], "READY")
        self.assertEqual(self.service.inspect()["verified"], 0)

    def test_unexpected_attachment_blocks_resume_without_detaching_it(self):
        self.domain.runner.attached.add(self.data["members"]["1"]["path"])
        with self.assertRaises(ProductionError):
            self.service.review_resume()
        self.assertEqual(self.mutations(), [])

    def test_complete_interrupted_set_offers_verification_without_creation(self):
        self.service.resume(self.confirmation())
        data = self.domain.manifest.load()
        data["state"] = "VERIFYING"
        self.domain.manifest.save(data)
        restarted = self.domain.make_service()
        self.domain.runner.calls.clear()
        before = digest(self.domain.runner.files)
        state = restarted.inspect()
        self.assertEqual(state["created"], 4)
        self.assertEqual(state["state"], "STALE")
        self.assertTrue(state["verification_available"])
        self.assertFalse(state["resume_available"])
        with self.assertRaises(ProductionError):
            restarted.review_resume()
        self.assertEqual(self.mutations(), [])
        result = restarted.verify_existing(VERIFY_PHRASE, data["generation"], expected_manifest_digest=digest(self.domain.manifest.load()))
        self.assertEqual(result["state"], "READY")
        self.assertFalse(any(c[0] == "create" for c in self.mutations()))
        self.assertEqual(before, digest(self.domain.runner.files))


if __name__ == "__main__":
    unittest.main()
