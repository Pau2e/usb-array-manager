"""Review, explicit authorization and durable deployment status."""

import json

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from usb_array_manager.services.storage_deployment import DeploymentConfirmation
from usb_array_manager.services.storage_layout import layout_for_mode, layout_for_plan
from usb_array_manager.services.deployment_attachments import AttachmentConfirmation
from usb_array_manager.services.deployment_attachment_resume import AttachmentResumeConfirmation
from usb_array_manager.services.deployment_log_recovery import LogRecoveryConfirmation


class DeploymentDialog(QDialog):
    def __init__(self, review, parent=None):
        super().__init__(parent)
        self.review = review
        finishing = bool(review.payload.get("finalization"))
        revised = bool(review.payload.get("revision"))
        continuing = bool(review.payload.get("continuation") or revised)
        simple = review.payload.get("geometry", {}).get("resiliency") == "Simple"
        self.setWindowTitle("Authorize existing pool continuation" if continuing else "Authorize Storage Spaces deployment")
        if simple:
            self.setWindowTitle("Authorize RAID0 / Simple continuation" if continuing else "Authorize RAID0 / Simple deployment")
        if revised:
            self.setWindowTitle("Authorize revised 48 GiB mirror plan")
        if finishing:
            self.setWindowTitle("Authorize finishing verified mirror setup")
        self.resize(800, 650)
        layout = QVBoxLayout(self)
        description = QPlainTextEdit(review.describe())
        description.setReadOnly(True)
        layout.addWidget(description, 1)
        self.acknowledge = QCheckBox(
            "I authorize the verified existing pool, new mirror, partition and NTFS format."
            if continuing else "I authorize the listed four members, new pool, mirror, partition and NTFS format."
        )
        if simple:
            self.acknowledge.setText(
                "I authorize the listed members, " + ("verified existing pool" if continuing else "new pool")
                + ", RAID0 / Simple virtual disk, partition and NTFS format. One member failure can lose the array."
            )
        layout.addWidget(self.acknowledge)
        if revised:
            self.acknowledge.setText("I authorize the revised 48 GiB size, verified existing pool, new mirror, partition and NTFS format.")
        if finishing:
            self.acknowledge.setText(
                "I authorize GPT initialization, a new partition and NTFS format on this exact existing mirror."
            )
        self.acknowledge.setChecked(False)
        layout.addWidget(QLabel("Type exactly " + review.phrase))
        self.phrase = QLineEdit()
        layout.addWidget(self.phrase)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.execute = buttons.addButton(
            "Finish setup and format NTFS" if finishing else
            "Continue and format RAID0 / Simple" if simple and continuing else
            "Deploy and format RAID0 / Simple" if simple else
            "Continue and format the new mirror" if continuing else "Deploy and format the new mirror",
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self.execute.setAutoDefault(False)
        self.execute.setEnabled(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        self.phrase.textChanged.connect(self._validate)
        self.acknowledge.toggled.connect(self._validate)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _validate(self):
        self.execute.setEnabled(
            self.acknowledge.isChecked() and self.phrase.text() == self.review.phrase
        )

    def confirmation(self):
        if not self.acknowledge.isChecked():
            raise ValueError("Explicit deployment acknowledgement is required.")
        return DeploymentConfirmation(self.review, self.phrase.text())


class AttachmentDialog(QDialog):
    def __init__(self, review, parent=None):
        super().__init__(parent)
        self.review = review
        self.setWindowTitle("Authorize reattachment of original VHDXs only")
        self.resize(800, 650)
        layout = QVBoxLayout(self)
        description = QPlainTextEdit(review.describe())
        description.setReadOnly(True)
        layout.addWidget(description, 1)
        self.acknowledge = QCheckBox("I authorize persistent attachment of these four original files only.")
        layout.addWidget(self.acknowledge)
        layout.addWidget(QLabel("Type exactly " + review.phrase))
        self.phrase = QLineEdit()
        layout.addWidget(self.phrase)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.execute = buttons.addButton("Reattach original members only", QDialogButtonBox.ButtonRole.AcceptRole)
        self.execute.setAutoDefault(False)
        self.execute.setEnabled(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        self.phrase.textChanged.connect(self._validate)
        self.acknowledge.toggled.connect(self._validate)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _validate(self):
        self.execute.setEnabled(self.acknowledge.isChecked() and self.phrase.text() == self.review.phrase)

    def confirmation(self):
        if not self.acknowledge.isChecked():
            raise ValueError("Explicit attachment-only acknowledgement is required.")
        return AttachmentConfirmation(self.review, self.phrase.text())


class AttachmentResumeDialog(QDialog):
    def __init__(self, review, parent=None):
        super().__init__(parent)
        self.review = review
        self.setWindowTitle("Authorize continuing verified partial reattachment only")
        self.resize(800, 700)
        layout = QVBoxLayout(self)
        scope = QLabel(
            "Preserve the already verified attached prefix and attach only the remaining original files. "
            "No pool or mirror creation, partitioning, formatting, detachment or deletion is authorized."
        )
        scope.setWordWrap(True)
        layout.addWidget(scope)
        description = QPlainTextEdit(review.describe())
        description.setReadOnly(True)
        layout.addWidget(description, 1)
        self.acknowledge = QCheckBox(
            "I authorize only the remaining original-file attachments; preserve the verified attached prefix."
        )
        self.acknowledge.setChecked(False)
        layout.addWidget(self.acknowledge)
        layout.addWidget(QLabel("Type exactly " + review.phrase))
        self.phrase = QLineEdit()
        layout.addWidget(self.phrase)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.execute = buttons.addButton("Continue remaining attachments only", QDialogButtonBox.ButtonRole.AcceptRole)
        self.execute.setAutoDefault(False)
        self.execute.setEnabled(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        self.phrase.textChanged.connect(self._validate)
        self.acknowledge.toggled.connect(self._validate)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _validate(self):
        self.execute.setEnabled(self.acknowledge.isChecked() and self.phrase.text() == self.review.phrase)

    def confirmation(self):
        if not self.acknowledge.isChecked():
            raise ValueError("Explicit partial reattachment continuation acknowledgement is required.")
        if self.phrase.text() != self.review.phrase:
            raise ValueError("Exact partial reattachment continuation confirmation is required.")
        return AttachmentResumeConfirmation(self.review, self.phrase.text())


class LogRecoveryDialog(QDialog):
    def __init__(self, review, parent=None):
        super().__init__(parent)
        self.review = review
        self.setWindowTitle("Authorize original VHDX log recovery only")
        self.resize(800, 700)
        layout = QVBoxLayout(self)
        description = QPlainTextEdit(review.describe())
        description.setReadOnly(True)
        layout.addWidget(description, 1)
        self.acknowledge = QCheckBox(
            "I authorize Windows to write the original VHDX logs only;\n"
            "no attachment, pool or mirror creation, partitioning or formatting."
        )
        self.acknowledge.setChecked(False)
        layout.addWidget(self.acknowledge)
        layout.addWidget(QLabel("Type exactly " + review.phrase))
        self.phrase = QLineEdit()
        layout.addWidget(self.phrase)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.execute = buttons.addButton("Recover original VHDX logs only", QDialogButtonBox.ButtonRole.AcceptRole)
        self.execute.setAutoDefault(False)
        self.execute.setEnabled(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        self.phrase.textChanged.connect(self._validate)
        self.acknowledge.toggled.connect(self._validate)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _validate(self):
        self.execute.setEnabled(self.acknowledge.isChecked() and self.phrase.text() == self.review.phrase)

    def confirmation(self):
        if not self.acknowledge.isChecked():
            raise ValueError("Explicit original VHDX log recovery acknowledgement is required.")
        if self.phrase.text() != self.review.phrase:
            raise ValueError("Exact original VHDX log recovery confirmation is required.")
        return LogRecoveryConfirmation(self.review, self.phrase.text())


class DeploymentPage(QWidget):
    review_requested = Signal()
    inspect_requested = Signal()
    continue_requested = Signal()
    revision_requested = Signal()
    finalization_requested = Signal()
    reattach_requested = Signal()
    attachment_resume_requested = Signal()
    log_recovery_requested = Signal()
    mode_change_requested = Signal()
    mode_reconcile_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        title = QLabel("Controlled Storage Spaces deployment")
        title.setStyleSheet("font-weight: 700; font-size: 16px;")
        layout.addWidget(title)
        self.summary = QLabel("NOT DEPLOYED — review the exact four-member plan first.")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Layout (new arrays only):"))
        self.mode_selector = QComboBox()
        self.mode_selector.addItem("Two-way mirror (RAID10-like)", "Mirror")
        self.mode_selector.addItem("RAID0 / Simple (no redundancy)", "Simple")
        mode_row.addWidget(self.mode_selector, 1)
        layout.addLayout(mode_row)
        self.mode_change_button = QPushButton("Review changing layout (erases array)…")
        self.mode_change_button.setStyleSheet("color: #b00020;")
        self.mode_change_button.setToolTip(
            "Review replacing the exact existing virtual disk and NTFS volume. All files on that volume "
            "will be erased. Backup acknowledgement and typing Confirm are required before any change."
        )
        self.mode_change_button.clicked.connect(self.mode_change_requested.emit)
        self.mode_change_button.setEnabled(False)
        layout.addWidget(self.mode_change_button)
        self.mode_reconcile_button = QPushButton('Review stopped layout change (keep old array)…')
        self.mode_reconcile_button.setToolTip('Read-only proof of the exact unchanged old array. PC-record reconciliation requires separate Confirm; no storage change.')
        self.mode_reconcile_button.clicked.connect(self.mode_reconcile_requested.emit)
        self.mode_reconcile_button.setVisible(False)
        self.mode_reconcile_button.setEnabled(False)
        layout.addWidget(self.mode_reconcile_button)
        self.mode_description = QLabel()
        self.mode_description.setWordWrap(True)
        layout.addWidget(self.mode_description)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlainText(
            "Requires four current-session verified production VHDXs, clear cleanup and trusted state.\n"
            "Requested Mirror / 2 copies / 2 columns / Fixed. Actual geometry is verified before formatting.\n"
            "Partial deployment requires human reconciliation. Persistent attachments are retained.\n"
            "Reboot/reconnect recovery requires later human review."
        )
        layout.addWidget(self.details, 1)
        self.review_button = QPushButton("Review exact four-member deployment plan…")
        self.inspect_button = QPushButton("Inspect deployment state (read-only)")
        self.continue_button = QPushButton("Review continuation from verified existing pool…")
        self.revision_button = QPushButton("Review revised 48 GiB mirror plan…")
        self.finalization_button = QPushButton("Review finishing verified mirror setup…")
        self.finalization_button.setToolTip(
            "Review the exact existing verified mirror before GPT initialization, a new partition, "
            "NTFS format and read/write verification."
        )
        self.reattach_button = QPushButton("Review reattaching the four original VHDXs…")
        self.attachment_resume_button = QPushButton("Review continuing verified partial reattachment…")
        self.attachment_resume_button.setToolTip(
            "Manually review one proven partial attachment attempt. Preserve verified attachments and attach "
            "only the remaining original files; the 48 GiB mirror requires a separate review."
        )
        self.log_recovery_button = QPushButton("Review original VHDX log recovery…")
        self.log_recovery_button.setToolTip(
            "Checks original files without writing them, prepares immutable backups and tests disposable copies "
            "in application state on C:. Original VHDX writes require separate human confirmation."
        )
        self.review_button.clicked.connect(self.review_requested.emit)
        self.inspect_button.clicked.connect(self.inspect_requested.emit)
        self.continue_button.clicked.connect(self.continue_requested.emit)
        self.revision_button.clicked.connect(self.revision_requested.emit)
        self.finalization_button.clicked.connect(self.finalization_requested.emit)
        self.reattach_button.clicked.connect(self.reattach_requested.emit)
        self.attachment_resume_button.clicked.connect(self.attachment_resume_requested.emit)
        self.log_recovery_button.clicked.connect(self.log_recovery_requested.emit)
        layout.addWidget(self.review_button)
        layout.addWidget(self.inspect_button)
        layout.addWidget(self.continue_button)
        layout.addWidget(self.revision_button)
        layout.addWidget(self.finalization_button)
        layout.addWidget(self.reattach_button)
        layout.addWidget(self.attachment_resume_button)
        layout.addWidget(self.log_recovery_button)
        self.progress = QLabel("No deployment operation started.")
        self.progress.setWordWrap(True)
        layout.addWidget(self.progress)
        self.recorded = False
        self.continuable = False
        self.continuation_blocker = ""
        self.revisionable = False
        self.finalizable = False
        self.pool_missing = False
        self.mode_change_available = False
        self.mode_reconcile_available = False
        self._recorded_geometry = None
        self._recorded_layout = None
        self.mode_selector.currentIndexChanged.connect(self._mode_changed)
        self._render_layout()
        self.continue_button.setEnabled(False)
        self.revision_button.setEnabled(False)
        self.finalization_button.setEnabled(False)
        self.reattach_button.setEnabled(False)
        self.attachment_resume_button.setEnabled(False)
        self.log_recovery_button.setEnabled(False)

    def set_busy(self, busy):
        self.mode_selector.setEnabled(not busy and not self.recorded)
        self._render_layout()
        self.review_button.setEnabled(not busy and not self.recorded)
        self.inspect_button.setEnabled(not busy)
        blocker = ("Recorded pool not discovered. Restore and revalidate the original attachments first."
                   if self.pool_missing else self.continuation_blocker)
        self.mode_change_button.setEnabled(not busy and self.mode_change_available and not blocker)
        self.mode_reconcile_button.setEnabled(not busy and self.mode_reconcile_available)
        self.continue_button.setEnabled(not busy and self.continuable and not blocker)
        self.continue_button.setToolTip(blocker)
        self.revision_button.setEnabled(not busy and self.revisionable and not blocker)
        self.revision_button.setToolTip(blocker)
        self.finalization_button.setEnabled(not busy and self.recorded and self.finalizable and not blocker)
        self.finalization_button.setToolTip(
            blocker or "Review GPT initialization, a new partition, NTFS format and read/write verification "
            "on the exact existing verified mirror."
        )
        self.reattach_button.setEnabled(not busy and self.revisionable and self.pool_missing and not self.continuation_blocker)
        self.attachment_resume_button.setEnabled(not busy and self.recorded and self.revisionable and not self.continuation_blocker)
        self.log_recovery_button.setEnabled(not busy and self.recorded and self.revisionable and self.pool_missing and not self.continuation_blocker)

    def selected_mode(self):
        if self.recorded:
            return self._recorded_layout.resiliency if self._recorded_layout else None
        return self.mode_selector.currentData()

    def _render_layout(self):
        if self.recorded:
            geometry = self._recorded_geometry or {}
            blocked = self.mode_selector.blockSignals(True)
            self.mode_selector.setCurrentIndex(self.mode_selector.findData(self.selected_mode()))
            self.mode_selector.blockSignals(blocked)
            if self._recorded_layout is None:
                text = "Recorded layout unavailable or unsupported. Existing deployment is locked; inspect its state."
            else:
                text = (f"Recorded layout: {geometry.get('resiliency', 'Unknown')} / "
                        f"{geometry.get('copies', 'Unknown')} data copies / {geometry.get('columns', 'Unknown')} columns / "
                        f"{geometry.get('provisioning', 'Unknown')}. The selector is for new arrays. "
                        "Use the separate change review to erase this volume and create a new layout.")
            self.mode_description.setText(text)
            self.mode_description.setStyleSheet("")
        elif self.selected_mode() == "Simple":
            selected = layout_for_mode("Simple")
            self.mode_description.setText(
                f"{selected.label}: {selected.copies} data copy / {selected.columns} columns / Fixed. "
                "No redundancy: one member failure can lose the array. "
                "Uses the four members' combined capacity; exact usable size is calculated in the review."
            )
            self.mode_description.setStyleSheet("color: #b00020;")
        else:
            selected = layout_for_mode("Mirror")
            self.mode_description.setText(
                f"{selected.label}: {selected.copies} data copies / {selected.columns} columns / Fixed. "
                "Windows controls allocation. "
                "About half the combined capacity is usable; exact size is calculated in the review."
            )
            self.mode_description.setStyleSheet("")

    def _mode_changed(self):
        self._render_layout()
        if self.recorded:
            return
        self.summary.setText("NOT DEPLOYED — layout selection changed; review the exact four-member plan.")
        self.details.setPlainText(
            self.mode_description.text() + "\n\n"
            "Requires four current-session verified production VHDXs, clear cleanup and trusted state.\n"
            "Selection changes no storage. Review and separate typed confirmation are required before deployment.\n"
            "Actual resulting geometry must be verified before formatting."
        )
        self.progress.setText("Layout selection changed. No deployment operation started.")

    def set_result(self, result):
        recorded = result.get("recorded")
        live = result.get("live")
        if isinstance(live, dict) and isinstance(live.get("pool_candidates"), list) and recorded:
            expected = str(recorded.get("identities", {}).get("pool_id", "")).casefold()
            self.pool_missing = not any(str(p.get("id", "")).casefold() == expected for p in live["pool_candidates"])
        elif isinstance(live, dict) and live.get("pool") and result["status"] == "COMPLETE":
            self.pool_missing = False
        self.recorded = recorded is not None
        authorized = recorded.get("authorized") if isinstance(recorded, dict) else None
        geometry = authorized.get("geometry") if isinstance(authorized, dict) else None
        self._recorded_geometry = geometry if isinstance(geometry, dict) else None
        try:
            self._recorded_layout = layout_for_plan(authorized)
        except ValueError:
            self._recorded_layout = None
        self.mode_change_available = bool(
            recorded and recorded.get("status") == "COMPLETE"
            and recorded.get("stage") == "FINAL_VERIFIED"
            and recorded.get("pending_stage") is None
            and self._recorded_layout is not None
            and result["status"] in {"COMPLETE", "RECORDED COMPLETE — live inspection required"}
            and not result.get("blockers")
        )
        self.mode_reconcile_available = bool(
            recorded and recorded.get('status') == 'RECOVERY REQUIRED'
            and recorded.get('stage') == 'PRECHECK'
            and recorded.get('pending_stage') == 'REMOVE_EXISTING_VIRTUAL_DISK'
            and isinstance(recorded.get('mode_change_authorization'), dict)
            and isinstance(recorded.get('previous_deployment'), dict)
            and recorded['previous_deployment'].get('status') == 'COMPLETE'
        )
        self.mode_reconcile_button.setVisible(self.mode_reconcile_available)
        self.revisionable = bool(
            recorded and recorded.get("status") == "RECOVERY REQUIRED"
            and self.selected_mode() == "Mirror"
            and recorded.get("stage") == "POOL_CREATED" and recorded.get("pending_stage") == "MIRROR_CREATED"
            and recorded.get("continued_from") and not recorded.get("revised_from")
        )
        self.finalizable = bool(
            recorded and recorded.get("status") == "RECOVERY REQUIRED"
            and self.selected_mode() == "Mirror"
            and recorded.get("stage") == "MIRROR_CREATED"
            and recorded.get("pending_stage") is None
            and recorded.get("revised_from") and not recorded.get("finalized_from")
        )
        self.continuable = bool(
            recorded and recorded.get("status") == "RECOVERY REQUIRED"
            and self._recorded_layout is not None
            and recorded.get("stage") == "POOL_CREATED"
            and recorded.get("pending_stage") is None
            and not recorded.get("continued_from")
            and not self.continuation_blocker
        )
        stage = recorded.get("stage", "PRECHECK") if recorded else "PRECHECK"
        pending = recorded.get("pending_stage") if recorded else None
        self.summary.setText(f"{result['status']} — last verified stage {stage}" + (f"; pending {pending}" if pending else ""))
        if result["status"] == "LOGS RECOVERED":
            self.summary.setText(self.summary.text() + " — deployment remains RECOVERY REQUIRED")
        if self.finalizable:
            self.summary.setText(
                self.summary.text() + " — remaining: GPT initialization, new partition, NTFS format and read/write verification"
            )
        self.details.setPlainText(json.dumps(result, indent=2, sort_keys=True))
        self.set_busy(False)
