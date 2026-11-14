import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QMainWindow

from usb_array_manager.ui.operation_feedback import OperationFeedback


class OperationFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.window = QMainWindow()
        self.window._closing = False
        self.addCleanup(self.window.close)
        self.settings = Mock()
        self.settings.value.return_value = True
        self.enterContext(patch(
            "usb_array_manager.ui.operation_feedback.QSettings",
            return_value=self.settings,
        ))
        self.feedback = OperationFeedback(self.window)
        self.sound = self.enterContext(patch.object(self.feedback, "_play_sound"))
        self.dialog = self.enterContext(patch(
            "usb_array_manager.ui.operation_feedback.QMessageBox"
        ))

    def test_result_waits_for_worker_exit_before_completion_sound_and_dialog(self):
        self.feedback.begin("Four-member validation")
        self.assertEqual(self.feedback.bar.maximum(), 0)
        self.feedback.update("Cleaning up Slot 4")
        self.feedback.result(True, "All four files detached and deleted")
        self.sound.assert_not_called()
        self.assertTrue(self.feedback.active)
        self.feedback.finish()
        self.assertEqual(self.feedback.bar.value(), 100)
        self.assertFalse(self.feedback.timer.isActive())
        self.sound.assert_called_once_with(True)
        self.dialog.return_value.open.assert_called_once()
        self.feedback.finish()
        self.sound.assert_called_once()

    def test_missing_result_and_failure_never_look_successful(self):
        self.feedback.begin("Verify owned files")
        self.feedback.update("Attaching Slot 2")
        self.feedback.finish()
        self.assertEqual(self.feedback.bar.value(), 0)
        self.sound.assert_called_once_with(False)
        self.assertIn("Needs review", self.feedback.label.text())

    def test_sound_preference_and_background_and_shutdown_are_quiet(self):
        self.feedback.sound.setChecked(False)
        self.settings.setValue.assert_called_with("completion_sound", False)
        self.feedback.begin("Inspection")
        self.feedback.result(True, "Owned and detached")
        self.feedback.finish()
        self.sound.assert_not_called()
        self.dialog.return_value.open.assert_called_once()
        self.dialog.reset_mock()
        self.feedback.begin("Review", notify=False)
        self.feedback.finish()
        self.dialog.return_value.open.assert_not_called()
        self.window._closing = True
        self.feedback.begin("Validation")
        self.feedback.finish()
        self.dialog.return_value.open.assert_not_called()

    def test_percent_cannot_claim_completion_before_cleanup(self):
        self.feedback.begin("Benchmark")
        self.feedback.update("Deleting temporary file", 100)
        self.assertEqual(self.feedback.bar.value(), 99)

    def test_gui_production_path_uses_feedback_and_background_inspection_is_quiet(self):
        from test_production_ui import ProductionWindowTests

        fixture = ProductionWindowTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        window = fixture.window
        feedback = window._operation_feedback
        with (
            patch.object(feedback, "_play_sound") as sound,
            patch("usb_array_manager.ui.operation_feedback.QMessageBox") as popup,
        ):
            window._inspect_production_files(notify=False)
            fixture.finish()
            self.assertFalse(feedback.active)
            sound.assert_not_called()
            popup.return_value.open.assert_not_called()
            window._inspect_production_files()
            self.assertTrue(feedback.active)
            fixture.finish()
            self.assertFalse(feedback.active)
            popup.return_value.open.assert_called_once()
            sound.assert_called_once_with(True)
            sound.reset_mock()
            with patch.object(
                fixture.domain.service, "inspect", side_effect=RuntimeError("Inspection unavailable")
            ):
                window._inspect_production_files()
                fixture.finish()
            self.assertEqual(feedback.bar.value(), 0)
            sound.assert_called_once_with(False)

    def test_owned_stale_set_passes_inspection_and_missing_file_still_warns(self):
        from test_production_ui import ProductionWindowTests

        fixture = ProductionWindowTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        domain, window = fixture.domain, fixture.window
        domain.create()
        window._production_service = domain.make_service()
        domain.runner.calls.clear()
        feedback = window._operation_feedback
        with patch.object(feedback, "_play_sound") as sound:
            window._inspect_production_files()
            fixture.finish()
            self.assertEqual(fixture.page.snapshot["state"], "STALE")
            self.assertEqual(fixture.page.snapshot["verified"], 0)
            self.assertEqual(feedback.bar.value(), 100)
            feedback.dialog.setWindowTitle.assert_called_with("Production VHDX inspection")
            self.assertIn(
                "explicit verification required",
                feedback.dialog.setInformativeText.call_args.args[0],
            )
            sound.assert_called_once_with(True)
            self.assertFalse(any(c[0] in {"create", "attach", "detach"} for c in domain.runner.calls))
            missing = next(iter(domain.runner.files))
            domain.runner.files.pop(missing)
            sound.reset_mock()
            window._inspect_production_files()
            fixture.finish()
            self.assertEqual(fixture.page.snapshot["state"], "NEEDS REVIEW")
            self.assertEqual(feedback.bar.value(), 0)
            sound.assert_called_once_with(False)
