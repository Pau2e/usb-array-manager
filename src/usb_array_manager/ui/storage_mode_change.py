"""Separate review and confirmation for replacing an existing array layout."""

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QVBoxLayout,
)

from usb_array_manager.services.storage_layout import layout_for_mode


class ModeChangeTargetDialog(QDialog):
    """Choose a target for a read-only review; this dialog authorizes no write."""

    def __init__(self, current_mode, parent=None):
        super().__init__(parent)
        current = layout_for_mode(current_mode)
        self.setWindowTitle("Review an array layout change")
        self.resize(620, 260)
        layout = QVBoxLayout(self)
        warning = QLabel(
            "Changing layout erases the existing array volume and all files on it. "
            "Back up anything you need before continuing."
        )
        warning.setWordWrap(True)
        warning.setStyleSheet("color: #b00020; font-weight: 700;")
        layout.addWidget(warning)
        layout.addWidget(QLabel("Current layout: " + current.label))
        layout.addWidget(QLabel("Target layout to review:"))
        self.mode_selector = QComboBox()
        target = layout_for_mode('Simple' if current_mode == 'Mirror' else 'Mirror')
        self.mode_selector.addItem(target.label, target.resiliency)
        layout.addWidget(self.mode_selector)
        self.description = QLabel(
            f"{target.resiliency} / {target.copies} data " + ('copy' if target.copies == 1 else 'copies')
            + f" / {target.columns} columns / Fixed. "
            + ("RAID0 has no redundancy; a member failure can lose the array. " if target.resiliency == 'Simple' else '')
            + "The next step checks the exact existing array and shows the full plan."
        )
        self.description.setWordWrap(True)
        layout.addWidget(self.description)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.review_button = buttons.addButton("Review exact change plan", QDialogButtonBox.ButtonRole.AcceptRole)
        self.review_button.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def target_mode(self):
        return layout_for_mode(self.mode_selector.currentData()).resiliency


class ModeChangeDialog(QDialog):
    """The immutable reviewed plan and literal Confirm authorize one change."""

    def __init__(self, review, parent=None):
        super().__init__(parent)
        self.review = review
        if review.phrase != 'Confirm':
            raise ValueError('The exact mode-change confirmation phrase is required.')
        self.setWindowTitle("Authorize array layout change — erases existing files")
        self.resize(850, 680)
        layout = QVBoxLayout(self)
        warning = QLabel("ALL FILES ON THE LISTED ARRAY VOLUME WILL BE ERASED.")
        self.warning = warning
        warning.setWordWrap(True)
        warning.setStyleSheet("color: #b00020; font-weight: 700;")
        layout.addWidget(warning)
        self.description = QPlainTextEdit(review.describe())
        self.description.setReadOnly(True)
        layout.addWidget(self.description, 1)
        self.acknowledge = QCheckBox(
            "I backed up anything needed and authorize erasing this volume for the reviewed layout."
        )
        self.acknowledge.setChecked(False)
        layout.addWidget(self.acknowledge)
        layout.addWidget(QLabel("Type exactly Confirm to authorize this reviewed change:"))
        self.phrase = QLineEdit()
        layout.addWidget(self.phrase)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.execute = QPushButton("Erase listed array volume and create reviewed layout")
        buttons.addButton(self.execute, QDialogButtonBox.ButtonRole.AcceptRole)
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
        if not self.acknowledge.isChecked() or self.phrase.text() != self.review.phrase:
            raise ValueError('Backup/erase acknowledgement and exact Confirm are required.')
        from usb_array_manager.services.storage_mode_change import ModeChangeConfirmation

        return ModeChangeConfirmation(self.review, self.phrase.text())


class ModeReconcileDialog(ModeChangeDialog):
    def __init__(self, review, parent=None):
        super().__init__(review, parent)
        self.setWindowTitle('Confirm existing old array — PC records only')
        self.warning.setText('KEEP THE EXISTING ARRAY. UPDATE PC RECORDS ONLY.')
        self.warning.setStyleSheet('font-weight: 700;')
        self.acknowledge.setText('I reviewed the exact old array and authorize reconciling PC records only.')
        self.execute.setText('Reconcile PC records — keep existing array')

    def confirmation(self):
        if not self.acknowledge.isChecked() or self.phrase.text() != 'Confirm':
            raise ValueError('PC-only acknowledgement and exact Confirm are required.')
        from usb_array_manager.services.mode_change_reconciliation import ModeReconcileConfirmation
        return ModeReconcileConfirmation(self.review, self.phrase.text())
