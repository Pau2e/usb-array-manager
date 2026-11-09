import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from usb_array_manager.services import structured_events
from usb_array_manager.ui.inventory_refresh import observe_production_files
from usb_array_manager.ui.main_window import MainWindow


class RuntimeLogReviewTests(unittest.TestCase):
    def test_repeated_missing_file_still_checked_and_changed_target_logged(self):
        member = {
            "path": "example.vhdx",
            "ownership": {"image_id": "id"},
            "created_at": "recorded",
        }
        manifest = Mock()
        manifest.load.side_effect = [
            {"members": {"1": dict(member)}},
            {"members": {"1": dict(member)}},
            {"members": {"1": dict(member, path="changed.vhdx")}},
        ]
        runner = Mock()
        runner.file_exists.return_value = False
        with patch("usb_array_manager.ui.inventory_refresh.log_exception") as logged:
            first = observe_production_files(manifest, lambda: runner)
            second = observe_production_files(manifest, lambda: runner, previous=first)
            self.assertEqual(first, second)
            self.assertEqual(logged.call_count, 1)
            changed = observe_production_files(
                manifest, lambda: runner, previous=second
            )
            self.assertEqual(logged.call_count, 2)
        self.assertEqual(changed["observations"]["1"]["status"], "NEEDS REVIEW")
        self.assertEqual(runner.file_exists.call_count, 3)
        runner.create.assert_not_called()
        runner.attach.assert_not_called()
        runner.detach.assert_not_called()

    def test_recovered_file_then_missing_again_logs_new_failure(self):
        member = {
            "path": "example.vhdx",
            "ownership": {"image_id": "id"},
            "expected_image_id": "id",
            "created_at": "recorded",
        }
        manifest = Mock()
        manifest.load.return_value = {"members": {"1": member}}
        runner = Mock()
        runner.file_exists.side_effect = [False, True, False]
        runner.is_attached.return_value = False
        runner.assert_owned = Mock()
        with (
            patch("usb_array_manager.ui.inventory_refresh.log_exception") as logged,
            patch(
                "usb_array_manager.ui.inventory_refresh.file_stamp",
                return_value=(1024, 1),
            ),
        ):
            first = observe_production_files(manifest, lambda: runner)
            recovered = observe_production_files(
                manifest, lambda: runner, previous=first
            )
            final = observe_production_files(
                manifest, lambda: runner, previous=recovered
            )
        self.assertTrue(recovered["observations"]["1"]["owned"])
        self.assertFalse(final["observations"]["1"]["owned"])
        self.assertEqual(logged.call_count, 2)
        runner.assert_owned.assert_called_once_with(member)

    def test_git_revision_survives_missing_git_executable(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            git = root / ".git"
            branch = git / "refs/heads/development/v0.8.3"
            branch.parent.mkdir(parents=True)
            revision = "a" * 40
            branch.write_text(revision, encoding="ascii")
            (git / "HEAD").write_text(
                "ref: refs/heads/development/v0.8.3", encoding="ascii"
            )
            with (
                patch.object(
                    structured_events,
                    "__file__",
                    str(root / "src/pkg/services/structured_events.py"),
                ),
                patch.object(
                    structured_events.subprocess, "run", side_effect=FileNotFoundError
                ),
            ):
                self.assertEqual(structured_events.git_revision(), revision)
                branch.unlink()
                (git / "packed-refs").write_text(
                    revision + " refs/heads/development/v0.8.3\n", encoding="ascii"
                )
                self.assertEqual(structured_events.git_revision(), revision)
                (git / "HEAD").write_text(revision, encoding="ascii")
                self.assertEqual(structured_events.git_revision(), revision)
                (git / "HEAD").write_text("ref: refs/../../outside", encoding="ascii")
                self.assertIsNone(structured_events.git_revision())

    def test_close_waits_for_readonly_scan_and_describes_inventory(self):
        window = SimpleNamespace(
            _scan_thread=Mock(),
            _storage_job_active=lambda: False,
            _device_change_timer=Mock(),
            _reconciliation_timer=Mock(),
            _remove_native_event_filter=Mock(),
            _benchmark_batch=None,
            _benchmark_thread=None,
            _vhdx_batch=None,
            _vhdx_thread=None,
            _together_thread=None,
            _cleanup_thread=None,
            _connection_thread=None,
            _connection_review_active=False,
            _status=Mock(),
            _benchmarks_tab=SimpleNamespace(status=Mock()),
        )
        event = Mock()
        MainWindow.closeEvent(window, event)
        self.assertTrue(window._closing)
        event.ignore.assert_called_once()
        event.accept.assert_not_called()
        self.assertIn("read-only inventory", window._status.setText.call_args.args[0])
