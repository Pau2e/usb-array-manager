from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from PySide6.QtCore import QDateTime, QThread, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QInputDialog,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QWidget,
)

from usb_array_manager import __version__
from usb_array_manager.services.application_logging import bind_operation, log_event, log_exception, safety_event
from usb_array_manager.services.production_vhdx import ProductionManifest, ProductionVhdxService
from usb_array_manager.ui.production_vhdx import ProductionWorker, ProductionConfirmationDialog
from usb_array_manager.models.benchmark_result import BenchmarkResult
from usb_array_manager.models.raid_backend import (
    NEEDS_ADMINISTRATOR,
    SUPPORTED,
    UNKNOWN,
    BackendAssessment,
)
from usb_array_manager.models.saved_raid10_plan import SavedRaid10Plan
from usb_array_manager.models.storage_device import StorageDevice
from usb_array_manager.models.vhdx_probe import (
    VhdxBenchmarkComparison,
    VhdxProbeResult,
    VhdxTogetherResult,
)
from usb_array_manager.services.batch_results import (
    average_benchmark_results,
    average_vhdx_comparisons,
)
from usb_array_manager.services.benchmark import (
    BenchmarkCancelled,
    BenchmarkError,
    BenchmarkSafetyError,
    BenchmarkSettings,
    check_benchmark_target,
    run_benchmark,
)
from usb_array_manager.services.benchmark_store import (
    BenchmarkStore,
    BenchmarkStoreError,
)
from usb_array_manager.services.device_monitor import WindowsDeviceEventFilter
from usb_array_manager.services.host_health import describe_health
from usb_array_manager.services.host_write_target import HostWriteTarget
from usb_array_manager.services.host_preparation import (
    HostPreparationService,
    PreparationError,
    PreparationStore,
    physical_matches,
)
from usb_array_manager.services.production_planning import (
    gib,
    plan_production,
    validation_fingerprint,
    with_preparation_readiness,
)
from usb_array_manager.services.raid10_plan_store import (
    Raid10PlanStore,
    Raid10PlanStoreError,
)
from usb_array_manager.services.raid_backend import (
    VhdxStorageSpacesBackend,
    WindowsStorageSpacesBackend,
)
from usb_array_manager.services.slot_store import (
    SLOT_COUNT,
    SlotConflictError,
    SlotStore,
    SlotStoreError,
)
from usb_array_manager.services.vhdx_probe import probe_vhdx_backend
from usb_array_manager.services.probe_cleanup import ProbeCleanupGate, ProbeCleanupBlocked
from usb_array_manager.services.windows_cim import (
    DeviceDetectionError,
    detect_usb_storage_devices,
)
from usb_array_manager.ui.device_tabs import (
    BackendDeploymentTab,
    BenchmarksTab,
    LogsTab,
    OverviewTab,
)
from usb_array_manager.ui.host_preparation import (
    HostConfirmationDialog,
    HostConnectionDialog,
    HostPreparationThread,
)
from usb_array_manager.ui.raid10_planner_dialog import Raid10PlannerDialog
from usb_array_manager.ui.vhdx_together_worker import VhdxTogetherThread
from usb_array_manager.ui.inventory_refresh import InventorySnapshot, inventory_key, safety_key, observe_production_files, describe_safety_change
from usb_array_manager.ui.operation_feedback import OperationFeedback
from usb_array_manager.services.storage_deployment import StorageDeploymentService
from usb_array_manager.ui.storage_deployment import DeploymentDialog, AttachmentDialog, AttachmentResumeDialog, LogRecoveryDialog
from usb_array_manager.services.deployment_attachments import AttachmentReview
from usb_array_manager.services.deployment_attachment_resume import AttachmentResumeReview
from usb_array_manager.services.deployment_log_recovery import LogRecoveryReview


class DeviceScanThread(QThread):
    scan_succeeded = Signal(object)
    scan_failed = Signal(str)

    def run(self) -> None:
        with bind_operation("inventory.refresh"):
            self._scan()

    def _scan(self) -> None:
        log_event("Inventory worker", "Started read-only device scan.")
        try:
            devices = detect_usb_storage_devices()
            observer = getattr(self, 'production_observer', None)
            if observer:
                try:
                    production = observer()
                except Exception as error:
                    log_exception("Inventory worker", "Production observation failed during device scan.", error)
                    production = dict(error=str(error))
                result = InventorySnapshot(tuple(devices), production)
            else:
                result = devices
        except DeviceDetectionError as error:
            log_exception("Inventory worker", "Device scan failed.", error)
            self.scan_failed.emit(str(error))
        except Exception as error:
            log_exception("Inventory worker", "Unexpected device scan failure.", error)
            self.scan_failed.emit(f"Unexpected detection error: {error}")
        else:
            log_event("Inventory worker", f"Completed: {result!r}")
            self.scan_succeeded.emit(result)


class BenchmarkThread(QThread):
    progress_changed = Signal(int, str)
    benchmark_succeeded = Signal(object)
    benchmark_failed = Signal(str)
    benchmark_cancelled = Signal()

    def __init__(
        self,
        root: Path,
        slot: int,
        drive_letter: str,
        settings: BenchmarkSettings,
        include_random_4k: bool,
        parent: QWidget | None = None,
        *, device: StorageDevice,
    ) -> None:
        super().__init__(parent)
        self._root = root
        self._slot = slot
        self._drive_letter = drive_letter
        self._settings = settings
        self._include_random_4k = include_random_4k
        self._device = device
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        log_event("Benchmark worker", f"Slot {self._slot}: cancellation requested.")
        self._cancel_event.set()

    def run(self) -> None:
        with bind_operation("benchmark", slot=self._slot):
            self._benchmark()

    def _benchmark(self) -> None:
        log_event("Benchmark worker", f"Started: slot={self._slot}; target={self._device!r}; settings={self._settings!r}; random_4k={self._include_random_4k}")
        try:
            target = HostWriteTarget(self._device)
            target.revalidate()
            result = run_benchmark(
                target.root,
                self._slot,
                self._drive_letter,
                settings=self._settings,
                include_random_4k=self._include_random_4k,
                progress=self.progress_changed.emit,
                cancel_event=self._cancel_event,
                before_write=target.revalidate,
            )
        except BenchmarkCancelled as error:
            log_event("Benchmark worker", f"Slot {self._slot}: cancelled: {error}")
            self.benchmark_cancelled.emit()
        except (BenchmarkError, OSError) as error:
            log_exception("Benchmark worker", f"Slot {self._slot}: benchmark failed.", error)
            self.benchmark_failed.emit(str(error))
        except Exception as error:
            log_exception("Benchmark worker", f"Slot {self._slot}: unexpected benchmark failure.", error)
            self.benchmark_failed.emit(f"Unexpected benchmark error: {error}")
        else:
            log_event("Benchmark worker", f"Completed: {result!r}")
            self.benchmark_succeeded.emit(result)


