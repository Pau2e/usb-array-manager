from __future__ import annotations

import json
from usb_array_manager.services.production_planning import gib
from usb_array_manager.services.application_logging import bind_operation, log_event, log_exception

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QGridLayout,
    QVBoxLayout,
    QWidget,
)

from usb_array_manager.services.production_vhdx import (
    PHRASE,
    VERIFY_PHRASE,
    RESUME_PHRASE,
    ProductionConfirmation,
    ProductionResumeConfirmation,
    ProductionResumeReview,
    NEW_SET_PHRASE,
    ProductionNewSetReview,
    ProductionNewSetConfirmation,
)


class ProductionWorker(QThread):
    completed = Signal(object)
    failed = Signal(str)
    progress = Signal(object)

    def __init__(self, operation, function, parent=None, *, status_provider=None):
        super().__init__(parent)
        self.operation, self.function = operation, function
        self.status_provider = status_provider

    def report(self, message):
        snapshot = None
        if self.status_provider:
            try:
                snapshot = self.status_provider()
            except Exception as error:
                log_exception("Production worker", f"{self.operation}: progress snapshot unavailable; operation will not be replayed.", error)
        log_event("Production worker", f"{self.operation}: progress={message}; manifest={snapshot!r}")
        self.progress.emit(dict(message=message, manifest=snapshot))

    def run(self):
        with bind_operation("cleanup.recheck" if self.operation == "cleanup-recheck" else f"production.{self.operation}"):
            self._run_action()

    def _run_action(self):
        log_event("Production worker", f"Started: {self.operation}")
        try:
            result = self.function(self.report)
        except Exception as error:
            log_exception("Production worker", f"Failed: {self.operation}", error)
            self.failed.emit(str(error))
        else:
            log_event("Production worker", f"Completed: {self.operation}; result={result!r}")
            self.completed.emit(result)


