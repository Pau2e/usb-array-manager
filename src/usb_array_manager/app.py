from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication, QMessageBox

from usb_array_manager import __version__
from usb_array_manager.services.application_logging import start_logging, log_event, log_exception, record_saved_state, safety_event
from usb_array_manager.services.slot_store import default_slot_config_path
from usb_array_manager.services.state_file import ProcessFileLock, StateError
from usb_array_manager.ui.main_window import MainWindow


def main() -> int:
    session = start_logging(default_slot_config_path().parent / "logs")
    try:
        return _run_application(session)
    except BaseException as error:
        log_exception("Application", "Application failed", error)
        raise
    finally:
        session.close()


def _run_application(session) -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("USB Array Manager")
    app.setApplicationVersion(__version__)
    app.aboutToQuit.connect(lambda: safety_event("application_shutdown", result="event_loop_quitting"))
    if session.error:
        QMessageBox.warning(None, "Permanent log unavailable", session.error)

    try:
        writer = ProcessFileLock(
            default_slot_config_path().parent / "application.writer.lock", timeout=0
        )
        writer.__enter__()
    except (StateError, OSError) as error:
        log_exception("Application", "Writable instance ownership unavailable", error)
        QMessageBox.warning(
            None,
            "USB Array Manager — writer unavailable",
            "Another USB Array Manager instance may already be open, or writable state ownership could not be proven. "
            "This second instance will close without opening storage controls or changing application state.\n\n"
            + str(error),
        )
        return 2
    try:
        record_saved_state(default_slot_config_path().parent)
        window = MainWindow()
        window.show()
        log_event("Application", "Main window opened")
        exit_code = app.exec()
        safety_event("application_shutdown", result="event_loop_exited", details={"exit_code": exit_code})
        return exit_code
    finally:
        writer.__exit__(None, None, None)


if __name__ == "__main__":
    raise SystemExit(main())