class VhdxProbeThread(QThread):
    probe_finished = Signal(object)
    probe_failed = Signal(str)
    diagnostic = Signal(str)

    def __init__(
        self,
        device: StorageDevice,
        performance: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._device = device
        self._performance = performance
        self.operation_id = None
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        log_event("VHDX probe worker", f"Slot {self._device.slot}: cancellation requested.")
        self._cancel_event.set()

    def run(self) -> None:
        with bind_operation("vhdx.performance" if self._performance else "vhdx.probe",
                            slot=self._device.slot, operation_id=self.operation_id):
            self._run_probe()

    def _run_probe(self) -> None:
        log_event("VHDX probe worker", f"Started: performance={self._performance}; target={self._device!r}")
        try:
            result = probe_vhdx_backend(
                self._device,
                performance=self._performance,
                cancel_event=self._cancel_event,
                diagnostic_callback=self.diagnostic.emit,
            )
        except Exception as error:
            log_exception("VHDX probe worker", "Unexpected VHDX probe failure.", error)
            self.probe_failed.emit(f"Unexpected VHDX probe error: {error}")
        else:
            log_event("VHDX probe worker", f"Completed: {result!r}")
            self.probe_finished.emit(result)


@dataclass(slots=True)
class _BenchmarkBatchState:
    devices: tuple[StorageDevice, ...]
    runs: int
    include_random_4k: bool
    device_index: int = 0
    run_index: int = 0
    current_results: list[BenchmarkResult] = field(default_factory=list)
    completed: dict[int, BenchmarkResult] = field(default_factory=dict)
    failures: dict[int, str] = field(default_factory=dict)
    cancelled: bool = False
    stop_reason: str = ""


@dataclass(slots=True)
class _VhdxBatchState:
    devices: tuple[StorageDevice, ...]
    performance: bool
    runs: int
    device_index: int = 0
    run_index: int = 0
    current_results: list[VhdxBenchmarkComparison] = field(default_factory=list)
    completed: dict[int, tuple[int, VhdxBenchmarkComparison]] = field(
        default_factory=dict
    )
    probe_results: dict[int, VhdxProbeResult] = field(default_factory=dict)
    failures: dict[int, str] = field(default_factory=dict)
    cancelled: bool = False
    stop_reason: str = ""


class MainWindow(QMainWindow):
    DEPLOYMENT_LOCK_REASON = (
        "Locked to protect existing deployment members. Use Storage Spaces deployment "
        "for inspection and any separately confirmed continuation."
    )
    DEVICE_CHANGE_DEBOUNCE_MS = 500
    RECONCILIATION_INTERVAL_MS = 30_000

    def __init__(self) -> None:
        super().__init__()
        self._scan_thread: DeviceScanThread | None = None
        self._scan_background = False
        self._inventory_epoch = 0
        self._last_poll_inventory = None
        self._slot_configuration_error = ""
        self._last_production_observation = None
        self._benchmark_thread: BenchmarkThread | None = None
        self._vhdx_thread: VhdxProbeThread | None = None
        self._together_thread: VhdxTogetherThread | None = None
        self._host_thread: HostPreparationThread | None = None
        self._production_thread = None
        self._array_recovery_action = None
        self._array_refresh_pending = False
        self._array_refresh_outcome = None
        self._cleanup_thread = None
        self._cleanup_recheck_outcome = None
        self._cleanup_ui_reason = ""
        self._connection_thread = None
        self._connection_review_active = False
        self._active_probe_receipt = None
        self._active_together_receipts = None
        self._production_review_active = False
        self._pending_production_review = None
        self._production_scan_pending = False
        self._host_review_active = False
        self._host_validation_at = None
        self._identity_diagnostic_signatures = {}
        self._health_diagnostic_signatures = {}
        self._together_cleanup_blocker = ""
        self._benchmark_batch: _BenchmarkBatchState | None = None
        self._vhdx_batch: _VhdxBatchState | None = None
        self._closing = False
        self._operation_feedback = OperationFeedback(self)
        self._rescan_requested = False
        self._native_filter_installed = False
        self._inventory_received = False
        self._connected_devices: list[StorageDevice] = []
        self._slot_store = SlotStore()
        self._preparation_service = HostPreparationService(
            self._slot_store, PreparationStore(self._slot_store.path.parent / "host_preparation.json"),
        )
        self._probe_cleanup_gate = ProbeCleanupGate(self._preparation_service.store)
        self._benchmark_store = BenchmarkStore()
        self._raid10_plan_store = Raid10PlanStore()
        self._saved_raid10_plan: SavedRaid10Plan | None = None
        self._benchmark_settings = BenchmarkSettings()
        self._benchmark_results: dict[int, BenchmarkResult] = {}
        self._benchmark_buttons: list[QPushButton] = []
        self._raid10_workspace: Raid10PlannerDialog | None = None
        self._last_inventory_signature: tuple | None = None
        self._last_readiness_text: str | None = None
        windows_backend = WindowsStorageSpacesBackend()
        self._vhdx_backend = VhdxStorageSpacesBackend()
        self._production_service = ProductionVhdxService(
            self._preparation_service, self._vhdx_backend, lambda: self._saved_raid10_plan,
            ProductionManifest(self._slot_store.path.parent / "production_vhdx.json"),
            detector=lambda: self._preparation_service.detector(),
        )
        self._deployment_service = StorageDeploymentService(
            self._production_service, plan_store=self._raid10_plan_store,
        )
        self._pending_deployment_review = None
        self._raid_backends = {
            windows_backend.name: windows_backend,
            self._vhdx_backend.name: self._vhdx_backend,
        }
        self._raid_backend = windows_backend
        self._selected_backend_name = (
            self._vhdx_backend.name if self._deployment_service.store.path.exists()
            else windows_backend.name
        )

        self.setWindowTitle(f"USB Array Manager {__version__} — controlled deployment")
        self.setMinimumSize(1_050, 650)
        self.resize(1_350, 780)

        self._overview_tab = OverviewTab()
        self._benchmarks_tab = BenchmarksTab()
        self._backend_tab = BackendDeploymentTab()
        self._logs_tab = LogsTab()
        self._model = self._overview_tab.model
        self._table = self._overview_tab.table
        self._benchmark_model = self._benchmarks_tab.model
        self._benchmark_table = self._benchmarks_tab.table
        self._status = self._overview_tab.status
        self._progress = self._benchmarks_tab.progress
        self._cancel_benchmark_button = self._benchmarks_tab.cancel_button
        self._refresh_button = self._overview_tab.refresh_button
        self._assign_slot_button = self._overview_tab.assign_button

        self._backend_tab.backend_changed.connect(self._backend_selection_changed)
        self._backend_tab.probe_requested.connect(self._start_vhdx_probe)
        self._backend_tab.probe_all_requested.connect(
            lambda: self._start_vhdx_batch(performance=False, runs=1)
        )
        self._backend_tab.together_requested.connect(self._start_vhdx_together)
        self._backend_tab.cleanup_recheck_requested.connect(self._recheck_probe_cleanup)
        self._backend_tab.host_preparation.prepare_requested.connect(self._start_host_preparation)
        self._backend_tab.host_preparation.recheck_requested.connect(self._recheck_host)
        self._backend_tab.host_preparation.identity_requested.connect(self._record_host_identity)
        self._backend_tab.host_preparation.connection_requested.connect(self._review_host_connection)
        self._backend_tab.host_preparation.validation_requested.connect(self._start_host_validation)
        self._backend_tab.production_vhdx.review_requested.connect(self._review_production_creation)
        self._backend_tab.production_vhdx.new_set_requested.connect(self._review_new_production_set)
        self._backend_tab.production_vhdx.resume_requested.connect(self._review_production_resume)
        self._backend_tab.production_vhdx.inspect_requested.connect(self._inspect_production_files)
        self._backend_tab.production_vhdx.verify_requested.connect(self._review_production_verification)
        self._backend_tab.storage_deployment.review_requested.connect(self._review_storage_deployment)
        self._backend_tab.storage_deployment.inspect_requested.connect(self._inspect_storage_deployment)
        self._backend_tab.storage_deployment.continue_requested.connect(self._review_deployment_continuation)
        self._backend_tab.storage_deployment.revision_requested.connect(self._review_deployment_revision)
        self._backend_tab.storage_deployment.finalization_requested.connect(self._review_storage_finalization)
        from usb_array_manager.services.array_recovery import ArrayRecoveryService
        self._array_recovery_service = ArrayRecoveryService(self._deployment_service)
        from usb_array_manager.services.storage_mode_change import StorageModeChangeService
        self._mode_change_service = StorageModeChangeService(self._deployment_service, recovery=self._array_recovery_service)
        self._pending_mode_change_review = None
        self._backend_tab.storage_deployment.mode_change_requested.connect(self._review_mode_change)
        self._backend_tab.storage_deployment.mode_reconcile_requested.connect(self._review_mode_reconcile)
        self._backend_tab.array_recovery.inspect_requested.connect(lambda: self._start_array_recovery('inspect'))
        self._backend_tab.array_recovery.review_requested.connect(lambda: self._start_array_recovery('review'))
        self._backend_tab.array_recovery.disconnect_requested.connect(lambda: self._start_array_recovery('disconnect'))
        self._backend_tab.array_recovery.continue_requested.connect(lambda: self._start_array_recovery('continue_review'))
        self._backend_tab.array_recovery.access_requested.connect(lambda: self._start_array_recovery('access_review'))
        self._backend_tab.array_recovery.reconciliation_requested.connect(lambda: self._start_array_recovery('reconcile_review'))
        self._backend_tab.array_recovery.log_review_requested.connect(lambda: self._start_array_recovery('log_review'))
        self._backend_tab.storage_deployment.reattach_requested.connect(self._review_deployment_reattachment)
        self._backend_tab.storage_deployment.attachment_resume_requested.connect(self._review_deployment_attachment_resume)
        self._backend_tab.storage_deployment.log_recovery_requested.connect(self._review_deployment_log_recovery)
        self._backend_tab.open_deployment_requested.connect(self._open_storage_deployment)
        self._backend_tab.performance_requested.connect(
            lambda slot: self._start_vhdx_probe(slot, performance=True)
        )
        self._backend_tab.performance_all_requested.connect(
            lambda runs: self._start_vhdx_batch(performance=True, runs=runs)
        )
        self._backend_tab.batch_cancel_button.clicked.connect(self._cancel_vhdx_batch)
        self._benchmarks_tab.benchmark_all_requested.connect(
            self._start_benchmark_batch
        )

        self._cancel_benchmark_button.clicked.connect(self._cancel_benchmark)
        self._refresh_button.clicked.connect(self.refresh_devices)
        self._assign_slot_button.clicked.connect(self._assign_selected_slot)
        self._table.selectionModel().selectionChanged.connect(
            self._update_slot_button
        )

        try:
            self._benchmark_results = self._benchmark_store.load_all()
        except BenchmarkStoreError as error:
            self._status.setStyleSheet("color: #b00020;")
            self._status.setText("Saved benchmark results could not be loaded.")
            self._status.setToolTip(str(error))
            self._log("Benchmark results", str(error))
        self._model.set_benchmark_results(self._benchmark_results)
        self._benchmark_model.set_benchmark_results(self._benchmark_results)

        try:
            self._saved_raid10_plan = self._raid10_plan_store.load()
        except Raid10PlanStoreError as error:
            self._status.setStyleSheet("color: #b00020;")
            self._status.setText("Saved RAID10 plan could not be loaded.")
            self._status.setToolTip(str(error))
            self._log("Saved plan", str(error))

        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        self._tabs.addTab(self._overview_tab, "Overview")
        self._tabs.addTab(self._benchmarks_tab, "Benchmarks")
        self._tabs.addTab(self._backend_tab, "Backend / Deployment")
        self._tabs.addTab(self._logs_tab, "Logs / Details")
        self.setCentralWidget(self._tabs)
        for tabs in self.findChildren(QTabWidget):
            tabs.currentChanged.connect(lambda index, tabs=tabs: log_event("Navigation", tabs.tabText(index)))
        self._update_cleanup_ui()
        self._rebuild_raid_workspace(preserve_state=False)
        if self._saved_raid10_plan is not None:
            self._log(
                "Saved plan",
                f"Loaded {len(self._saved_raid10_plan.pairs)} mirror pair(s) from "
                f"{self._raid10_plan_store.path}.",
            )

        self._device_change_timer = QTimer(self)
        self._device_change_timer.setSingleShot(True)
        self._device_change_timer.setInterval(self.DEVICE_CHANGE_DEBOUNCE_MS)
        self._device_change_timer.timeout.connect(self._poll_inventory)

        self._reconciliation_timer = QTimer(self)
        self._reconciliation_timer.setInterval(self.RECONCILIATION_INTERVAL_MS)
        self._reconciliation_timer.timeout.connect(self._poll_inventory)
        self._reconciliation_timer.start()

        self._device_event_filter = WindowsDeviceEventFilter(
            self._device_change_detected
        )
        application = QApplication.instance()
        if application is not None:
            application.installNativeEventFilter(self._device_event_filter)
            self._native_filter_installed = True

        QTimer.singleShot(0, self.refresh_devices)

    def _poll_inventory(self):
        self.refresh_devices(background=True)

    def _inventory_blocks_actions(self):
        return self._scan_thread is not None and not self._scan_background

    def refresh_devices(self, checked=False, *, background=False) -> None:
        if self._closing:
            return
        if self._storage_job_active():
            self._rescan_requested = True
            return
        if self._scan_thread is not None:
            if not background:
                self._rescan_requested = True
            return

        self._rescan_requested = False
        self._scan_background = background
        if not background:
            self._status.setStyleSheet("")
            self._status.setText("Scanning Windows device inventory…")
            self._refresh_button.setEnabled(False)

        self._scan_thread = DeviceScanThread(self)
        epoch = self._inventory_epoch
        service = self._production_service
        previous = self._last_production_observation
        self._scan_thread.production_observer = lambda: (
            None if self._deployment_service.store.path.exists()
            else observe_production_files(service.manifest, service.runner_factory, previous=previous)
        )
        self._scan_thread.scan_succeeded.connect(lambda result: self._inventory_scan_completed(result, epoch, background))
        self._scan_thread.scan_failed.connect(lambda message: self._inventory_scan_failed(message, epoch, background))
        self._scan_thread.finished.connect(self._scan_finished)
        if not background:
            self._backend_tab.host_preparation.set_scanning(True)
            self._backend_tab.storage_deployment.set_busy(True)
            self._backend_tab.array_recovery.set_busy(True)
            self._backend_tab.array_recovery.set_activity('Checking Windows device inventory. Recovery actions will be available when this finishes.')
            self._backend_tab.production_vhdx.set_busy(self._storage_job_active(), scanning=True)
        self._scan_thread.start()

    def _inventory_scan_failed(self, message, epoch, background):
        if epoch != self._inventory_epoch or self._storage_job_active():
            self._rescan_requested = True
            return
        if background:
            if self._slot_configuration_error:
                self._show_slot_configuration_error()
                self._status.setToolTip(self._slot_configuration_error + "\nInventory check failed: " + message)
            else:
                self._status.setText("Inventory check failed; keeping the last complete snapshot. " + message)
        else:
            self._show_error(message)

    def _inventory_scan_completed(self, result, epoch, background):
        if epoch != self._inventory_epoch or self._storage_job_active():
            self._rescan_requested = True
            return  # Never reconcile a result collected across an operation boundary.
        devices = list(result.devices) if isinstance(result, InventorySnapshot) else result
        self._show_devices(devices, background=background)
        if isinstance(result, InventorySnapshot) and result.production is not None:
            self._reconcile_polled_production(result.production)

    def _reconcile_polled_production(self, observation):
        if observation == self._last_production_observation:
            return
        previous = self._last_production_observation
        self._last_production_observation = observation
        service = self._production_service
        page = self._backend_tab.production_vhdx
        data = observation.get('manifest')
        reasons = [v['reason'] for v in observation.get('observations', {}).values() if v.get('reason')]
        if previous and data and data == previous.get('manifest') and observation.get('stamps') != previous.get('stamps'):
            changed = [slot for slot, stamp in observation.get('stamps', {}).items() if stamp != previous.get('stamps', {}).get(slot)]
            if changed:
                reasons.append('Production file size/write timestamp changed for slot(s) ' + ', '.join(changed) + '; fresh explicit verification required.')
        if observation.get('error') or reasons or (data is None and page.snapshot.get('generation')):
            service.verified_generation = None
            reason = observation.get('error') or '; '.join(reasons) or 'Production manifest is no longer present.'
            snapshot = service.snapshot(data, observations=observation.get('observations'), message=reason) if data else dict(page.snapshot, inspection_complete=False, file_observations=None)
            page.set_snapshot(dict(snapshot, state='NEEDS REVIEW', verified=0, resume_available=False,
                verification_available=False, message=reason))
            page.progress.setText('Production evidence changed: ' + reason)
            self._log('Production inventory change', reason)
        elif data and not self._production_scan_pending:
            def file_decisions(values):
                return {slot: (value.get('owned'), value.get('detached'), value.get('reason'))
                        for slot, value in (values or {}).items()}
            if (data == page.snapshot.get('manifest') and page.snapshot.get('inspection_complete')
                and file_decisions(observation['observations']) == file_decisions(page.snapshot.get('file_observations'))):
                return
            # An external manifest/file change needs the existing full host/ownership
            # reconciler. A lightweight poll never establishes new production proof.
            service.verified_generation = None
            self._production_scan_pending = True
            page.set_snapshot(dict(page.snapshot, state='STALE', verified=0, verification_available=False,
                resume_available=False, message='Production manifest/file evidence changed; read-only reconciliation pending.'))

    def _show_devices(self, devices: list[StorageDevice], *, background=False) -> None:
        key = inventory_key(devices)
        if background and key == self._last_poll_inventory:
            if self._slot_configuration_error:
                self._show_slot_configuration_error()
            else:
                self._status.setText('Last inventory check: ' + QDateTime.currentDateTime().toString('HH:mm:ss'))
            return
        selections = []
        for table, model in ((self._table, self._model), (self._benchmark_table, self._benchmark_model)):
            rows = table.selectionModel().selectedRows()
            selected = model.device_at(rows[0].row()) if rows else None
            selections.append((table, model, selected.slot if selected else None))
        from PySide6.QtWidgets import QAbstractScrollArea
        scrolls = [(area, area.verticalScrollBar().value(), area.horizontalScrollBar().value())
                   for area in self.findChildren(QAbstractScrollArea)]
        self.setUpdatesEnabled(False)
        try:
            self._apply_inventory(devices, background=background)
            self._last_poll_inventory = key
            for table, model, slot in selections:
                if slot is not None:
                    for row, device in enumerate(model.devices()):
                        if device.slot == slot:
                            table.selectRow(row)
                            break
            for area, vertical, horizontal in scrolls:
                try:
                    area.verticalScrollBar().setValue(vertical)
                    area.horizontalScrollBar().setValue(horizontal)
                except RuntimeError:
                    pass  # A material topology change may replace a planner page.
        finally:
            self.setUpdatesEnabled(True)

    def _apply_inventory(self, devices, *, background=False):
        changes = []
        for previous in self._model.devices():
            if previous.slot is None:
                continue
            candidates = [current for current in devices if physical_matches(previous, current)]
            if not previous.is_connected:
                if candidates:
                    changes.append(f'Slot {previous.slot}: USB member reconnected; fresh proofs required')
                continue
            if len(candidates) != 1 or safety_key(previous) != safety_key(candidates[0]):
                detail = 'removed or physical identity became ambiguous' if len(candidates) != 1 else describe_safety_change(previous, candidates[0])
                changes.append(f'Slot {previous.slot}: {detail}')
        if changes:
            self._vhdx_backend.record_together(None)
            self._host_validation_at = None
            self._log('Inventory safety change', '; '.join(changes))
        self._connected_devices = devices
        self._inventory_received = True
        self._production_scan_pending = self._production_service.manifest.path.exists() and (not background or bool(changes))
        try:
            displayed_devices = self._slot_store.reconcile(devices)
        except SlotStoreError as error:
            # A rejected reservation must not leave cached slot actions or
            # production proof active, even if the input carries old slot labels.
            unassigned = [replace(device, slot=None) for device in devices]
            self._model.set_devices(unassigned)
            self._benchmark_model.set_devices(unassigned)
            self._backend_tab.set_devices(unassigned)
            self._install_benchmark_buttons()
            self._refresh_backend_assessments(set(range(1, SLOT_COUNT + 1)))
            self._slot_configuration_error = str(error)
            self._show_slot_configuration_error()
            self._log("Slot reconciliation", str(error))
            return

        self._slot_configuration_error = ""
        self._assign_slot_button.setText("Assign/change slot…")
        self._status.setStyleSheet("")
        self._status.setToolTip("")
        self._model.set_devices(displayed_devices)
        self._benchmark_model.set_devices(displayed_devices)
        self._backend_tab.set_devices(displayed_devices)
        self._install_benchmark_buttons()
        updated_at = QDateTime.currentDateTime().toString("HH:mm:ss")
        disconnected_count = sum(
            not device.is_connected for device in displayed_devices
        )
        disconnected_text = (
            f", {disconnected_count} reserved slot(s) disconnected"
            if disconnected_count
            else ""
        )
        self._status.setText(
            f"{len(devices)} connected USB storage device(s){disconnected_text} "
            f"— updated {updated_at}"
        )
        if background:
            self._status.setText('Last inventory check: ' + updated_at + (' — ' + '; '.join(changes) if changes else ''))
        signature = _inventory_signature(displayed_devices)
        if signature != self._last_inventory_signature:
            self._log(
                "Inventory",
                f"Reconciled {len(devices)} connected device(s); "
                f"{disconnected_count} reserved slot(s) disconnected.",
            )
            self._last_inventory_signature = signature
            if not background or changes:
                self._rebuild_raid_workspace()
            else:
                self._refresh_backend_assessments(self._slot_store.ambiguous_slots(devices))
        else:
            # Free space is intentionally outside the validation fingerprint,
            # but restored/user data must still refresh production readiness.
            try:
                ambiguous = self._slot_store.ambiguous_slots(devices)
            except SlotStoreError:
                ambiguous = set(range(1, 5))
            self._refresh_backend_assessments(ambiguous)

    def _show_slot_configuration_error(self) -> None:
        self._assign_slot_button.setText("Review drive connections…")
        self._status.setStyleSheet("color: #b00020;")
        self._status.setText(
            "Slot assignments blocked — select a drive and review its connection. See Logs / Details."
        )
        self._status.setToolTip(self._slot_configuration_error)

    def _show_error(self, message: str) -> None:
        self._status.setStyleSheet("color: #b00020;")
        self._status.setText("Device scan failed. Hover here for details.")
        self._status.setToolTip(message)
        self._log("Device scan error", message)

    def _device_change_detected(self) -> None:
        if self._closing:
            return

        change_already_pending = self._device_change_timer.isActive()
        self._rescan_requested = True
        if not change_already_pending:
            self._log(
                "USB hardware",
                "Insertion, removal, or device-tree change detected.",
            )
        self._device_change_timer.start()

    def _update_slot_button(self) -> None:
        self._assign_slot_button.setEnabled(
            not self._storage_job_active()
            and bool(self._table.selectionModel().selectedRows())
        )

    def _assign_selected_slot(self) -> None:
        if self._storage_job_active() or self._inventory_blocks_actions() or self._closing:
            return
        selected_rows = self._table.selectionModel().selectedRows()
        if not selected_rows:
            return

        device = self._model.device_at(selected_rows[0].row())
        if device is None:
            return

        if self._slot_configuration_error:
            self._review_slot_connections()
            return

        try:
            reserved_slots = self._slot_store.reserved_slots()
        except SlotStoreError as error:
            QMessageBox.warning(self, "Slot configuration error", str(error))
            return

        choices = ["Unassigned"]
        choices.extend(
            f"Slot {slot}"
            for slot in range(1, SLOT_COUNT + 1)
            if slot == device.slot or slot not in reserved_slots
        )
        if len(choices) == 1:
            QMessageBox.information(
                self,
                "All logical slots are reserved",
                "Slots 1–4 are already reserved for saved members. Disconnected members "
                "keep their numbers. Select the original member's row to review or change "
                "its assignment; an unassigned drive cannot take over a reserved number.\n\n"
                f"Saved reservations: {self._slot_store.path}",
            )
            return
        current_choice = (
            f"Slot {device.slot}" if device.slot is not None else "Unassigned"
        )
        selected_choice, accepted = QInputDialog.getItem(
            self,
            "Assign logical slot",
            f"Choose a slot for {device.model or 'this USB device'}:",
            choices,
            choices.index(current_choice),
            False,
        )
        if not accepted:
            return

        selected_slot = (
            None
            if selected_choice == "Unassigned"
            else int(selected_choice.removeprefix("Slot "))
        )
        if selected_slot == device.slot:
            return

        try:
            self._slot_store.assign(device, selected_slot)
            displayed_devices = self._slot_store.reconcile(
                self._connected_devices
            )
        except SlotConflictError as error:
            QMessageBox.warning(self, "Slot already reserved", str(error))
            self._log("Slot assignment", str(error))
            return
        except SlotStoreError as error:
            QMessageBox.warning(self, "Slot configuration error", str(error))
            self._log("Slot assignment", str(error))
            return

        changed_slots = tuple(
            slot for slot in (device.slot, selected_slot) if slot is not None
        )
        try:
            self._benchmark_store.remove_slots(*changed_slots)
            self._benchmark_results = self._benchmark_store.load_all()
        except BenchmarkStoreError as error:
            QMessageBox.warning(self, "Benchmark results error", str(error))
        self._set_benchmark_results_on_models()

        self._model.set_devices(displayed_devices)
        self._benchmark_model.set_devices(displayed_devices)
        self._install_benchmark_buttons()
        assignment = (
            f"Slot {selected_slot}" if selected_slot is not None else "Unassigned"
        )
        self._status.setStyleSheet("")
        self._status.setText(
            f"Saved as {assignment} — {self._slot_store.path}"
        )
        self._log(
            "Slot assignment",
            f"{device.model or 'USB device'} changed from "
            f"{f'Slot {device.slot}' if device.slot is not None else 'Unassigned'} "
            f"to {assignment}; affected benchmark results were invalidated.",
        )
        self._last_inventory_signature = _inventory_signature(displayed_devices)
        self._rebuild_raid_workspace()

    def _review_slot_connections(self) -> None:
        if self._storage_job_active() or self._inventory_blocks_actions() or self._closing:
            return
        try:
            review = self._slot_store.review_connections(self._connected_devices)
        except SlotStoreError as error:
            QMessageBox.warning(
                self, "Slot assignments blocked",
                "Existing slot numbers remain reserved.\n\n"
                + self._slot_configuration_error + "\n\n" + str(error),
            )
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Review drive connections")
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setText("Remember these connections for the same physical USB drives?")
        dialog.setInformativeText(
            "USB device ID, PnP ID and serial agree uniquely with the saved members. "
            "Windows Container ID has changed. Confirm only if these are the same drives.\n\n"
            + "\n".join(f"Slot {slot}: {device.model}; serial {device.serial_number}"
                        for slot, device in review.candidates)
            + "\n\nOnly slot recognition will be updated. Original preparation and production "
            "approvals remain unchanged and may require review. No USB files are written, "
            "formatted, attached, detached or deleted."
        )
        dialog.setDetailedText("\n\n".join(
            f"Slot {slot}\nSaved Container ID: {review.assignments[slot]['identity'].get('container_id')}"
            f"\nCurrent Container ID: {device.container_id}\nUSB ID: {device.usb_device_id}"
            f"\nPnP ID: {device.pnp_device_id}"
            for slot, device in review.candidates
        ))
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        self._connection_review_active = True
        self._set_storage_controls_busy(True)
        try:
            accepted = dialog.exec() == QMessageBox.StandardButton.Yes
        finally:
            self._connection_review_active = False
            dialog.deleteLater()
        if not accepted or self._closing:
            self._set_storage_controls_busy(False)
            if self._closing:
                QTimer.singleShot(0, self.close)
            return

        store = self._slot_store
        detector = self._preparation_service.detector

        def commit(_log):
            # Fresh read-only inventory AFTER the user confirmation. CAS commits
            # only the exact state revision presented by the review.
            devices = list(detector())
            slots = store.approve_connections(review, devices)
            return slots, devices

        self._connection_thread = ProductionWorker("slot-connection-review", commit, self)
        self._connection_thread.completed.connect(self._slot_connections_recorded)
        self._connection_thread.failed.connect(self._slot_connections_failed)
        self._connection_thread.finished.connect(self._slot_connections_finished)
        try:
            self._connection_thread.start()
        except Exception as error:
            self._slot_connections_failed(str(error))
            self._slot_connections_finished()

    def _slot_connections_recorded(self, result) -> None:
        slots, devices = result
        # Revoke successful session authorizations, but retain failed cleanup
        # receipts and every durable safety block unchanged.
        for slot in slots:
            previous = self._vhdx_backend.probe_for_slot(slot)
            if previous is not None and previous.status == SUPPORTED:
                self._vhdx_backend.record_probe(replace(
                    previous, status=UNKNOWN,
                    explanation="Connection reviewed; fresh capability validation required.",
                ))
        self._backend_tab.invalidate_connection_proofs(slots)
        self._vhdx_backend.record_together(None)
        self._host_validation_at = None
        self._last_poll_inventory = None
        self._show_devices(devices)
        self._log("Drive connection review", "Explicitly approved logical-slot profiles for "
                  + ", ".join(f"Slot {slot}" for slot in slots)
                  + "; original safety evidence retained. No USB write operation performed.")

    def _slot_connections_failed(self, message) -> None:
        self._log("Drive connection review blocked", message)
        QMessageBox.warning(self, "Connection review not saved", message)

    def _slot_connections_finished(self) -> None:
        thread, self._connection_thread = self._connection_thread, None
        if thread is not None:
            thread.deleteLater()
        self._set_storage_controls_busy(False)
        if self._closing:
            QTimer.singleShot(0, self.close)

    def _install_benchmark_buttons(self) -> None:
        self._benchmark_buttons.clear()
        action_column = self._benchmark_model.benchmark_action_column()
        benchmark_running = self._storage_job_active() or self._deployment_service.store.path.exists()
        for row in range(self._benchmark_model.rowCount()):
            device = self._benchmark_model.device_at(row)
            if (
                device is None
                or not device.is_connected
                or device.slot is None
            ):
                self._benchmark_table.setIndexWidget(self._benchmark_model.index(row, action_column), None)
                continue
            label = (
                f"Benchmark Slot {device.slot}"
                if device.drive_letters
                else "No drive letter"
            )
            index = self._benchmark_model.index(row, action_column)
            button = self._benchmark_table.indexWidget(index)
            if button is None:
                button = QPushButton(label)
                button.clicked.connect(lambda _checked=False, source=button: self._start_benchmark(source.property('target')))
                self._benchmark_table.setIndexWidget(index, button)
            button.setProperty('target', device)
            button.setText(label)
            button.setEnabled(bool(device.drive_letters) and not benchmark_running)
            if not device.drive_letters:
                button.setToolTip(
                    "A mounted filesystem and drive letter are required for a safe benchmark."
                )
            self._benchmark_buttons.append(button)

    def _storage_job_active(self) -> bool:
        return (
            self._host_thread is not None
            or self._host_review_active
            or self._production_thread is not None
            or self._cleanup_thread is not None
            or self._connection_thread is not None
            or self._connection_review_active
            or self._production_review_active
            or
            self._benchmark_thread is not None
            or self._vhdx_thread is not None
            or self._together_thread is not None
            or self._benchmark_batch is not None
            or self._vhdx_batch is not None
        )

    def _set_storage_controls_busy(self, busy: bool) -> None:
        if busy:
            self._inventory_epoch += 1
        legacy_busy = busy or self._deployment_service.store.path.exists()
        self._benchmarks_tab.set_operation_running(legacy_busy)
        self._backend_tab.set_probe_running(legacy_busy, backend_busy=busy)
        if self._deployment_service.store.path.exists():
            self._backend_tab.host_preparation.set_deployment_lock(self.DEPLOYMENT_LOCK_REASON)
            self._backend_tab.production_vhdx.set_deployment_lock(self.DEPLOYMENT_LOCK_REASON)
        self._backend_tab.host_preparation.set_busy(busy)
        self._backend_tab.production_vhdx.set_busy(busy, scanning=self._inventory_blocks_actions())
        self._backend_tab.storage_deployment.set_busy(busy or self._inventory_blocks_actions())
        self._backend_tab.array_recovery.set_busy(busy or self._inventory_blocks_actions())
        self._refresh_button.setEnabled(not busy and self._scan_thread is None)
        self._assign_slot_button.setEnabled(False)
        if self._raid10_workspace is not None:
            self._raid10_workspace.planner_page.setEnabled(not busy)
        self._install_benchmark_buttons()
        if not busy:
            self._update_slot_button()
            if self._rescan_requested and not self._storage_job_active():
                QTimer.singleShot(0, self._poll_inventory)

    def _open_raid10_planner(self) -> None:
        if self._raid10_workspace is not None:
            self._tabs.setCurrentWidget(self._raid10_workspace.planner_page)

    def _rebuild_raid_workspace(self, *, preserve_state: bool = True) -> None:
        current_widget = self._tabs.currentWidget()
        old_workspace = self._raid10_workspace
        pairs = (
            old_workspace.current_pairs()
            if preserve_state and old_workspace is not None
            else None
        )
        failed_slots = (
            old_workspace.simulated_failed_slots()
            if preserve_state and old_workspace is not None
            else frozenset()
        )
        was_planner = (
            old_workspace is not None
            and current_widget is old_workspace.planner_page
        )
        was_failure = (
            old_workspace is not None
            and current_widget is old_workspace.failure_page
        )
        if old_workspace is not None:
            for page in (old_workspace.planner_page, old_workspace.failure_page):
                index = self._tabs.indexOf(page)
                if index >= 0:
                    self._tabs.removeTab(index)
            old_workspace.deleteLater()

        try:
            ambiguous_slots = self._slot_store.ambiguous_slots(
                self._connected_devices
            )
        except SlotStoreError as error:
            ambiguous_slots = set()
            self._log("Slot reconciliation", str(error))

        workspace = Raid10PlannerDialog(
            self._model.devices(),
            self._benchmark_results,
            self,
            plan_store=self._raid10_plan_store,
            saved_plan=self._saved_raid10_plan,
            ambiguous_slots=ambiguous_slots,
            embedded=True,
            initial_pairs=pairs,
            initial_failed_slots=failed_slots,
        )
        workspace.plan_saved.connect(self._raid_plan_saved)
        workspace.diagnostic.connect(self._log)
        self._raid10_workspace = workspace
        workspace.planner_page.setEnabled(not self._storage_job_active())
        planner_index = self._tabs.indexOf(self._backend_tab)
        self._tabs.insertTab(planner_index, workspace.planner_page, "RAID10 Planner")
        self._tabs.insertTab(planner_index + 1, workspace.failure_page, "Failure Simulator")
        self._refresh_backend_assessments(ambiguous_slots)
        if was_planner:
            self._tabs.setCurrentWidget(workspace.planner_page)
        elif was_failure:
            self._tabs.setCurrentWidget(workspace.failure_page)

        readiness_text = workspace._readiness_status.text()
        inventory_is_available = self._last_inventory_signature is not None
        if (
            readiness_text != self._last_readiness_text
            and (inventory_is_available or self._saved_raid10_plan is None)
        ):
            self._log("Plan validation", readiness_text)
            self._last_readiness_text = readiness_text

    def _raid_plan_saved(self, plan: SavedRaid10Plan) -> None:
        self._saved_raid10_plan = plan
        self._last_readiness_text = None
        try:
            ambiguous_slots = self._slot_store.ambiguous_slots(
                self._connected_devices
            )
        except SlotStoreError as error:
            ambiguous_slots = set()
            self._log("Slot reconciliation", str(error))
        assessments = self._refresh_backend_assessments(ambiguous_slots)
        assessment = assessments[self._selected_backend_name]
        self._log(
            "Backend capability",
            f"{assessment.backend_name}: {assessment.status}. {assessment.explanation}",
        )

    def _refresh_backend_assessments(
        self,
        ambiguous_slots: set[int] | frozenset[int],
    ) -> dict[str, BackendAssessment]:
        assessments = {
            name: backend.assess(
                self._saved_raid10_plan,
                self._model.devices(),
                ambiguous_slots=ambiguous_slots,
            )
            for name, backend in self._raid_backends.items()
        }
        self._backend_tab.set_assessments(
            assessments,
            self._selected_backend_name,
        )
        self._refresh_host_preparation()
        return assessments

    def _refresh_host_preparation(self) -> None:
        if self._deployment_service.store.path.exists():
            self._refresh_recorded_deployment()
            return
        production_page = self._backend_tab.production_vhdx
        if self._production_service.manifest.path.exists() and production_page.snapshot["state"] == "NOT CREATED":
            production_page.set_snapshot(dict(state="NEEDS REVIEW", created=0, verified=0, detached=0,
                message="Production manifest found; read-only host/file inspection pending. No automatic attachment."))
        if not self._inventory_received:
            return  # Only a completed scan can establish that a reserved device is missing.
        page = self._backend_tab.host_preparation
        devices = self._connected_devices
        rows = {}
        diagnostics = {}
        health_diagnostics = {}
        recordable = set()
        connection_slots = set()
        for slot in range(1, 5):
            status, detail = self._preparation_service.status(slot, devices)
            displayed = [item for item in self._model.devices() if item.slot == slot]
            rows[slot] = (displayed[0] if len(displayed) == 1 else None, status, detail)
            try:
                proof = self._preparation_service.identity_reconciliation(slot, devices)
                description = proof.describe() + "\n\n" + self._preparation_service.exclusion_diagnostic(proof)
                health_description = (describe_health(replace(proof.target, slot=slot), status, detail) if proof.target else
                                      f"Slot {slot}: health evidence cannot be bound to a PROVEN physical member; preparation BLOCKED.")
                if proof.result == "PROVEN MATCH" and proof.legacy:
                    recordable.add(slot)
            except Exception as error:
                description = f"Slot {slot} identity reconciliation unavailable: {error}; preparation BLOCKED."
                health_description = f"Slot {slot}: no proven current health association: {error}. Preparation BLOCKED."
            diagnostics[slot] = description
            if status == "BLOCKED":
                try:
                    self._preparation_service.review_connection(slot, devices)
                    connection_slots.add(slot)
                    diagnostics[slot] += "\n\nAn approved NTFS connection can be reviewed using 'Review NTFS host connection'. No identity is changed by this scan."
                except Exception as error:
                    diagnostics[slot] += f"\n\nNTFS connection review unavailable: {error}"
            if self._identity_diagnostic_signatures.get(slot) != description:
                self._log("Host identity reconciliation", description)
                self._identity_diagnostic_signatures[slot] = description
            health_diagnostics[slot] = health_description
            if self._health_diagnostic_signatures.get(slot) != health_description:
                self._log("Host health provenance", health_description)
                self._health_diagnostic_signatures[slot] = health_description
        count = sum(row[1] == "PREPARED" for row in rows.values())
        plan = self._vhdx_backend.production_plan(self._saved_raid10_plan, self._model.devices())
        plan = with_preparation_readiness(plan, {slot: (status, detail) for slot, (_device, status, detail) in rows.items()})
        self._backend_tab.set_production_plan(plan)
        proven = count == 4 and any(check.name == "Four-member VHDX validation" and check.status == "READY" for check in plan.checks)
        validation = f"READY — {self._host_validation_at}" if proven and self._host_validation_at else "REVALIDATION REQUIRED"
        sizing = "Production sizing: pre-format / incomplete preparation"
        if count == 4:
            measured = [(slot, "", self._preparation_service.inspect(slot, devices, ntfs=True)) for slot in range(1, 5)]
            estimate = plan_production(self._saved_raid10_plan, measured, [], False)
            space = next(check.status for check in estimate.checks if check.name == "Free-space requirement")
            sizing = f"POST-FORMAT PRODUCTION ESTIMATE: {gib(estimate.logical_bytes)} / member (recalculated); free-space readiness: {space}"
        page.set_state(rows, f"{count}/4 PREPARED — {count}/4 valid NTFS hosts / identities revalidated\n{sizing}\nFour-member 8 GiB validation: {validation}")
        page.set_identity_diagnostics(diagnostics, recordable)
        page.set_connection_reviews(connection_slots)
        page.set_health_diagnostics(health_diagnostics)
        page.set_busy(self._storage_job_active())
        page.set_scanning(self._inventory_blocks_actions())
        self._production_service.preparation = self._preparation_service
        hosts_ready = self._production_service.observe(devices)
        eligible, reason = self._production_service.gate(devices)
        production_page.set_prerequisites(eligible, reason, hosts_ready=hosts_ready)
        if production_page.snapshot.get("verified") and not self._production_service.verified_generation:
            production_page.set_snapshot(dict(production_page.snapshot, state="STALE", verified=0,
                message="Production verification invalidated by changed host/safety evidence; explicit re-verification required."))
        production_page.set_busy(self._storage_job_active(), scanning=self._inventory_blocks_actions())
        preview = production_page.render_preview(plan.preview)
        self._backend_tab.production_readiness.commands.setPlainText(preview)
        if self._selected_backend_name == self._vhdx_backend.name:
            self._backend_tab.preview.setPlainText(preview)

    def _refresh_recorded_deployment(self):
        """Render persisted evidence and inventory without attaching or validating storage."""
        self._production_scan_pending = False
        tab = self._backend_tab
        tab.storage_deployment.continuation_blocker = ""
        busy = self._storage_job_active()
        tab.host_preparation.set_deployment_lock(self.DEPLOYMENT_LOCK_REASON)
        tab.production_vhdx.set_deployment_lock(self.DEPLOYMENT_LOCK_REASON)
        tab.production_vhdx.set_prerequisites(False, self.DEPLOYMENT_LOCK_REASON)
        tab.set_probe_running(True, backend_busy=busy)
        recorded = None
        status, stage = "RECOVERY REQUIRED", "UNTRUSTED"
        try:
            deployment_data = self._deployment_service.store.load()
            recorded = deployment_data["deployment"]
            if recorded is None:
                raise ValueError("Deployment file contains no deployment evidence.")
            stage = recorded["stage"]
            status = "RECORDED COMPLETE — live inspection required" if recorded["status"] == "COMPLETE" else "RECOVERY REQUIRED"
            tab.storage_deployment.set_result(dict(status=status, recorded=recorded, live=None))
            if tab.storage_deployment.revisionable:
                try:
                    self._deployment_service._revision_source(deployment_data)
                except Exception as error:
                    tab.storage_deployment.continuation_blocker = str(error)
                    tab.storage_deployment.set_result(dict(
                        status=status, recorded=recorded, live=None, blockers=[str(error)]))
            if tab.storage_deployment.finalizable and not tab.storage_deployment.continuation_blocker:
                try:
                    self._deployment_service._finalization_source(deployment_data)
                except Exception as error:
                    tab.storage_deployment.continuation_blocker = str(error)
                    tab.storage_deployment.set_result(dict(
                        status=status, recorded=recorded, live=None, blockers=[str(error)]))
        except Exception as error:
            log_exception("Deployment presentation", "Recorded deployment evidence is unavailable; actions remain locked.", error)
            recorded = None
            status, stage = "RECOVERY REQUIRED", "UNTRUSTED"
            tab.storage_deployment.set_result(dict(status=status, recorded=None, live=None, blockers=[str(error)]))
            tab.storage_deployment.recorded = True
            tab.storage_deployment.continuable = False
            tab.storage_deployment.continuation_blocker = str(error)
            tab.storage_deployment.summary.setText("RECOVERY REQUIRED — untrusted deployment state")
        tab.set_deployment_status(status, stage)
        rows = {}
        for slot in range(1, 5):
            current = [d for d in self._model.devices() if d.slot == slot and d.is_connected]
            device = current[0] if len(current) == 1 else None
            rows[slot] = (device, "DEPLOYMENT LOCKED", self.DEPLOYMENT_LOCK_REASON +
                          " Current inventory is displayed only; deployment review must prove identity again.")
        connected = sum(row[0] is not None for row in rows.values())
        inventory = (f"{connected}/4 hosts observed in current inventory. " if self._model.devices()
                     else "Current host inventory is not yet available. ")
        tab.host_preparation.set_state(rows,
            f"{status} — last verified stage {stage}\n{inventory}"
            "Host preparation is locked to protect deployment members.")
        tab.host_preparation.set_identity_diagnostics(
            {slot: "Current inventory is observational. Use deployment inspection/review for full identity proof."
             for slot in rows}, set())
        tab.host_preparation.set_connection_reviews(set())
        tab.host_preparation.set_health_diagnostics(
            {slot: "Inventory health is displayed in the table. Deployment review revalidates the exact host, file and pool relationships."
             for slot in rows})
        tab.host_preparation.set_busy(busy)
        tab.host_preparation.set_scanning(self._inventory_blocks_actions())
        try:
            manifest = self._production_service.manifest.load()
            if not manifest:
                raise ValueError("Production manifest is unavailable for the recorded deployment.")
            snapshot = self._production_service.snapshot(manifest, message=self.DEPLOYMENT_LOCK_REASON)
            snapshot.update(state="DEPLOYMENT " + status, verified=0, detached=0,
                            verification_available=False, resume_available=False)
        except Exception as error:
            log_exception("Deployment presentation", "Production manifest is unavailable; actions remain locked.", error)
            snapshot = dict(state="NEEDS REVIEW", records_unavailable=True, message=str(error))
            tab.storage_deployment.continuable = False
            tab.storage_deployment.continuation_blocker = str(error)
        tab.production_vhdx.set_snapshot(snapshot)
        tab.set_recorded_deployment(
            recorded, status, stage,
            blockers=(tab.storage_deployment.continuation_blocker,),
        )
        tab.production_vhdx.progress.setText(self.DEPLOYMENT_LOCK_REASON)
        tab.production_vhdx.set_busy(busy, scanning=self._inventory_blocks_actions())
        if not busy:
            if tab.storage_deployment.finalizable and not tab.storage_deployment.continuation_blocker:
                tab.storage_deployment.progress.setText(
                    "Verified mirror recorded. Review finishing setup: GPT initialization, a new partition, "
                    "NTFS format and read/write verification."
                )
            else:
                tab.storage_deployment.progress.setText(
                    f"Recorded stage {stage}. Inspect live state or review continuation; no new operation is running."
                )
        tab.storage_deployment.set_busy(busy or self._inventory_blocks_actions())

    def _start_production_worker(self, operation, function, *, notify=True):
        page = self._backend_tab.production_vhdx
        if self._storage_job_active() or self._inventory_blocks_actions() or self._closing:
            page.progress.setText("Production action not started: another operation/scan is active; concurrent request rejected.")
            return
        page.working(operation)
        def execute(log):
            result = function(log)
            if operation in {"create", "resume", "verify"}:
                return self._production_service.inspect(log)
            return result
        thread = ProductionWorker(operation, execute, self,
            status_provider=self._production_service.manifest.load if operation in {"create", "resume", "verify"} else None)
        self._production_thread = thread
        thread.progress.connect(self._production_progress)
        thread.completed.connect(self._production_completed)
        thread.failed.connect(self._production_failed)
        thread.finished.connect(self._production_finished)
        self._set_storage_controls_busy(True)
        if notify:
            title = {
                "inspect": "Production VHDX inspection",
                "verify": "Production VHDX verification",
                "create": "Production VHDX creation",
                "resume": "Production VHDX resume",
                "review": "Review production VHDX creation",
                "review_resume": "Review production VHDX resume",
                "review_new_set": "Review new production set",
            }[operation]
            self._operation_feedback.begin(title)
            self._operation_feedback.update(page.progress.text())
        try:
            thread.start()
        except Exception as error:
            self._production_thread = None
            thread.deleteLater()
            self._production_failed(str(error))
            self._operation_feedback.finish()
            self._set_storage_controls_busy(False)

    def _review_production_creation(self):
        self._start_production_worker("review", self._production_service.review)

    def _review_production_resume(self):
        self._start_production_worker("review_resume", self._production_service.review_resume)

    def _review_new_production_set(self):
        self._start_production_worker("review_new_set", self._production_service.review_new_set)

    def _inspect_production_files(self, *, notify=True):
        if self._deployment_service.store.path.exists():
            self._open_storage_deployment()
            self._inspect_storage_deployment()
            return
        self._start_production_worker("inspect", self._production_service.inspect, notify=notify)

    def _maybe_inspect_production(self):
        if self._deployment_service.store.path.exists():
            self._production_scan_pending = False
            return
        if (self._production_scan_pending and not self._storage_job_active()
            and self._scan_thread is None and not self._closing):
            self._production_scan_pending = False
            self._inspect_production_files(notify=False)

    def _open_storage_deployment(self):
        self._selected_backend_name = self._vhdx_backend.name
        self._backend_tab.backend_selector.setCurrentText(self._selected_backend_name)
        self._tabs.setCurrentWidget(self._backend_tab)
        self._backend_tab.workflow_tabs.setCurrentWidget(self._backend_tab.storage_deployment)

    def _review_storage_deployment(self):
        self._selected_backend_name = self._vhdx_backend.name
        self._backend_tab.backend_selector.setCurrentText(self._selected_backend_name)
        mode = self._backend_tab.storage_deployment.selected_mode()
        self._start_deployment_worker("review", lambda log: self._deployment_service.review(log, mode=mode))

    def _inspect_storage_deployment(self):
        self._start_deployment_worker("inspect", self._deployment_service.inspect)

    def _review_deployment_continuation(self):
        self._selected_backend_name = self._vhdx_backend.name
        self._backend_tab.backend_selector.setCurrentText(self._selected_backend_name)
        self._start_deployment_worker("continue_review", self._deployment_service.review_continuation)

    def _review_deployment_revision(self):
        self._open_storage_deployment()
        self._start_deployment_worker("revision_review", self._deployment_service.review_revision)

    def _review_storage_finalization(self):
        self._open_storage_deployment()
        self._start_deployment_worker("finalization_review", self._deployment_service.review_finalization)

    def _start_array_recovery(self, action):
        if self._storage_job_active() or self._closing or self._inventory_blocks_actions():
            return
        service = self._array_recovery_service
        function = {'inspect': service.inspect, 'review': service.review, 'disconnect': service.prepare_disconnect,
                    'continue_review': service.review_continuation, 'access_review': service.review_access,
                    'log_review': service.review_logs,
                    'reconcile_review': service.review_attachment_reconciliation}[action]
        self._backend_tab.workflow_tabs.setCurrentWidget(self._backend_tab.array_recovery)
        self._start_deployment_worker('recovery_' + action, function)

    def _review_mode_change(self):
        if self._storage_job_active() or self._closing or self._inventory_blocks_actions():
            return
        from usb_array_manager.ui.storage_mode_change import ModeChangeTargetDialog
        page = self._backend_tab.storage_deployment
        current = page.selected_mode()
        if not page.mode_change_button.isEnabled() or current not in {'Mirror', 'Simple'}:
            return
        self._production_review_active = True
        self._set_storage_controls_busy(True)
        dialog = ModeChangeTargetDialog(current, self)
        try:
            mode = dialog.target_mode() if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()
            self._production_review_active = False
            self._set_storage_controls_busy(False)
        if mode is not None and not self._closing:
            self._start_deployment_worker('mode_change_review', lambda log: self._mode_change_service.review(log, mode=mode))

    def _confirm_mode_change(self, review):
        from usb_array_manager.ui.storage_mode_change import ModeChangeDialog, ModeReconcileDialog
        from usb_array_manager.services.mode_change_reconciliation import ModeReconcileReview
        reconciling = isinstance(review, ModeReconcileReview)
        dialog = ModeReconcileDialog(review, self) if reconciling else ModeChangeDialog(review, self)
        try:
            confirmation = dialog.confirmation() if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()
            self._production_review_active = False
            self._set_storage_controls_busy(False)
        if confirmation is not None and not self._closing:
            execute = self._mode_change_service.reconcile if reconciling else self._mode_change_service.change
            self._start_deployment_worker('mode_reconcile' if reconciling else 'mode_change', lambda log: execute(confirmation, log))
        else:
            self._backend_tab.storage_deployment.progress.setText('Layout-change confirmation cancelled. Existing array unchanged.')

    def _review_mode_reconcile(self):
        if self._storage_job_active() or self._closing or self._inventory_blocks_actions():
            return
        if not self._backend_tab.storage_deployment.mode_reconcile_button.isEnabled():
            return
        self._start_deployment_worker('mode_reconcile_review', self._mode_change_service.review_reconciliation)

    def _review_deployment_reattachment(self):
        self._open_storage_deployment()
        self._start_deployment_worker("reattach_review", self._deployment_service.review_reattachment)

    def _review_deployment_log_recovery(self):
        self._open_storage_deployment()
        self._start_deployment_worker("log_recovery_review", self._deployment_service.review_log_recovery)

    def _review_deployment_attachment_resume(self):
        self._open_storage_deployment()
        self._start_deployment_worker("attachment_resume_review", self._deployment_service.review_attachment_resume)

    def _start_deployment_worker(self, action, function):
        if self._storage_job_active() or self._inventory_blocks_actions() or self._closing:
            return
        self._deployment_service.production = self._production_service
        self._deployment_service.preparation = self._preparation_service
        self._pending_deployment_review = None
        self._pending_mode_change_review = None
        self._deployment_action = action
        page = self._backend_tab.storage_deployment
        self._recovery_worker_active = action.startswith('recovery_')
        self._array_recovery_action = action if self._recovery_worker_active else None
        if self._recovery_worker_active and action != 'recovery_refresh':
            self._array_refresh_outcome = None
            self._array_refresh_pending = False
            self._backend_tab.array_recovery.set_outcome('')
        thread = ProductionWorker("deployment-" + action, function, self)
        self._production_thread = thread
        thread.progress.connect(self._deployment_progress)
        thread.completed.connect(lambda result: self._deployment_completed(action, result))
        thread.failed.connect(self._deployment_failed)
        thread.finished.connect(self._deployment_finished)
        self._set_storage_controls_busy(True)
        operation = {
            "finalization_review": "Storage Spaces finishing setup review",
            "finalize": "Storage Spaces finishing verified mirror setup",
            "recovery_refresh": "Updating existing array status",
        }.get(action, "Storage Spaces " + action)
        self._operation_feedback.begin(operation)
        if action in {"finalization_review", "finalize"}:
            page.progress.setText(
                ("Reviewing" if action == "finalization_review" else "Finishing")
                + " verified mirror setup: GPT initialization, new partition, NTFS format and read/write verification…"
            )
        else:
            page.progress.setText("Starting " + action + "…")
        if action == 'recovery_refresh':
            self._backend_tab.array_recovery.set_activity(
                'Checking current status and the next action automatically. No recovery action is being performed.'
            )
        try:
            thread.start()
        except Exception as error:
            self._deployment_failed(str(error))
            self._deployment_finished()

    def _deployment_progress(self, report):
        message = report.get("message", "") if isinstance(report, dict) else str(report)
        self._backend_tab.storage_deployment.progress.setText(message)
        self._operation_feedback.update(message)
        if getattr(self, '_recovery_worker_active', False):
            self._backend_tab.array_recovery.set_activity(message)
        self._log("Storage deployment", message)

    def _deployment_completed(self, action, result):
        page = self._backend_tab.storage_deployment
        if action in {'mode_change_review', 'mode_reconcile_review'}:
            self._pending_mode_change_review = result
            page.summary.setText('PC-ONLY RECONCILIATION READY — keep old array; awaiting human confirmation'
                                 if action == 'mode_reconcile_review' else 'ERASE-AND-CREATE PLAN READY — awaiting human confirmation')
            page.details.setPlainText(result.describe())
            self._operation_feedback.notify = False
            self._operation_feedback.result(True, 'Exact existing old array reviewed; PC records only; no storage changed.'
                                            if action == 'mode_reconcile_review' else
                                            'Exact existing array and new layout reviewed; no storage changed.')
            return
        if action in {'mode_change', 'mode_reconcile'}:
            self._array_refresh_pending = True
            self._array_refresh_outcome = 'Previous layout change result: ' + result['status']
            self._backend_tab.array_recovery.set_outcome(self._array_refresh_outcome)
        if action == 'mode_reconcile':
            result = dict(status='COMPLETE', recorded=result['restored_deployment'],
                          live=result['observation']['live'], blockers=[])
        if action.startswith('recovery_'):
            recovery_page = self._backend_tab.array_recovery
            if action == 'recovery_execute':
                self._array_refresh_pending = True
                self._array_refresh_outcome = 'Previous operation result: ' + result['status']
                recovery_page.set_outcome(self._array_refresh_outcome)
                self._operation_feedback.notify = False
                self._operation_feedback.result(
                    result['status'] in {'RECOVERED', 'ACCESS REQUIRED', 'LOGS RECOVERED', 'RECONCILED'},
                    'Checking current status and next action…',
                )
                return
            reviewing = action in {'recovery_review', 'recovery_continue_review', 'recovery_access_review',
                                   'recovery_log_review', 'recovery_reconcile_review'}
            self._pending_array_recovery_review = result if reviewing else None
            if not reviewing:
                recovery_page.set_result(result.get('result', result))
                recovery_page.set_busy(True)
            if action == 'recovery_refresh':
                recovery_page.set_outcome(self._array_refresh_outcome or '')
                message = result['status'] + '. ' + recovery_page.next_action()
                self._operation_feedback.result(result['status'] in {'RECOVERED', 'READY TO REATTACH'}, message)
                self._log('Array recovery follow-up', message)
                return
            if reviewing:
                self._operation_feedback.notify = False
            self._operation_feedback.result(reviewing or result['status'] in {'RECOVERED','READY TO REATTACH','LOGS RECOVERED'},
                                            'Recovery review ready' if reviewing else result['status'] + '. ' + recovery_page.next_action())
            return
        if action in {"review", "continue_review", "revision_review", "finalization_review", "reattach_review", "attachment_resume_review", "log_recovery_review"}:
            self._pending_deployment_review = result
            page.summary.setText(
                "PRECHECK READY — existing pool verified; remaining stages awaiting confirmation"
                if action == "continue_review" else "PRECHECK READY — exact four-member plan awaiting human confirmation"
            )
            page.details.setPlainText(result.describe())
            if action == "revision_review":
                page.summary.setText("REVISED 48 GiB PRECHECK READY — awaiting new human confirmation")
            if action == "finalization_review":
                page.summary.setText(
                    "VERIFIED MIRROR PRECHECK READY — GPT initialization, new partition, NTFS format "
                    "and read/write verification await human confirmation"
                )
            if action == "reattach_review":
                page.summary.setText("ATTACHMENT-ONLY PRECHECK READY — awaiting separate human confirmation")
            if action == "attachment_resume_review":
                page.summary.setText("PARTIAL REATTACHMENT PRECHECK READY — verified prefix preserved; awaiting separate human confirmation")
            if action == "log_recovery_review":
                page.summary.setText("VHDX LOG RECOVERY PRECHECK READY — backups and disposable-copy tests prepared; awaiting separate human confirmation")
            self._operation_feedback.notify = False
            self._operation_feedback.result(True, "Exact plan reviewed; awaiting human confirmation.")
            return
        if action in {"deploy", "continue", "revise", "finalize", "mode_change"}:
            result = dict(status=result["status"], recorded=result, live=result["observed"], blockers=[])
        attached = action in {"reattach", "attachment_resume"}
        logs_recovered = action == "log_recovery" and result.get("status") == "LOGS RECOVERED"
        if action == "log_recovery":
            recovery = result
            result = dict(status=recovery["status"], recorded=self._deployment_service.store.load()["deployment"],
                          live=None, log_recovery=recovery, blockers=[])
        if attached:
            recovery = result
            pool = recovery["observed"]["pool"]
            result = dict(status="RECOVERY REQUIRED", recorded=self._deployment_service.store.load()["deployment"],
                          live=dict(pool_candidates=[dict(id=pool["id"], member_ids=pool["member_ids"], mirrors=[])]),
                          attachment_recovery=recovery,
                          blockers=["Original attachments and exact pool verified. Review the 48 GiB plan separately; mirror/NTFS are not created by reattachment."])
        if self._deployment_service.store.path.exists():
            self._refresh_recorded_deployment()
        page.set_result(result)
        if result.get("recorded"):
            status = result["recorded"]["status"] if action == "log_recovery" else result["status"]
            self._backend_tab.set_deployment_status(status, result["recorded"]["stage"])
        page.set_busy(True)
        if logs_recovered:
            page.progress.setText("VHDX logs recovered and original identities verified. Review reattaching the original four VHDXs separately.")
        else:
            page.progress.setText(result["status"] + (" — " + "; ".join(result.get("blockers", [])) if result.get("blockers") else ""))
        self._operation_feedback.result(logs_recovered or attached or result["status"] in {"COMPLETE", "NOT DEPLOYED"}, page.progress.text())

    def _deployment_failed(self, message):
        if getattr(self, '_deployment_action', None) in {'mode_change', 'mode_reconcile'}:
            self._array_refresh_pending = True
            self._array_refresh_outcome = 'Previous layout change error: ' + message
            self._backend_tab.array_recovery.set_outcome(self._array_refresh_outcome)
        if getattr(self, '_recovery_worker_active', False):
            self._pending_array_recovery_review = None
            page = self._backend_tab.array_recovery
            if self._array_recovery_action == 'recovery_execute':
                self._array_refresh_pending = True
                self._array_refresh_outcome = 'Previous operation stopped: ' + message
                page.set_outcome(self._array_refresh_outcome)
                page.set_busy(True)
                self._operation_feedback.notify = False
            else:
                page.set_result(dict(status='RECOVERY REQUIRED', slots={}, blockers=[message]))
                page.set_busy(True)
                if self._array_recovery_action == 'recovery_refresh':
                    page.set_outcome((self._array_refresh_outcome or '') + '\nAutomatic status check failed. Use Inspect existing array to retry.')
            self._operation_feedback.result(False, message)
            self._log('Array recovery failed', message)
            return
        page = self._backend_tab.storage_deployment
        if self._deployment_service.store.path.exists():
            self._refresh_recorded_deployment()
            page.recorded = True
            try:
                recorded = self._deployment_service.store.load()["deployment"]
                page.set_result(dict(status="RECOVERY REQUIRED", recorded=recorded,
                                     live=None, blockers=[message]))
            except Exception as error:
                page.continuable = False
                page.continuation_blocker = str(error)
                page.details.setPlainText(message)
            page.set_busy(True)
        page.progress.setText("Deployment requires review — " + message)
        page.summary.setText("BLOCKED / RECOVERY REQUIRED")
        self._operation_feedback.result(False, message)
        self._log("Storage deployment failed", message)

    def _deployment_finished(self):
        thread, self._production_thread = self._production_thread, None
        if thread:
            thread.deleteLater()
        self._operation_feedback.finish()
        if self._array_refresh_pending and not self._closing:
            # Only an explicit recovery execution queues this one read-only check.
            # Refresh, navigation and cancelled reviews never queue another worker.
            self._array_refresh_pending = False
            self._start_deployment_worker('recovery_refresh', self._array_recovery_service.inspect)
            if self._production_thread is None:
                self._backend_tab.array_recovery.set_outcome('Automatic status check could not start. Use Inspect existing array when the current scan finishes.')
                self._set_storage_controls_busy(False)
            return
        mode_review = getattr(self, '_pending_mode_change_review', None)
        self._pending_mode_change_review = None
        if mode_review is not None and not self._closing:
            self._production_review_active = True
            self._set_storage_controls_busy(True)
            QTimer.singleShot(0, lambda: self._confirm_mode_change(mode_review))
            return
        review, self._pending_deployment_review = self._pending_deployment_review, None
        if review is not None and not self._closing:
            self._production_review_active = True
            self._set_storage_controls_busy(True)
            QTimer.singleShot(0, lambda: self._confirm_storage_deployment(review))
            return
        self._set_storage_controls_busy(False)
        pending_recovery = getattr(self, '_pending_array_recovery_review', None)
        self._pending_array_recovery_review = None
        if pending_recovery is not None and not self._closing:
            from usb_array_manager.ui.array_recovery import RecoveryDialog
            from usb_array_manager.services.array_log_recovery import ArrayLogReview
            self._production_review_active = True
            self._set_storage_controls_busy(True)
            recovering_logs = isinstance(pending_recovery,ArrayLogReview)
            dialog = LogRecoveryDialog(pending_recovery,self) if recovering_logs else RecoveryDialog(pending_recovery, self)
            confirmation = None
            try:
                if dialog.exec() == QDialog.DialogCode.Accepted:
                    confirmation = dialog.confirmation()
            finally:
                dialog.deleteLater()
                self._production_review_active = False
                self._set_storage_controls_busy(False)
            if confirmation is not None:
                execute = (self._array_recovery_service.recover_logs if recovering_logs else
                           self._array_recovery_service.reconcile_attachments if pending_recovery.payload.get('attachment_reconciliation') else
                           self._array_recovery_service.restore_access if pending_recovery.payload.get('completion') else
                           self._array_recovery_service.continue_recovery if pending_recovery.payload.get('continuation')
                           else self._array_recovery_service.recover)
                self._start_deployment_worker('recovery_execute', lambda log: execute(confirmation, log))
        if self._closing:
            QTimer.singleShot(0, self.close)

    def _confirm_storage_deployment(self, review):
        resuming_attachments = isinstance(review, AttachmentResumeReview)
        reattaching = isinstance(review, AttachmentReview)
        recovering_logs = isinstance(review, LogRecoveryReview)
        dialog = (AttachmentResumeDialog(review, self) if resuming_attachments else
                  LogRecoveryDialog(review, self) if recovering_logs else
                  AttachmentDialog(review, self) if reattaching else DeploymentDialog(review, self))
        try:
            confirmation = dialog.confirmation() if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()
            self._production_review_active = False
        self._set_storage_controls_busy(False)
        if confirmation is not None and not self._closing:
            finishing = bool(review.payload.get("finalization"))
            continuing = bool(review.payload.get("continuation"))
            revised = bool(review.payload.get("revision"))
            execute = (self._deployment_service.resume_attachments if resuming_attachments else
                       self._deployment_service.recover_logs if recovering_logs else
                       self._deployment_service.reattach_members if reattaching else
                       self._deployment_service.finalize_deployment if finishing else self._deployment_service.revise_deployment if revised else
                       self._deployment_service.continue_deployment if continuing else self._deployment_service.deploy)
            self._start_deployment_worker(
                "attachment_resume" if resuming_attachments else "log_recovery" if recovering_logs else "reattach" if reattaching else
                "finalize" if finishing else "revise" if revised else "continue" if continuing else "deploy",
                lambda log: execute(confirmation, log)
            )
        else:
            self._backend_tab.storage_deployment.progress.setText("Deployment confirmation cancelled.")

    def _production_progress(self, message):
        snapshot = None
        if isinstance(message, dict):
            snapshot, message = message.get("manifest"), message["message"]
        self._backend_tab.production_vhdx.progress.setText(message)
        self._operation_feedback.update(message)
        self._log("Production VHDX files", message)
        if snapshot is not None:
            self._backend_tab.production_vhdx.set_snapshot(self._production_snapshot(snapshot))

    def _production_snapshot(self, data):
        return self._production_service.snapshot(data)

    def _production_completed(self, result):
        operation = self._production_thread.operation
        if operation in {"review", "review_resume", "review_new_set"}:
            self._pending_production_review = result
            self._operation_feedback.notify = False
            self._operation_feedback.result(True, "Review complete; awaiting confirmation.")
            return
        snapshot = result
        self._backend_tab.production_vhdx.set_snapshot(snapshot)
        self._production_progress(snapshot.get("message", "Production file operation completed."))
        if operation == "inspect":
            success = snapshot["state"] == "NOT CREATED" or (
                snapshot["state"] in {"READY", "STALE"}
                and snapshot.get("inspection_complete") is True
                and snapshot.get("created") == 4
                and snapshot.get("detached") == 4
                and snapshot.get("verification_available") is True
            )
        else:
            success = (
                snapshot["state"] == "READY"
                and snapshot.get("verified") == 4
                and snapshot.get("created") == 4
                and snapshot.get("detached") == 4
            )
        self._operation_feedback.result(
            success, self._backend_tab.production_vhdx.progress.text()
        )

    def _production_failed(self, message):
        self._operation_feedback.result(False, message)
        self._production_progress("FAILED / NEEDS REVIEW: " + message)
        self._production_scan_pending = True
        try:
            data = self._production_service.manifest.load()
            if data:
                self._backend_tab.production_vhdx.set_snapshot(self._production_snapshot(data))
        except Exception as error:
            self._backend_tab.production_vhdx.set_snapshot(dict(state="NEEDS REVIEW", created=0, verified=0, detached=0, message=str(error)))

    def _production_finished(self):
        thread = self._production_thread
        self._production_thread = None
        operation = thread.operation
        thread.deleteLater()
        self._operation_feedback.finish()
        review, self._pending_production_review = self._pending_production_review, None
        if review is not None and not self._closing:
            self._production_review_active = True
            self._set_storage_controls_busy(True)
            QTimer.singleShot(0, lambda: self._confirm_production_creation(review))
            return
        self._set_storage_controls_busy(self._storage_job_active())
        self._refresh_host_preparation()
        if self._closing:
            QTimer.singleShot(0, self.close)
        elif operation != "inspect" or self._rescan_requested:
            self.refresh_devices()

    def _confirm_production_creation(self, review):
        dialog = ProductionConfirmationDialog(review, self)
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            confirmation = dialog.confirmation() if accepted else None
        finally:
            dialog.deleteLater()
            self._production_review_active = False
        if confirmation is not None and not self._closing:
            from usb_array_manager.services.production_vhdx import ProductionResumeConfirmation
            resume = isinstance(confirmation, ProductionResumeConfirmation)
            action = self._production_service.resume if resume else self._production_service.create
            self._start_production_worker("resume" if resume else "create", lambda log: action(confirmation, log))
        else:
            self._backend_tab.production_vhdx.progress.setText("Production file creation cancelled; no production files were created.")
            self._set_storage_controls_busy(False)
            if self._rescan_requested:
                self.refresh_devices()

    def _review_production_verification(self):
        page = self._backend_tab.production_vhdx
        if self._storage_job_active() or self._inventory_blocks_actions() or self._closing:
            page.progress.setText("Verification not started: another operation or scan is active.")
            return
        generation = page.snapshot.get("generation")
        manifest_digest = page.snapshot.get("manifest_digest")
        if not page.snapshot.get("verification_available", page.snapshot["state"] in {"READY", "STALE"}) or not generation:
            page.progress.setText("A complete owned production manifest must pass read-only inspection first.")
            return
        self._production_review_active = True
        self._set_storage_controls_busy(True)
        dialog = ProductionConfirmationDialog(page.details.toPlainText(), self, verification=True)
        try:
            phrase = dialog.phrase.text() if dialog.exec() == QDialog.DialogCode.Accepted else ""
        finally:
            dialog.deleteLater()
            self._production_review_active = False
        if phrase and not self._closing:
            self._start_production_worker("verify", lambda log: self._production_service.verify_existing(phrase, generation, log, expected_manifest_digest=manifest_digest))
        else:
            page.progress.setText("Production verification cancelled; no attachment started.")
            self._set_storage_controls_busy(False)

    def _host_action_allowed(self, slot=None, *, allow_review=False) -> bool:
        reason = None
        page = self._backend_tab.host_preparation
        if self._storage_job_active() or (page._active_action and not allow_review):
            reason = "Another storage operation is already running; duplicate/concurrent action rejected."
        elif self._inventory_blocks_actions():
            reason = "Inventory is refreshing. Wait for the scan to finish; no action was started."
        elif slot is not None and slot not in range(1, 5):
            reason = "Select one logical member before starting an action."
        if reason:
            self._backend_tab.host_preparation.progress.setText(reason)
            self._log("Host preparation", reason)
            return False
        return True

    def _start_host_validation(self) -> None:
        if not self._host_action_allowed():
            return
        self._refresh_host_preparation()
        page = self._backend_tab.host_preparation
        if len(page._rows) != 4 or any(row[1] != "PREPARED" for row in page._rows.values()):
            page.progress.setText("Validation not started: all four hosts must be PREPARED.")
            return
        if not page.begin_action("validation"):
            return
        try:
            self._set_storage_controls_busy(True)
            self._start_vhdx_together()
            thread = self._together_thread
            if thread is not None:
                page.progress.setText("Running post-format 4-member 8 GiB validation…")
                page.validate_button.setText("Validating four prepared hosts…")
                thread.validation_finished.connect(self._host_validation_completed)
                thread.validation_failed.connect(self._host_validation_failed)
                thread.finished.connect(self._finish_host_validation_ui)
                return
            page.progress.setText("Four-member validation was cancelled or could not start. Review status/logs; no validation started.")
        except Exception as error:
            page.progress.setText("Four-member validation could not start: " + str(error))
            self._log("Host preparation", str(error))
        self._finish_host_validation_ui()

    def _host_validation_completed(self, result):
        # This signal also carries the original worker result when the earlier
        # completion handler could not durably save it. Do not echo stale READY.
        blocked = self._together_cleanup_blocker or self._probe_cleanup_gate.block_reason()
        status = "BLOCKED — cleanup outcome unresolved" if blocked else result.status
        self._backend_tab.host_preparation.progress.setText(f"Four-member validation finished: {status}. Review cleanup results.")

    def _host_validation_failed(self, message):
        self._backend_tab.host_preparation.progress.setText("Four-member validation failed: " + message)

    def _finish_host_validation_ui(self):
        self._backend_tab.host_preparation.end_action()
        self._set_storage_controls_busy(self._storage_job_active())
        self._refresh_host_preparation()

    def _start_host_preparation(self, slot: int) -> None:
        if not self._host_action_allowed(slot):
            return
        if self._together_cleanup_blocker:
            QMessageBox.warning(self, "Resolve VHDX cleanup first", self._together_cleanup_blocker)
            return
        try:
            if self._preparation_service.elevated() is not True:
                raise PreparationError("Run USB Array Manager as administrator before host preparation.")
            target = self._preparation_service.inspect(slot, self._connected_devices)
        except Exception as error:
            self._log("Host preparation", f"Slot {slot}: precheck BLOCKED: {error}")
            QMessageBox.warning(self, "Host preparation blocked", str(error))
            return
        self._host_review_active = True
        self._backend_tab.host_preparation.begin_action("prepare", slot)
        self._set_storage_controls_busy(True)
        dialog = HostConfirmationDialog(target, self)
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            confirmation = dialog.confirmation() if accepted else None
        finally:
            dialog.deleteLater()
            self._host_review_active = False
        if confirmation is None:
            self._log("Host preparation", f"Slot {slot}: confirmation cancelled; member untouched.")
            self._set_storage_controls_busy(False)
            self._backend_tab.host_preparation.progress.setText(f"Slot {slot}: confirmation cancelled; member untouched.")
            self._backend_tab.host_preparation.end_action()
            if self._rescan_requested:
                self.refresh_devices()
            return
        self._launch_host_worker(slot, confirmation)

    def _recheck_host(self, slot: int) -> None:
        if not self._host_action_allowed(slot):
            return
        self._launch_host_worker(slot)

    def _record_host_identity(self, slot: int) -> None:
        if not self._host_action_allowed(slot):
            return
        self._launch_host_worker(slot, identity_only=True)

    def _review_host_connection(self, slot: int) -> None:
        if not self._host_action_allowed(slot):
            return
        try:
            review = self._preparation_service.review_connection(slot, self._connected_devices)
        except Exception as error:
            QMessageBox.warning(self, "NTFS connection review unavailable", str(error))
            return
        page = self._backend_tab.host_preparation
        if not page.begin_action("connection", slot):
            return
        self._host_review_active = True
        self._set_storage_controls_busy(True)
        dialog = HostConnectionDialog(review, self)
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            phrase = dialog.phrase.text() if accepted else ""
        finally:
            dialog.deleteLater()
            self._host_review_active = False
            page.end_action()
        if not accepted or self._closing:
            self._set_storage_controls_busy(False)
            page.progress.setText(f"Slot {slot}: connection review cancelled; saved proof unchanged.")
            if self._rescan_requested:
                self.refresh_devices()
            return
        self._launch_host_worker(slot, connection_review=review, connection_phrase=phrase)
        if self._host_thread is None:
            self._set_storage_controls_busy(self._storage_job_active())

    def _launch_host_worker(self, slot, confirmation=None, *, identity_only=False,
                            connection_review=None, connection_phrase="") -> None:
        if not self._host_action_allowed(slot, allow_review=confirmation is not None):
            return
        page = self._backend_tab.host_preparation
        action_name = "connection" if connection_review else "identity" if identity_only else "prepare" if confirmation else "recheck"
        if page._active_action != "prepare" or not confirmation:
            if not page.begin_action(action_name, slot):
                return
        self._vhdx_backend.record_together(None)
        self._host_validation_at = None
        action = "confirmed NTFS connection recheck" if connection_review else "explicit physical identity proof recording" if identity_only else "confirmed preparation" if confirmation else "read-only recheck"
        self._log("Host preparation", f"Slot {slot}: {action}; previous four-member validation invalidated.")
        self._host_thread = HostPreparationThread(self._preparation_service, slot, confirmation, self, identity_only=identity_only,
                                                   connection_review=connection_review, connection_phrase=connection_phrase)
        self._host_thread.progress.connect(self._host_progress)
        self._host_thread.completed.connect(self._host_completed)
        self._host_thread.failed.connect(self._host_failed)
        self._host_thread.finished.connect(self._host_finished)
        self._set_storage_controls_busy(True)
        self._operation_feedback.begin(f"Slot {slot} · {action}")
        try:
            self._host_thread.start()
        except Exception as error:
            self._host_thread.deleteLater()
            self._host_thread = None
            page.progress.setText(f"Slot {slot}: action could not start: {error}")
            page.end_action()
            self._set_storage_controls_busy(False)
            self._log("Host preparation", str(error))
            self._operation_feedback.result(False, str(error))
            self._operation_feedback.finish()

    def _host_progress(self, message):
        self._operation_feedback.update(message)
        self._backend_tab.host_preparation.progress.setText(message)
        page = self._backend_tab.host_preparation
        if self._host_thread is not None:
            slot = self._host_thread.slot
            for stage in ("FORMATTING", "REDISCOVERING", "REVALIDATING", "PREPARED", "FAILED", "NEEDS REVIEW"):
                if stage in message:
                    page.table.item(slot - 1, 6).setText(stage)
                    break
        self._log("Host preparation", message)

    def _host_completed(self, target):
        current = [item for item in self._connected_devices if not physical_matches(target, item)]
        current.append(target)
        self._show_devices(current)
        self._refresh_backend_assessments(set())
        action = ("NTFS connection recheck" if self._host_thread.connection_review else "Identity recording" if self._host_thread.identity_only else "Host preparation" if self._host_thread.confirmation else "Read-only recheck") if self._host_thread else "Host action"
        self._host_progress(f"Slot {target.slot}: {action} completed successfully. Review current status; no other member was started.")
        self._operation_feedback.result(True, self._backend_tab.host_preparation.progress.text())
        self._log("Host preparation", "Readiness and production sizing recalculated from current host measurements; fresh four-member validation required.")

    def _host_failed(self, message):
        self._operation_feedback.result(False, message)
        self._host_progress("FAILED / NEEDS REVIEW: " + message)
        self._refresh_host_preparation()
        QMessageBox.warning(self, "Host preparation stopped — review required", message + "\nNo other member will be started. Inventory will refresh; no automatic reformat.")

    def _host_finished(self):
        thread = self._host_thread
        self._host_thread = None
        if thread is not None:
            thread.deleteLater()
        self._backend_tab.host_preparation.end_action()
        self._set_storage_controls_busy(False)
        self._refresh_host_preparation()
        self._operation_feedback.finish()
        if self._closing:
            QTimer.singleShot(0, self.close)
        else:
            self.refresh_devices()

    def _backend_selection_changed(self, name: str) -> None:
        if name in self._raid_backends:
            self._selected_backend_name = name

    def _start_vhdx_probe(self, slot: int, performance: bool = False) -> None:
        if self._storage_job_active():
            return
        if self._probe_cleanup_blocked():
            return
        if self._together_cleanup_blocker:
            QMessageBox.warning(self, "VHDX cleanup required", self._together_cleanup_blocker)
            return
        device = next(
            (item for item in self._model.devices() if item.slot == slot and item.is_connected),
            None,
        )
        if device is None:
            QMessageBox.warning(self, "VHDX probe", f"Slot {slot} is not connected.")
            return
        if performance:
            if not self._vhdx_performance_ready(device):
                message = (
                    "Run a successful VHDX capability probe for this connected USB "
                    "slot before starting the performance test."
                )
                self._log("VHDX performance test", message)
                QMessageBox.warning(self, "VHDX performance test unavailable", message)
                return
        action = "performance test" if performance else "capability probe"
        warning = QMessageBox(self)
        warning.setIcon(QMessageBox.Icon.Warning)
        warning.setWindowTitle(f"VHDX {action} — Slot {slot}")
        warning.setText("A temporary 8 GiB expandable VHDX will be created on this USB filesystem.")
        warning.setInformativeText(
            "The file uses a unique name inside .usb-array-manager-vhdx-test. "
            "It will be attached, inspected, detached, and deleted. The physical USB "
            "disk will not be initialized, partitioned, or formatted.\n\n"
            + (
                "The performance test initializes and formats only the disposable virtual "
                "disk inside that temporary VHDX file."
                if performance else
                "No filesystem is created during the capability-only probe."
            )
        )
        warning.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        warning.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if warning.exec() != QMessageBox.StandardButton.Yes:
            self._log("VHDX probe", f"Slot {slot} {action} cancelled before file creation.")
            return
        self._launch_vhdx_thread(device, performance)

    def _launch_vhdx_thread(self, device: StorageDevice, performance: bool) -> bool:
        try:
            with bind_operation("vhdx.performance" if performance else "vhdx.probe",
                                slot=device.slot) as operation_id:
                self._active_probe_receipt = self._probe_cleanup_gate.begin(device, performance)
        except Exception as error:
            self._log("VHDX cleanup authorization", str(error))
            QMessageBox.warning(self, "VHDX probe blocked", str(error))
            self._update_cleanup_ui()
            return False
        action = "performance test" if performance else "capability probe"
        self._selected_backend_name = self._vhdx_backend.name
        self._backend_tab.backend_selector.setCurrentText(self._selected_backend_name)
        self._vhdx_thread = VhdxProbeThread(device, performance, self)
        self._vhdx_thread.operation_id = operation_id
        self._vhdx_thread.probe_finished.connect(self._vhdx_probe_finished)
        self._vhdx_thread.probe_failed.connect(self._vhdx_probe_failed)
        self._vhdx_thread.diagnostic.connect(
            lambda message: self._log("VHDX DiskPart", message)
        )
        self._vhdx_thread.diagnostic.connect(self._operation_feedback.update)
        self._vhdx_thread.finished.connect(self._vhdx_thread_finished)
        self._set_storage_controls_busy(True)
        if self._vhdx_batch is None:
            self._operation_feedback.begin(f"Slot {device.slot} VHDX {action}")
        self._log("VHDX probe", f"Started Slot {device.slot} {action}; VHDX size 8 GiB (expandable).")
        self._vhdx_thread.start()
        return True

    def _vhdx_probe_finished(self, result: VhdxProbeResult) -> None:
        try:
            worker = self._vhdx_thread
            with bind_operation("vhdx.performance" if getattr(worker, "_performance", False) else "vhdx.probe",
                                slot=result.slot, operation_id=getattr(worker, "operation_id", None)):
                self._probe_cleanup_gate.complete(self._active_probe_receipt, result)
        except ProbeCleanupBlocked as error:
            self._log("VHDX cleanup persistence", str(error))
            QMessageBox.warning(self, "VHDX cleanup state blocked", str(error))
            if self._vhdx_batch is not None:
                self._vhdx_batch.stop_reason = "Cleanup outcome could not be persisted; batch stopped."
        self._active_probe_receipt = None
        self._update_cleanup_ui()
        state = self._vhdx_batch
        if state is not None:
            self._record_vhdx_batch_run(result)
        self._vhdx_backend.record_probe(result)
        self._backend_tab.set_probe_result(result)
        try:
            ambiguous = self._slot_store.ambiguous_slots(self._connected_devices)
        except SlotStoreError:
            ambiguous = set()
        self._refresh_backend_assessments(ambiguous)
        self._log(
            "VHDX probe",
            " ".join(
                item
                for item in (
                    f"Slot {result.slot}: {result.status}.",
                    result.explanation,
                    f"Cleanup: {result.cleanup_status}.",
                    (
                        f"Diagnostic details: {result.diagnostic_details}"
                        if result.diagnostic_details
                        else ""
                    ),
                )
                if item
            ),
        )
        if result.leftover_path:
            QMessageBox.critical(
                self,
                "VHDX cleanup failed",
                f"Manual cleanup is required. The file may remain attached or present at:\n"
                f"{result.leftover_path}\n\n{result.cleanup_status}",
            )
        elif result.status == NEEDS_ADMINISTRATOR:
            QMessageBox.warning(
                self,
                "Administrator privileges required",
                result.explanation,
            )
        if state is None:
            self._backend_tab.set_batch_progress(
                f"Slot {result.slot}: {result.status} — cleanup: {result.cleanup_status}"
            )
            clear = not (self._cleanup_ui_reason or result.leftover_path)
            self._operation_feedback.result(
                result.status == SUPPORTED and clear,
                self._backend_tab.batch_progress.text(),
            )

    def _vhdx_probe_failed(self, message: str) -> None:
        self._operation_feedback.result(False, message)
        # Keep the durable RUNNING receipt: no cleanup result was proven.
        self._active_probe_receipt = None
        self._update_cleanup_ui()
        self._log("VHDX probe error", message)
        state = self._vhdx_batch
        if state is not None:
            slot = state.devices[state.device_index].slot or 0
            state.failures[slot] = message
            state.stop_reason = "Unexpected probe error; cleanup could not be verified."
        QMessageBox.warning(
            self,
            "VHDX probe failed",
            message
            + "\n\nNo production Storage Spaces operation was attempted. "
            "Review Logs / Details before retrying.",
        )

    def _vhdx_thread_finished(self) -> None:
        if self._vhdx_thread is not None:
            self._vhdx_thread.deleteLater()
        self._vhdx_thread = None
        if self._vhdx_batch is not None:
            if self._closing:
                self._vhdx_batch.cancelled = True
            QTimer.singleShot(0, self._start_next_vhdx_batch_step)
            return
        self._set_storage_controls_busy(False)
        self._operation_feedback.finish()
        if self._closing:
            QTimer.singleShot(0, self.close)

    def _batch_device(self, expected: StorageDevice) -> StorageDevice:
        matches = [
            item for item in self._model.devices()
            if item.slot == expected.slot and item.is_connected
        ]
        ambiguous = self._slot_store.ambiguous_slots(self._connected_devices)
        if len(matches) != 1 or expected.slot in ambiguous:
            raise ValueError("The slot is disconnected or ambiguous.")
        current = matches[0]
        duplicates = [
            item for item in self._model.devices()
            if item.is_connected and item.slot is not None
            and (
                (_device_identity(current) and _device_identity(item) == _device_identity(current))
                or (current.device_path and item.device_path == current.device_path)
            )
        ]
        if len(duplicates) != 1:
            raise ValueError("The physical device maps to duplicate assigned slots.")
        if (
            not _device_identity(expected)
            or _device_identity(current) != _device_identity(expected)
            or current.device_path != expected.device_path
            or current.drive_letters != expected.drive_letters
        ):
            raise ValueError("The slot identity or mounted filesystem changed during the batch.")
        return current

    def _vhdx_performance_ready(self, device: StorageDevice) -> bool:
        capability = self._vhdx_backend.probe_for_slot(device.slot or 0)
        return bool(
            capability is not None
            and capability.status == SUPPORTED
            and capability.leftover_path is None
            and capability.source_identity == _device_identity(device)
        )

    def _four_vhdx_devices(self, *, performance: bool = False) -> tuple[StorageDevice, ...]:
        self._probe_cleanup_gate.require_clear()
        if self._together_cleanup_blocker:
            raise ValueError(self._together_cleanup_blocker)
        for slot in range(1, SLOT_COUNT + 1):
            previous = self._vhdx_backend.probe_for_slot(slot)
            if previous is not None and (
                previous.leftover_path
                or previous.cleanup_status.upper().startswith("FAILED")
            ) and not self._probe_cleanup_gate.reconciled(previous):
                message = (
                    f"Slot {slot} has an unresolved cleanup failure. Resolve it and "
                    "use read-only Recheck cleanup before starting another VHDX batch. "
                    + (f"Leftover: {previous.leftover_path}" if previous.leftover_path else previous.cleanup_status)
                )
                raise ValueError(message)
        slots = (
            sorted(self._saved_raid10_plan.slots)
            if self._saved_raid10_plan is not None
            else list(range(1, SLOT_COUNT + 1))
        )
        devices: list[StorageDevice] = []
        for slot in slots:
            matches = [
                item for item in self._model.devices()
                if item.slot == slot and item.is_connected
            ]
            if len(matches) != 1:
                raise ValueError(f"Slot {slot} must map to one connected assigned drive.")
            current = self._batch_device(matches[0])
            if performance and not self._vhdx_performance_ready(current):
                raise ValueError(
                    f"Slot {slot} requires a successful capability probe for its current identity."
                )
            devices.append(current)
        if len(devices) != 4 or len(set(slots)) != 4:
            raise ValueError("Exactly four assigned RAID-member slots are required.")
        return tuple(devices)

    def _start_vhdx_batch(self, *, performance: bool, runs: int) -> None:
        if self._storage_job_active():
            return
        if runs not in (1, 3, 5):
            raise ValueError("Runs must be 1, 3, or 5.")
        try:
            devices = self._four_vhdx_devices(performance=performance)
        except (ValueError, SlotStoreError) as error:
            QMessageBox.warning(self, "VHDX batch unavailable", str(error))
            self._log("VHDX batch", str(error))
            return

        action = "performance test" if performance else "capability probe"
        warning = QMessageBox(self)
        warning.setIcon(QMessageBox.Icon.Warning)
        warning.setWindowTitle(f"VHDX batch {action}")
        warning.setText(f"Run a sequential {action} on all four RAID-member slots?")
        warning.setInformativeText(
            f"Each slot will run {runs} time(s). Each run creates one unique temporary "
            "8 GiB expandable VHDX inside .usb-array-manager-vhdx-test. It is attached, "
            "inspected, detached and deleted before the next run starts. Do not unplug "
            "a drive during its active run. Physical USB disks are never initialized, "
            "partitioned or formatted.\n\n"
            + (
                "Performance testing initializes and formats only the verified disposable "
                "virtual disk and benchmarks temporary files on both filesystems."
                if performance else "Capability-only probes do not create a filesystem."
            )
        )
        warning.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        warning.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if warning.exec() != QMessageBox.StandardButton.Yes:
            return
        self._vhdx_batch = _VhdxBatchState(tuple(devices), performance, runs)
        self._backend_tab.set_performance_batch_results({})
        self._backend_tab.set_probe_batch_summary([f"Batch {action} started."])
        self._backend_tab.batch_cancel_button.setVisible(True)
        self._backend_tab.batch_cancel_button.setEnabled(True)
        self._set_storage_controls_busy(True)
        self._operation_feedback.begin(f"VHDX batch {action}", popup=False)
        self._log("VHDX batch", f"Started {action}, {runs} run(s) per slot, sequentially.")
        self._start_next_vhdx_batch_step()

    def _start_vhdx_together(self) -> None:
        if self._storage_job_active():
            return
        try:
            devices = self._four_vhdx_devices()
        except (ValueError, SlotStoreError) as error:
            QMessageBox.warning(self, "Four-member validation unavailable", str(error))
            self._log("Four-member validation", str(error))
            return
        warning = QMessageBox(self)
        warning.setIcon(QMessageBox.Icon.Warning)
        warning.setWindowTitle("Validate 4 VHDXs Together")
        warning.setText("Create and attach four temporary 8 GiB expandable VHDXs together?")
        warning.setInformativeText(
            "One unique temporary file will be created on each member. All four remain "
            "attached for a shared identity and Storage Spaces eligibility check, then "
            "are detached and deleted. This test does not create a pool, filesystem or "
            "production VHDX, and runs no benchmarks. Do not unplug the drives.\n\n"
            + "\n".join(f"Slot {item.slot}: {item.model} — {', '.join(item.drive_letters)}" for item in devices)
        )
        warning.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        warning.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if warning.exec() != QMessageBox.StandardButton.Yes:
            return
        if self._probe_cleanup_blocked():
            return
        try:
            with bind_operation("vhdx.together") as operation_id:
                tokens = self._probe_cleanup_gate.begin_together(devices)
        except Exception as error:
            self._log("Four-member cleanup authorization", str(error))
            QMessageBox.warning(self, "Four-member validation blocked", str(error))
            self._update_cleanup_ui()
            return
        self._active_together_receipts = tokens
        self._selected_backend_name = self._vhdx_backend.name
        self._backend_tab.backend_selector.setCurrentText(self._selected_backend_name)
        self._together_thread = VhdxTogetherThread(devices, self)
        self._together_thread.operation_id = operation_id
        gate = self._probe_cleanup_gate
        self._together_thread.receipt_callback = lambda member: gate.update_together(tokens, member)
        self._together_thread.saved_plan = self._saved_raid10_plan
        self._together_thread.validation_finished.connect(self._vhdx_together_result)
        self._together_thread.validation_failed.connect(self._vhdx_together_failed)
        self._together_thread.progress.connect(self._backend_tab.set_batch_progress)
        self._together_thread.progress.connect(self._operation_feedback.update)
        self._together_thread.diagnostic.connect(lambda message: self._log("Four-member validation", message))
        self._together_thread.finished.connect(self._vhdx_together_finished)
        self._backend_tab.show_together_started()
        self._backend_tab.batch_cancel_button.setVisible(False)
        self._set_storage_controls_busy(True)
        self._operation_feedback.begin("Four-member 8 GiB validation")
        try:
            self._together_thread.start()
        except Exception as error:
            self._vhdx_together_failed(str(error))
            self._vhdx_together_finished()

    def _vhdx_together_result(self, result: VhdxTogetherResult) -> None:
        persistence_error = ""
        devices = self._together_thread.devices if self._together_thread is not None else ()
        plan = getattr(self._together_thread, "saved_plan", None)
        try:
            with bind_operation("vhdx.together", operation_id=getattr(self._together_thread, "operation_id", None)):
                self._probe_cleanup_gate.complete_together(self._active_together_receipts, result)
        except Exception as error:
            # Never publish READY before the cleanup outcome is durably saved.
            self._together_cleanup_blocker = f"Four-member cleanup outcome could not be saved: {error}"
            self._log("Four-member cleanup persistence", self._together_cleanup_blocker)
            result = replace(result, status="FAILED", explanation=self._together_cleanup_blocker)
        self._vhdx_backend.record_together(result, devices, plan)
        try:
            self._preparation_service.record_validation(list(devices), result)
            validation = self._preparation_service.store.load().get("validation")
            self._host_validation_at = validation["at"] if validation else None
        except Exception as error:
            self._host_validation_at = None
            persistence_error = str(error)
            self._log("Host preparation validation", str(error))
        try:
            ambiguous = self._slot_store.ambiguous_slots(self._connected_devices)
        except SlotStoreError:
            ambiguous = set()
        self._refresh_backend_assessments(ambiguous)
        self._backend_tab.set_together_result(result)
        self._backend_tab.set_batch_progress("Four-member validation finished; review cleanup results.")
        self._log("Four-member validation result", f"{result.status}: {result.explanation}")
        problems = [
            f"Slot {member.slot}: {member.vhdx_path} — {member.cleanup_status}; may remain attached={member.may_remain_attached}"
            for member in result.members
            if member.leftover_path or member.may_remain_attached or member.status == "CLEANUP FAILED"
        ]
        if problems:
            self._together_cleanup_blocker = (
                "Resolve these cleanup failures, then use read-only Recheck cleanup before further VHDX tests. Restart does not clear the block:\n"
                + "\n".join(problems)
            )
            QMessageBox.critical(self, "VHDX cleanup required", self._together_cleanup_blocker)
        self._update_cleanup_ui()
        self._operation_feedback.result(
            result.status == "READY" and not (self._cleanup_ui_reason or persistence_error),
            persistence_error or self._cleanup_ui_reason or result.explanation,
        )

    def _vhdx_together_failed(self, message: str) -> None:
        self._operation_feedback.result(False, message)
        self._vhdx_backend.record_together(None)
        try:
            ambiguous = self._slot_store.ambiguous_slots(self._connected_devices)
        except SlotStoreError:
            ambiguous = set()
        self._refresh_backend_assessments(ambiguous)
        self._together_cleanup_blocker = (
            "Unexpected validation error; cleanup remains blocked across restart. Review Logs / Details: " + message
        )
        self._log("Four-member validation error", self._together_cleanup_blocker)
        self._backend_tab.set_probe_batch_summary(["FAILED: " + self._together_cleanup_blocker])
        QMessageBox.warning(self, "Four-member validation failed", self._together_cleanup_blocker)
        self._update_cleanup_ui()

    def _vhdx_together_finished(self) -> None:
        if self._together_thread is not None:
            self._together_thread.deleteLater()
        self._together_thread = None
        self._set_storage_controls_busy(False)
        self._operation_feedback.finish()
        if self._closing:
            QTimer.singleShot(0, self.close)

    def _start_next_vhdx_batch_step(self) -> None:
        state = self._vhdx_batch
        if state is None or self._vhdx_thread is not None:
            return
        if state.stop_reason:
            self._finish_vhdx_batch()
            return
        if state.device_index >= len(state.devices):
            self._finish_vhdx_batch()
            return
        expected = state.devices[state.device_index]
        slot = expected.slot or 0
        if state.run_index >= state.runs:
            if state.performance:
                state.completed[slot] = (
                    len(state.current_results),
                    average_vhdx_comparisons(state.current_results),
                )
                self._backend_tab.set_performance_batch_results(state.completed)
            state.device_index += 1
            state.run_index = 0
            state.current_results = []
            QTimer.singleShot(0, self._start_next_vhdx_batch_step)
            return
        if state.cancelled or self._closing:
            self._finish_vhdx_batch()
            return
        try:
            device = self._batch_device(expected)
            if state.performance and not self._vhdx_performance_ready(device):
                raise ValueError("A successful capability probe for the current slot is required.")
        except (ValueError, SlotStoreError) as error:
            state.failures[slot] = str(error)
            self._log("VHDX batch error", f"Slot {slot}: {error}")
            state.device_index += 1
            state.run_index = 0
            state.current_results = []
            QTimer.singleShot(0, self._start_next_vhdx_batch_step)
            return
        action = "Testing performance" if state.performance else "Probing"
        self._backend_tab.set_batch_progress(
            f"{action} Slot {slot} ({state.device_index + 1} of {len(state.devices)}) "
            f"— run {state.run_index + 1} of {state.runs}"
        )
        if not self._launch_vhdx_thread(expected, state.performance):
            state.stop_reason = "Unresolved cleanup blocks this batch."
            self._finish_vhdx_batch()

    def _update_cleanup_ui(self):
        # Reconciliation may hold the state lock while Windows is inspected.
        # Keep its cached blocker visible until the worker has fully finished.
        if self._cleanup_thread is not None:
            return
        reason = "\n".join(filter(None, (
            self._probe_cleanup_gate.block_reason(), self._together_cleanup_blocker,
        )))
        self._cleanup_ui_reason = reason
        self._backend_tab.set_cleanup_blocker(reason)
        self._backend_tab.cleanup_recheck_button.setVisible(bool(reason))
        self._backend_tab.cleanup_recheck_button.setToolTip(reason)
        if reason:
            self._log("Temporary VHDX cleanup block", reason)
            self._backend_tab.set_batch_progress("Temporary probes blocked by unresolved cleanup. Recheck cleanup is read-only.")

    def _probe_cleanup_blocked(self):
        reason = self._probe_cleanup_gate.block_reason()
        if reason:
            self._update_cleanup_ui()
            QMessageBox.warning(self, "VHDX cleanup unresolved", reason)
        return bool(reason)

    def _recheck_probe_cleanup(self):
        page = self._backend_tab
        if self._cleanup_thread is not None:
            self._log("Cleanup reconciliation", "A cleanup check is already running; duplicate request ignored.")
            return
        if self._storage_job_active() or self._closing:
            page.set_cleanup_recheck_status(
                "Cleanup check not started: another operation is active or the application is closing.",
                "Wait for the active operation to finish, then use Recheck cleanup again.",
            )
            return
        # Existing generic background worker; the function performs only reads
        # of storage and an atomic update of the existing application state.
        def reconcile(report):
            report("Checking saved cleanup evidence and current storage observations…")
            try:
                return self._probe_cleanup_gate.reconcile(progress=report)
            except Exception as error:
                details = getattr(error, "details", "")
                if details and str(details) not in str(error):
                    raise RuntimeError(f"{error}\n\n{details}") from error
                raise

        self._cleanup_recheck_outcome = None
        thread = ProductionWorker("cleanup-recheck", reconcile, self)
        self._cleanup_thread = thread
        thread.progress.connect(self._cleanup_recheck_progress)
        thread.completed.connect(self._cleanup_rechecked)
        thread.failed.connect(self._cleanup_recheck_failed)
        thread.finished.connect(self._cleanup_recheck_finished)
        self._set_storage_controls_busy(True)
        self._operation_feedback.begin("Read-only cleanup check")
        page.set_cleanup_recheck_status(
            "Checking cleanup… You can continue browsing the other tabs.",
            "This check reads storage evidence. It does not detach, delete, format or repair storage. "
            "The saved cleanup block remains in place unless absence is proven.",
            running=True,
        )
        page.set_batch_progress("Read-only cleanup check running…")
        try:
            thread.start()
        except Exception as error:
            log_exception("Cleanup reconciliation", "Could not start the read-only cleanup worker.", error)
            self._cleanup_recheck_outcome = ("failed", f"Cleanup check could not start: {error}")
            self._cleanup_recheck_finished()

    def _cleanup_recheck_progress(self, progress):
        if self._cleanup_thread is not None:
            message = progress.get("message", "") if isinstance(progress, dict) else str(progress)
            self._backend_tab.cleanup_recheck_status.setText(message)
            self._operation_feedback.update(message)

    def _cleanup_rechecked(self, message):
        if self._cleanup_thread is not None:
            self._cleanup_recheck_outcome = ("completed", str(message))
            return
        # A legacy in-memory failure without a durable operation receipt cannot
        # be cleared merely because another operation's journal is clean.
        if self._active_together_receipts and not self._probe_cleanup_gate.block_reason():
            self._together_cleanup_blocker = ""
            self._active_together_receipts = None
        self._update_cleanup_ui()
        remaining = self._cleanup_ui_reason
        self._backend_tab.set_cleanup_recheck_status(
            "Cleanup check finished; unresolved evidence still blocks further probes."
            if remaining else "Cleanup check finished. The saved cleanup block is clear.",
            str(message) + ("\n\nRemaining evidence to resolve:\n" + remaining if remaining else ""),
        )
        self._backend_tab.set_batch_progress(message)
        self._log("Cleanup reconciliation", message)

    def _cleanup_recheck_failed(self, message):
        if self._cleanup_thread is not None:
            self._cleanup_recheck_outcome = ("failed", str(message))
            return
        self._update_cleanup_ui()
        details = str(message)
        if self._cleanup_ui_reason:
            details += "\n\nSaved cleanup evidence:\n" + self._cleanup_ui_reason
        details += (
            "\n\nNext step: review the reported evidence and Logs / Details. "
            "If the original identity cannot be proven, the artifact needs an exact ownership review "
            "before a separate recovery action. Repeating the check with unchanged evidence will keep the block. "
            "This read-only check does not detach or delete files."
        )
        self._backend_tab.set_cleanup_recheck_status(
            "Cleanup could not be verified. The safety block remains in place.", details,
        )
        self._backend_tab.set_batch_progress("Cleanup check finished — unresolved; see Read-only cleanup check.")
        self._log("Cleanup remains unresolved", message)

    def _cleanup_recheck_finished(self):
        thread, self._cleanup_thread = self._cleanup_thread, None
        if thread is None:
            return
        outcome, self._cleanup_recheck_outcome = self._cleanup_recheck_outcome, None
        thread.deleteLater()
        if outcome and outcome[0] == "completed":
            self._cleanup_rechecked(outcome[1])
        else:
            self._cleanup_recheck_failed(outcome[1] if outcome else "Cleanup worker ended without a verified result.")
        self._operation_feedback.result(
            bool(outcome and outcome[0] == "completed" and not self._cleanup_ui_reason),
            self._backend_tab.cleanup_recheck_status.text(),
        )
        self._set_storage_controls_busy(self._storage_job_active())
        self._operation_feedback.finish()
        if self._closing:
            QTimer.singleShot(0, self.close)

    def _record_vhdx_batch_run(self, result: VhdxProbeResult) -> None:
        state = self._vhdx_batch
        if state is None:
            return
        state.probe_results[result.slot] = result
        self._log(
            "VHDX batch run",
            f"Slot {result.slot}, run {state.run_index + 1}/{state.runs}: "
            f"{result.status}; cleanup: {result.cleanup_status}. "
            + (repr(result.benchmark) if result.benchmark is not None else result.explanation),
        )
        if result.benchmark is not None:
            item = result.benchmark
            self._log(
                "VHDX batch overhead",
                f"Slot {result.slot}, run {state.run_index + 1}: R/W/S "
                f"{item.read_overhead_percent:+.2f}% / {item.write_overhead_percent:+.2f}% / "
                f"{item.sustained_write_overhead_percent:+.2f}%.",
            )
        if result.leftover_path or result.cleanup_status.upper().startswith("FAILED"):
            state.stop_reason = f"Slot {result.slot}: cleanup failed; batch stopped."
        elif result.status == NEEDS_ADMINISTRATOR:
            state.stop_reason = "Administrator privileges are required; batch stopped."
        failed = bool(
            result.leftover_path
            or result.cleanup_status.upper().startswith("FAILED")
            or (state.performance and (result.status != SUPPORTED or result.benchmark is None))
        )
        if failed:
            state.failures[result.slot] = result.explanation
            state.device_index += 1
            state.run_index = 0
            state.current_results = []
        else:
            if result.benchmark is not None:
                state.current_results.append(result.benchmark)
            state.run_index += 1

    def _cancel_vhdx_batch(self) -> None:
        if self._vhdx_batch is None:
            return
        self._vhdx_batch.cancelled = True
        self._backend_tab.batch_cancel_button.setEnabled(False)
        self._backend_tab.set_batch_progress(
            "Cancellation requested — finishing the current run and cleanup first."
        )
        self._log("VHDX batch", "Cancellation requested between runs; current lifecycle will finish.")

    def _finish_vhdx_batch(self) -> None:
        state = self._vhdx_batch
        if state is None:
            return
        lines: list[str] = []
        for device in state.devices:
            slot = device.slot or 0
            result = state.probe_results.get(slot)
            if slot in state.failures:
                lines.append(f"Slot {slot}: FAILED — {state.failures[slot]}")
            elif state.performance and slot in state.completed:
                lines.append(f"Slot {slot}: {state.completed[slot][0]} performance run(s) averaged")
            elif not state.performance and result is not None:
                poolable = result.virtual_disk.can_pool if result.virtual_disk else None
                lines.append(f"Slot {slot}: {result.status} — CanPool={poolable}")
            else:
                lines.append(f"Slot {slot}: NOT COMPLETED")
        count = (
            len(state.completed) if state.performance
            else sum(result.status == SUPPORTED for result in state.probe_results.values())
        )
        lines.append(
            f"Overall: {count}/{len(state.devices)} "
            + ("performance results completed" if state.performance else "SUPPORTED")
        )
        if state.cancelled or self._closing:
            lines.append("Cancelled after the current run and cleanup.")
        if state.stop_reason:
            lines.append(state.stop_reason)
        self._backend_tab.set_probe_batch_summary(lines)
        self._backend_tab.set_batch_progress("Batch finished.")
        self._backend_tab.set_performance_batch_results(state.completed)
        self._backend_tab.batch_cancel_button.setVisible(False)
        self._vhdx_batch = None
        self._operation_feedback.result(
            count == len(state.devices) and not (state.cancelled or state.stop_reason or self._cleanup_ui_reason),
            "\n".join(lines),
        )
        self._operation_feedback.finish()
        self._set_storage_controls_busy(False)
        self._log("VHDX batch summary", "\n".join(lines))
        if self._closing:
            QTimer.singleShot(0, self.close)
        else:
            QMessageBox.information(self, "VHDX batch summary", "\n".join(lines))

    def _set_benchmark_results_on_models(self) -> None:
        self._model.set_benchmark_results(self._benchmark_results)
        self._benchmark_model.set_benchmark_results(self._benchmark_results)

    def _log(self, category: str, message: str) -> None:
        self._logs_tab.add_entry(category, message)

    def _start_benchmark(self, device: StorageDevice) -> None:
        if self._storage_job_active() or device.slot is None:
            return
        if not device.is_connected or not device.drive_letters:
            QMessageBox.warning(
                self,
                "Drive unavailable",
                "This slot does not currently have a mounted drive letter.",
            )
            return

        drive_letter = device.drive_letters[0]
        root = Path(f"{drive_letter}\\")
        try:
            free_bytes = check_benchmark_target(root, self._benchmark_settings)
        except BenchmarkSafetyError as error:
            QMessageBox.warning(self, "Benchmark safety check", str(error))
            return

        warning = QMessageBox(self)
        warning.setIcon(QMessageBox.Icon.Warning)
        warning.setWindowTitle(f"Benchmark Slot {device.slot}")
        warning.setText("This benchmark will write data to the USB drive.")
        warning.setInformativeText(
            "A 1 GiB temporary file will be created on the mounted filesystem, "
            "read back, and deleted. Do not unplug the drive during the test.\n\n"
            f"Target: {drive_letter} ({free_bytes / 1024**3:.2f} GiB free)"
        )
        warning.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        warning.setDefaultButton(QMessageBox.StandardButton.Cancel)
        random_checkbox = QCheckBox("Include lightweight random 4K test")
        warning.setCheckBox(random_checkbox)
        if warning.exec() != QMessageBox.StandardButton.Yes:
            self._log(
                "Benchmark",
                f"Slot {device.slot} benchmark was not started; confirmation was cancelled.",
            )
            return

        self._launch_benchmark_thread(
            device,
            random_checkbox.isChecked(),
        )

    def _launch_benchmark_thread(
        self,
        device: StorageDevice,
        include_random_4k: bool,
    ) -> None:
        if device.slot is None or not device.drive_letters:
            raise ValueError("A connected assigned slot with a drive letter is required.")
        drive_letter = device.drive_letters[0]
        root = Path(f"{drive_letter}\\")
        self._benchmark_thread = BenchmarkThread(
            root,
            device.slot,
            drive_letter,
            self._benchmark_settings,
            include_random_4k,
            self,
            device=device,
        )
        self._benchmark_thread.progress_changed.connect(self._show_benchmark_progress)
        self._benchmark_thread.benchmark_succeeded.connect(
            self._benchmark_succeeded
        )
        self._benchmark_thread.benchmark_failed.connect(self._benchmark_failed)
        self._benchmark_thread.benchmark_cancelled.connect(
            self._benchmark_cancelled
        )
        self._benchmark_thread.finished.connect(self._benchmark_finished)
        self._progress.setValue(0)
        self._progress.setVisible(True)
        self._cancel_benchmark_button.setVisible(True)
        self._set_storage_controls_busy(True)
        if self._benchmark_batch is None:
            self._operation_feedback.begin(f"Benchmark Slot {device.slot}", popup=False)
        self._benchmarks_tab.status.setStyleSheet("")
        if self._benchmark_batch is None:
            self._benchmarks_tab.status.setText(
                f"Starting benchmark for Slot {device.slot}…"
            )
        self._log(
            "Benchmark",
            f"Started Slot {device.slot} on {drive_letter}; temporary-file safety checks passed.",
        )
        self._benchmark_thread.start()

    def _start_benchmark_batch(self, runs: int) -> None:
        if self._storage_job_active():
            return
        if runs not in (1, 3, 5):
            raise ValueError("Runs must be 1, 3, or 5.")
        devices = tuple(
            sorted(
                (
                    item
                    for item in self._model.devices()
                    if item.slot is not None and item.is_connected
                ),
                key=lambda item: item.slot or 0,
            )
        )
        if not devices:
            QMessageBox.warning(
                self,
                "Benchmark All",
                "No connected assigned slots are available.",
            )
            return

        warning = QMessageBox(self)
        warning.setIcon(QMessageBox.Icon.Warning)
        warning.setWindowTitle("Benchmark all connected assigned slots")
        warning.setText("This batch benchmark will write temporary data sequentially.")
        warning.setInformativeText(
            f"{len(devices)} slot(s) will run {runs} time(s) each. Only one USB drive "
            "is benchmarked at a time. Every run uses the existing 1 GiB temporary-file "
            "safety checks and cleanup path. Do not unplug a drive during its active run."
            + "\n\nTargets:\n"
            + "\n".join(
                f"Slot {item.slot}: {item.model or 'USB device'} — "
                f"{', '.join(item.drive_letters) or 'No drive letter'}"
                for item in devices
            )
        )
        warning.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        warning.setDefaultButton(QMessageBox.StandardButton.Cancel)
        random_checkbox = QCheckBox("Include lightweight random 4K test")
        warning.setCheckBox(random_checkbox)
        if warning.exec() != QMessageBox.StandardButton.Yes:
            self._log("Benchmark batch", "Batch confirmation was cancelled.")
            return

        self._benchmark_batch = _BenchmarkBatchState(
            devices=devices,
            runs=runs,
            include_random_4k=random_checkbox.isChecked(),
        )
        self._operation_feedback.begin("Benchmark all slots", popup=False)
        self._set_storage_controls_busy(True)
        self._progress.setVisible(True)
        self._cancel_benchmark_button.setVisible(True)
        self._log(
            "Benchmark batch",
            f"Started {len(devices)} slot(s), {runs} run(s) per slot; sequential execution enforced.",
        )
        self._start_next_benchmark_batch_step()

    def _start_next_benchmark_batch_step(self) -> None:
        state = self._benchmark_batch
        if state is None or self._benchmark_thread is not None:
            return
        if state.device_index >= len(state.devices):
            self._finish_benchmark_batch(cancelled=state.cancelled)
            return

        device = state.devices[state.device_index]
        slot = device.slot
        if slot is None:
            state.device_index += 1
            self._start_next_benchmark_batch_step()
            return

        if state.run_index >= state.runs:
            try:
                self._batch_device(device)
            except (ValueError, SlotStoreError) as error:
                self._fail_current_benchmark_batch_slot(str(error))
                return
            averaged = average_benchmark_results(state.current_results)
            state.completed[slot] = averaged
            self._save_benchmark_result(averaged)
            self._set_benchmark_results_on_models()
            self._install_benchmark_buttons()
            self._log(
                "Benchmark batch",
                f"Slot {slot} average across {averaged.run_count} run(s): read "
                f"{averaged.sequential_read_mbps:.1f}, write "
                f"{averaged.sequential_write_mbps:.1f}, sustained "
                f"{averaged.sustained_write_mbps:.1f} MB/s; {averaged.qualification}.",
            )
            state.device_index += 1
            state.run_index = 0
            state.current_results = []
            self._start_next_benchmark_batch_step()
            return

        if state.cancelled or state.stop_reason or self._closing:
            self._finish_benchmark_batch(cancelled=state.cancelled or self._closing)
            return

        ordinal = state.device_index + 1
        run_number = state.run_index + 1
        self._benchmarks_tab.status.setStyleSheet("")
        self._benchmarks_tab.status.setText(
            f"Benchmarking Slot {slot} of {len(state.devices)} — run "
            f"{run_number} of {state.runs}"
        )
        if not device.drive_letters:
            self._fail_current_benchmark_batch_slot(
                "No mounted drive letter is available."
            )
            return
        root = Path(f"{device.drive_letters[0]}\\")
        try:
            self._batch_device(device)
            check_benchmark_target(root, self._benchmark_settings)
        except (BenchmarkSafetyError, ValueError, SlotStoreError) as error:
            self._fail_current_benchmark_batch_slot(str(error))
            return
        self._log(
            "Benchmark batch",
            f"Slot {slot}, run {run_number}/{state.runs} started "
            f"({ordinal}/{len(state.devices)} slots).",
        )
        self._launch_benchmark_thread(device, state.include_random_4k)

    def _fail_current_benchmark_batch_slot(self, message: str, *, schedule: bool = True) -> None:
        state = self._benchmark_batch
        if state is None:
            return
        device = state.devices[state.device_index]
        slot = device.slot or 0
        state.failures[slot] = message
        self._log("Benchmark batch error", f"Slot {slot}: {message}")
        state.device_index += 1
        state.run_index = 0
        state.current_results = []
        if schedule:
            QTimer.singleShot(0, self._start_next_benchmark_batch_step)

    def _finish_benchmark_batch(self, *, cancelled: bool) -> None:
        state = self._benchmark_batch
        if state is None:
            return
        lines = [
            *(
                f"Slot {slot}: {result.qualification} — {result.run_count} run(s) averaged"
                for slot, result in sorted(state.completed.items())
            ),
            *(
                f"Slot {slot}: FAILED — {message}"
                for slot, message in sorted(state.failures.items())
            ),
            *(
                f"Slot {device.slot}: NOT COMPLETED — previous result retained"
                for device in state.devices
                if device.slot not in state.completed and device.slot not in state.failures
            ),
        ]
        heading = "Benchmark batch cancelled" if cancelled else "Benchmark batch complete"
        summary = "\n".join(lines) or "No slots completed."
        if state.stop_reason:
            summary += f"\n{state.stop_reason}"
        self._benchmark_batch = None
        self._operation_feedback.result(
            not (cancelled or state.failures or state.stop_reason) and len(state.completed) == len(state.devices),
            summary,
        )
        self._operation_feedback.finish()
        self._progress.setVisible(False)
        self._cancel_benchmark_button.setVisible(False)
        self._cancel_benchmark_button.setEnabled(True)
        self._set_storage_controls_busy(False)
        self._benchmarks_tab.status.setStyleSheet("" if not state.failures else "color: #9a6700;")
        self._benchmarks_tab.status.setText(
            f"{heading}: {len(state.completed)} succeeded, {len(state.failures)} failed."
        )
        self._benchmarks_tab.status.setToolTip(summary)
        self._set_benchmark_results_on_models()
        self._install_benchmark_buttons()
        self._rebuild_raid_workspace()
        self._log("Benchmark batch", f"{heading}. {summary.replace(chr(10), '; ')}")
        if self._closing:
            QTimer.singleShot(0, self.close)
        else:
            QMessageBox.information(self, heading, summary)

    def _show_benchmark_progress(self, percent: int, message: str) -> None:
        self._progress.setValue(percent)
        self._benchmarks_tab.status.setStyleSheet("")
        state = self._benchmark_batch
        if state is None:
            self._benchmarks_tab.status.setText(message)
            self._operation_feedback.update(message, percent)
            return
        if state.cancelled:
            return
        device = state.devices[state.device_index]
        self._benchmarks_tab.status.setText(
            f"Benchmarking Slot {device.slot} of {len(state.devices)} — run "
            f"{state.run_index + 1} of {state.runs}: {message}"
        )
        self._operation_feedback.update(self._benchmarks_tab.status.text(), percent)

    def _cancel_benchmark(self) -> None:
        if self._benchmark_batch is not None:
            self._benchmark_batch.cancelled = True
            self._cancel_benchmark_button.setEnabled(False)
            self._benchmarks_tab.status.setText(
                "Cancellation requested — finishing the current run and cleanup first."
            )
            self._log("Benchmark batch", "Cancellation requested between runs.")
            return
        if self._benchmark_thread is None:
            return
        self._benchmark_thread.cancel()
        self._cancel_benchmark_button.setEnabled(False)
        self._benchmarks_tab.status.setText(
            "Cancelling safely and deleting the temporary file…"
        )
        self._log("Benchmark", "Cancellation requested; cleanup is in progress.")

    def _benchmark_succeeded(self, result: BenchmarkResult) -> None:
        state = self._benchmark_batch
        if state is not None:
            state.current_results.append(result)
            state.run_index += 1
            self._log(
                "Benchmark batch run",
                f"Slot {result.slot}, run {state.run_index}/{state.runs}: {result.to_dict()}",
            )
            return
        self._save_benchmark_result(result)
        self._operation_feedback.result(True, f"Slot {result.slot}: benchmark complete")
        self._set_benchmark_results_on_models()
        self._benchmarks_tab.status.setText(
            f"Slot {result.slot}: {result.qualification} — benchmark complete"
        )
        self._log(
            "Benchmark",
            f"Slot {result.slot} completed with {result.qualification}; "
            f"read {result.sequential_read_mbps:.1f} MB/s, sustained write "
            f"{result.sustained_write_mbps:.1f} MB/s.",
        )
        self._rebuild_raid_workspace()

        random_text = ""
        if result.random_4k_read_iops is not None:
            random_text = (
                f"\nRandom 4K read: {result.random_4k_read_iops:.0f} IOPS"
                f"\nRandom 4K write: {result.random_4k_write_iops:.0f} IOPS"
            )
        QMessageBox.information(
            self,
            f"Slot {result.slot} benchmark complete",
            f"Qualification: {result.qualification}\n"
            f"Sequential read: {result.sequential_read_mbps:.1f} MB/s\n"
            f"Sequential write: {result.sequential_write_mbps:.1f} MB/s\n"
            f"Burst write: {result.burst_write_mbps:.1f} MB/s\n"
            f"Sustained write: {result.sustained_write_mbps:.1f} MB/s"
            f"{random_text}",
        )

    def _save_benchmark_result(self, result: BenchmarkResult) -> None:
        self._benchmark_results[result.slot] = result
        try:
            self._benchmark_store.save(result)
        except BenchmarkStoreError as error:
            self._log("Benchmark results", str(error))
            QMessageBox.warning(self, "Could not save benchmark result", str(error))

    def _benchmark_failed(self, message: str) -> None:
        if self._benchmark_batch is not None:
            if "cleanup" in message.lower() or "could not be deleted" in message.lower():
                self._benchmark_batch.stop_reason = (
                    "Temporary benchmark cleanup failed; batch stopped."
                )
            self._fail_current_benchmark_batch_slot(message, schedule=False)
            return
        self._benchmarks_tab.status.setStyleSheet("color: #b00020;")
        self._benchmarks_tab.status.setText(
            "Benchmark failed; temporary-file cleanup was attempted."
        )
        self._log("Benchmark error", message)
        self._operation_feedback.result(False, message)
        QMessageBox.warning(self, "Benchmark failed", message)

    def _benchmark_cancelled(self) -> None:
        if self._benchmark_batch is not None:
            self._benchmark_batch.cancelled = True
            return
        self._benchmarks_tab.status.setStyleSheet("")
        self._benchmarks_tab.status.setText(
            "Benchmark cancelled; temporary file deleted."
        )
        self._log("Benchmark", "Benchmark cancelled; temporary file deleted.")
        self._operation_feedback.result(False, "Benchmark cancelled; temporary file deleted.")

    def _benchmark_finished(self) -> None:
        thread = self._benchmark_thread
        self._benchmark_thread = None
        if thread is not None:
            thread.deleteLater()
        if self._benchmark_batch is not None:
            QTimer.singleShot(0, self._start_next_benchmark_batch_step)
            return
        self._progress.setVisible(False)
        self._cancel_benchmark_button.setVisible(False)
        self._cancel_benchmark_button.setEnabled(True)
        self._set_storage_controls_busy(False)
        self._operation_feedback.finish()
        if self._closing:
            QTimer.singleShot(0, self.close)

    def _scan_finished(self) -> None:
        thread = self._scan_thread
        self._scan_thread = None
        background = self._scan_background
        self._scan_background = False
        if not background:
            self._backend_tab.host_preparation.set_scanning(False)
            self._backend_tab.storage_deployment.set_busy(self._storage_job_active())
            self._backend_tab.array_recovery.set_busy(self._storage_job_active())
            self._backend_tab.production_vhdx.set_busy(self._storage_job_active(), scanning=False)
        self._refresh_button.setEnabled(not self._storage_job_active())
        if thread is not None:
            thread.deleteLater()
        if self._closing:
            QTimer.singleShot(0, self.close)
        elif self._rescan_requested:
            QTimer.singleShot(0, self._poll_inventory)
        else:
            self._maybe_inspect_production()

    def _remove_native_event_filter(self) -> None:
        if not self._native_filter_installed:
            return

        application = QApplication.instance()
        if application is not None:
            application.removeNativeEventFilter(self._device_event_filter)
        self._native_filter_installed = False

    def closeEvent(self, event: QCloseEvent) -> None:
        scan_running = self._scan_thread is not None and self._scan_thread.isRunning()
        log_event("Application", f"Close requested; active storage worker={self._storage_job_active()}; inventory scan={scan_running}")
        safety_event("application_close", result="requested",
                     details={"storage_worker": self._storage_job_active(), "inventory_scan": scan_running})
        if scan_running or self._storage_job_active():
            self._closing = True
            self._device_change_timer.stop()
            self._reconciliation_timer.stop()
            self._remove_native_event_filter()
            if self._benchmark_batch is not None:
                self._benchmark_batch.cancelled = True
            elif self._benchmark_thread is not None:
                self._benchmark_thread.cancel()
            if self._vhdx_batch is not None:
                self._vhdx_batch.cancelled = True
            elif self._vhdx_thread is not None:
                self._vhdx_thread.cancel()
            if self._together_thread is not None:
                self._together_thread.cancel()
            if self._cleanup_thread is not None:
                self._status.setText("Waiting for the read-only cleanup check to finish…")
                self._benchmarks_tab.status.setText("Read-only cleanup inspection is finishing; no files are being deleted.")
            elif self._connection_thread is not None or self._connection_review_active:
                self._status.setText("Waiting for drive connection review to finish…")
            elif scan_running and not self._storage_job_active():
                self._status.setText("Waiting for the read-only inventory check to finish…")
                self._benchmarks_tab.status.setText("The inventory check is finishing.")
            else:
                self._status.setText("Waiting for production verification/detach; persistent files will be retained…" if self._production_thread else "Waiting for host preparation to finish safely…" if self._host_thread else "Finishing safely and deleting temporary files…")
                self._benchmarks_tab.status.setText(
                    "Finishing safely and deleting temporary files…"
                )
            event.ignore()
            safety_event("application_close", result="deferred",
                         details={"storage_worker": self._storage_job_active(), "inventory_scan": scan_running})
            return
        self._remove_native_event_filter()
        safety_event("application_close", result="accepted")
        event.accept()


def _inventory_signature(devices: list[StorageDevice]) -> tuple:
    return tuple(
        (
            device.slot,
            device.model,
            device.serial_number,
            device.capacity_bytes,
            device.drive_letters,
            device.device_path,
            device.pnp_device_id,
            device.storage_unique_id,
            device.container_id,
            device.health_status,
            device.is_connected,
            validation_fingerprint(device),
        )
        for device in devices
    )


def _device_identity(device: StorageDevice) -> str:
    return (
        device.storage_unique_id
        or device.container_id
        or device.pnp_device_id
        or device.device_path
        or ""
    )
