from __future__ import annotations

import threading

from PySide6.QtCore import QThread, Signal

from usb_array_manager.models.storage_device import StorageDevice
from usb_array_manager.services.vhdx_together import validate_vhdxs_together
from usb_array_manager.services.application_logging import bind_operation, log_event, log_exception


class VhdxTogetherThread(QThread):
    validation_finished = Signal(object)
    validation_failed = Signal(str)
    progress = Signal(str)
    diagnostic = Signal(str)

    def __init__(self, devices: tuple[StorageDevice, ...], parent=None) -> None:
        super().__init__(parent)
        self.devices = devices
        self._cancel_event = threading.Event()
        self.receipt_callback = None
        self.operation_id = None

    def cancel(self) -> None:
        # The service observes this between stages; its cleanup never cancels.
        log_event("Four-member validation worker", "Cancellation requested; current cleanup must finish.")
        self._cancel_event.set()

    def run(self) -> None:
        with bind_operation("vhdx.together", operation_id=self.operation_id):
            self._run_validation()

    def _run_validation(self) -> None:
        log_event("Four-member validation worker", f"Started: devices={self.devices!r}")
        try:
            result = validate_vhdxs_together(
                self.devices, progress=self.progress.emit,
                diagnostic=self.diagnostic.emit, cancel_event=self._cancel_event,
                receipt=self.receipt_callback,
            )
        except Exception as error:
            log_exception("Four-member validation worker", "Validation failed.", error)
            self.validation_failed.emit(str(error))
        else:
            log_event("Four-member validation worker", f"Completed: {result!r}")
            self.validation_finished.emit(result)