class ProductionConfirmationDialog(QDialog):
    def __init__(self, review, parent=None, *, verification=False):
        super().__init__(parent)
        self.review = review
        if verification:
            review = (str(review) + "\n\nConfirmation authorizes temporary attachment of the four proven owned files, identity/CanPool verification and detach of session-owned attachments. Persistent files are retained.")
        self.resume = isinstance(review, ProductionResumeReview)
        self.new_set = isinstance(review, ProductionNewSetReview)
        self.required_phrase = (
            NEW_SET_PHRASE if self.new_set else RESUME_PHRASE if self.resume else VERIFY_PHRASE if verification else PHRASE
        )
        self.setWindowTitle(
            "Start a new production set" if self.new_set else "Resume production VHDX creation"
            if self.resume
            else "Verify owned production VHDXs"
            if verification
            else "Create persistent production VHDX files"
        )
        self.resize(760, 620)
        layout = QVBoxLayout(self)
        warning = QLabel(
            "Keeps the old manifest in history and creates four new generation paths." if self.new_set else "Preserves all proven existing files. Creates ONLY reviewed missing members, then verifies and detaches all four."
            if self.resume
            else "Temporarily attach and verify four owned production VHDXs, then detach them."
            if verification
            else "Creates four PERSISTENT dynamically expanding VHDX files. Partial results are retained on failure."
        )
        warning.setWordWrap(True)
        layout.addWidget(warning)
        layout.addWidget(
            QLabel(
                "File creation/verification only. Storage Spaces, disk initialization and formatting are NOT authorized."
            )
        )
        details = QPlainTextEdit(review if verification else review.describe())
        details.setReadOnly(True)
        layout.addWidget(details, 1)
        layout.addWidget(QLabel("Type exactly: " + self.required_phrase))
        self.phrase = QLineEdit()
        layout.addWidget(self.phrase)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.execute_button = buttons.addButton(
            "Create new production set" if self.new_set else "Resume missing production files"
            if self.resume
            else "Verify owned files"
            if verification
            else "Create four production VHDX files",
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self.execute_button.setEnabled(False)
        self.execute_button.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        self.phrase.textChanged.connect(
            lambda text: self.execute_button.setEnabled(text == self.required_phrase)
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def confirmation(self):
        return (
            ProductionNewSetConfirmation if self.new_set else ProductionResumeConfirmation if self.resume else ProductionConfirmation
        )(self.review, self.phrase.text())


class ProductionVhdxPage(QWidget):
    review_requested = Signal()
    new_set_requested = Signal()
    resume_requested = Signal()
    inspect_requested = Signal()
    verify_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._busy = False
        self._deployment_lock = ""
        self._scanning = False
        self._eligible = False
        self._hosts_ready = False
        self.snapshot = {
            "state": "NOT CREATED",
            "created": 0,
            "verified": 0,
            "detached": 0,
        }
        layout = QVBoxLayout(self)
        self.prerequisites = QLabel(
            "Production prerequisites: waiting for current host/temporary validation evidence."
        )
        self.prerequisites.setWordWrap(True)
        layout.addWidget(self.prerequisites)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.raw_manifest = QPlainTextEdit()
        self.raw_manifest.setReadOnly(True)
        self.detail_tabs = QTabWidget()
        self.detail_tabs.addTab(self.details, "Production members / status")
        self.detail_tabs.addTab(self.raw_manifest, "Manifest (read-only)")
        layout.addWidget(self.detail_tabs, 1)
        actions = QGridLayout()
        self.create_button = QPushButton("Review production VHDX file creation…")
        self.resume_button = QPushButton("Resume production VHDX creation…")
        self.inspect_button = QPushButton("Inspect production files (read-only)")
        self.verify_button = QPushButton("Review owned production verification…")
        self.new_set_button = QPushButton("Review new production set (keep history)…")
        for index, button in enumerate(
            (
                self.create_button,
                self.resume_button,
                self.inspect_button,
                self.verify_button,
                self.new_set_button,
            )
        ):
            actions.addWidget(button, index // 2, index % 2)
        layout.addLayout(actions)
        self.create_button.clicked.connect(self.review_requested.emit)
        self.resume_button.clicked.connect(self.resume_requested.emit)
        self.new_set_button.clicked.connect(self.new_set_requested.emit)
        self.inspect_button.clicked.connect(self.inspect_requested.emit)
        self.verify_button.clicked.connect(self.verify_requested.emit)
        self.progress = QLabel(
            "No production action started. Creation always requires review and typed confirmation."
        )
        self.progress.setWordWrap(True)
        layout.addWidget(self.progress)
        future = QLabel(
            "Storage Spaces pool / mirror / NTFS volume: use the Storage Spaces deployment tab.\n"
            "Deployment requires a separate exact plan and typed confirmation.\n"
            "Startup auto-attach: NOT IMPLEMENTED"
        )
        future.setWordWrap(True)
        layout.addWidget(future)
        self.set_snapshot(self.snapshot)

    def set_prerequisites(self, eligible, reason, *, hosts_ready=None):
        self._eligible = eligible
        self._hosts_ready = eligible if hosts_ready is None else hosts_ready
        self.prerequisites.setText(
            "Production prerequisites: "
            + ("READY — " if eligible else "BLOCKED — ")
            + reason
        )
        self._update()

    def set_snapshot(self, value):
        old_manifest = self.snapshot.get("manifest") or {}
        manifest = value.get("manifest") or {}
        if (
            manifest
            and manifest.get("generation") == old_manifest.get("generation")
            and len(manifest.get("events", [])) < len(old_manifest.get("events", []))
        ):
            return  # An older queued worker report must not regress member creation.
        if manifest and not value.get("inspection_complete"):
            recorded = sum(
                bool(m.get("ownership") and m.get("created_at"))
                for m in manifest.get("members", {}).values()
            )
            value = dict(value, created=recorded, recorded_created=recorded)
        self.snapshot = value
        count_label = (
            "currently owned files proven"
            if value.get("inspection_complete")
            else "creation records (current inspection pending)"
            if manifest
            else "production VHDXs created / found"
        )
        self.summary.setText(
            f"Production state: {value['state']}\nCreation records unavailable; human review required."
            if value.get("records_unavailable") else
            f"Production state: {value['state']}\n{value.get('created', 0)}/4 creation records; "
            "live pooled ownership and attachment are checked in Storage Spaces deployment."
            if self._deployment_lock else
            f"Production state: {value['state']}\n{value.get('created', 0)}/4 {count_label}; "
            f"{value.get('verified', 0)}/4 verified this session; {value.get('detached', 0)}/4 detached cleanly / observed detached"
        )
        manifest = value.get("manifest", {})
        lines = [value.get("message", "")]
        if manifest.get("previous_manifest"):
            lines.append("Previous generation retained in manifest history: "
                         + str(manifest["previous_manifest"].get("generation")))
        for slot, member in sorted(manifest.get("members", {}).items()):
            observation = (value.get("file_observations") or {}).get(slot)
            recorded = bool(member.get("ownership") and member.get("created_at"))
            status = (
                observation["status"]
                if observation
                else "CREATED (manifest record; current file check pending)"
                if recorded
                else "NOT CREATED (manifest record; current file check pending)"
            )
            virtual = member.get("virtual_identity") or {}
            ownership = member.get("ownership") or {}
            host = member.get("host_key") or {}
            lines += [
                "",
                f"Slot {slot}: {status}",
                f"Recorded operation state: {member.get('state', 'UNKNOWN')}",
                f"Current file decision: {(observation or {}).get('reason', 'Use deployment inspection for pooled ownership' if self._deployment_lock else 'No mismatch observed' if observation else 'Inspection pending')}",
                f"Physical host serial: {host.get('serial', 'UNPROVEN')}",
                f"Physical host identity: {host.get('physical', {})}",
                f"Authoritative host volume: {member.get('host_volume')}",
                f"Persistent file: {member.get('path')}",
                f"Logical size: {gib(member.get('logical_bytes'))}",
                f"Created: {member.get('created_at') or 'NOT PROVEN'}",
                f"VHDX identity: {ownership.get('image_id') or 'NOT PROVEN'}",
                f"Virtual disk identity: {virtual.get('physical_unique_id') or 'NOT VERIFIED'}",
                f"Last recorded CanPool: {virtual.get('can_pool', 'NOT VERIFIED')}; recorded detach: {member.get('detach')}",
            ]
        self.details.setPlainText("\n".join(lines))
        self.raw_manifest.setPlainText(
            "Manifest unavailable: " + value.get("message", "Human review required.")
            if value.get("records_unavailable") else json.dumps(manifest, indent=2, sort_keys=True)
        )
        self._update()

    def set_busy(self, busy, *, scanning=False):
        self._busy, self._scanning = busy, scanning
        self._update()

    def set_deployment_lock(self, reason):
        self._deployment_lock = reason
        self.inspect_button.setText(
            "Inspect deployed members (read-only)" if reason else "Inspect production files (read-only)"
        )
        self._update()

    def working(self, operation):
        self.set_busy(True)
        self.progress.setText(
            {
                "review": "Rechecking hosts, recalculating size and checking all four collisions…",
                "review_resume": "Re-proving existing file ownership, missing targets and common size for resume…",
                "review_new_set": "Checking previous paths, history and new generation targets…",
                "resume": "Resuming ONLY missing production files… existing members are preserved.",
                "create": "Creating production VHDX files… persistent results are retained on failure.",
                "inspect": "Inspecting manifest, hosts and file identities (read-only)…",
                "verify": "Attaching exact owned production files for simultaneous verification…",
            }[operation]
        )

    def _update(self):
        available = not (self._busy or self._scanning)
        writable = available and not self._deployment_lock
        self.new_set_button.setEnabled(
            writable and self._eligible and bool(self.snapshot.get("manifest"))
            and (not self.snapshot.get("inspection_complete", False) or not self.snapshot.get("created"))
        )
        self.create_button.setEnabled(
            writable and self._eligible and self.snapshot["state"] == "NOT CREATED"
        )
        self.inspect_button.setEnabled(available)
        self.resume_button.setEnabled(
            writable
            and self._eligible
            and self.snapshot.get("resume_available", False)
        )
        self.verify_button.setEnabled(
            writable
            and self.snapshot.get(
                "verification_available", self.snapshot["state"] in {"READY", "STALE"}
            )
            and self.snapshot.get("created") == 4
            and self._hosts_ready
        )

    def preview(self):
        if self.snapshot.get("state") == "READY" and self.snapshot.get("verified") == 4:
            return (
                "\n\nCOMPLETED THIS SESSION: host NTFS/GUID revalidation, recalculated production sizing, "
                "4/4 persistent production VHDX creation, exact identity/CanPool verification, clean detach.\n"
                "NEXT FUTURE STAGE (PREVIEW ONLY): explicitly attach the owned files, revalidate identities, "
                "build the exact verified physical-disk collection, then review Storage Spaces pool/two-way mirror creation.\n"
                "Do not recreate existing production files. Pool, final disk/filesystem and startup auto-attach are NOT IMPLEMENTED."
            )
        return (
            "\n\nProduction VHDX files: "
            + self.snapshot.get("state", "UNKNOWN")
            + "; "
            + self.snapshot.get("message", "")
        )

    def render_preview(self, base):
        if not self.snapshot.get("created"):
            return base + self.preview()
        marker = "Storage Spaces creation — FUTURE STORAGE MODIFICATION"
        future = (
            base[base.index(marker) :]
            if marker in base
            else "Storage Spaces pool/two-way mirror: FUTURE PREVIEW ONLY."
        )
        return (
            "PREVIEW ONLY — FUTURE DEPLOYMENT NOT EXECUTED\nProduction deployment: PREVIEW ONLY\n"
            f"PERSISTENT PRODUCTION FILES EXIST: {self.snapshot['created']}/4 — DO NOT RECREATE OR OVERWRITE.\n"
            + self.preview()
            + "\n\n"
            + future
        )
