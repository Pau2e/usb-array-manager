"""Existing-array recovery UI; writes use the shared global storage worker."""
import json
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget, QVBoxLayout, QLabel, QPushButton, QPlainTextEdit
from usb_array_manager.ui.storage_deployment import DeploymentDialog
from usb_array_manager.services.array_recovery import AttachmentReconciliationConfirmation, RecoveryConfirmation


class RecoveryDialog(DeploymentDialog):
    def __init__(self, review, parent=None):
        # Use the established unchecked acknowledgement and exact phrase controls.
        super().__init__(review, parent)
        self.setWindowTitle('Authorize existing-array reattachment')
        self.acknowledge.setText('I authorize attaching only the proven existing detached VHDXs. The existing array and data are retained.')
        self.execute.setText('Reattach existing members')
        if (review.payload.get('continuation') or {}).get('after_reboot'):
            self.setWindowTitle('Authorize reattachment after reboot')
        elif review.payload.get('continuation'):
            self.setWindowTitle('Authorize verified partial recovery continuation')
            self.acknowledge.setText('I authorize only the remaining original members. Windows may resume its existing background synchronization; no repair command is issued.')
            self.execute.setText('Attach remaining original members')
        if review.payload.get('completion'):
            self.setWindowTitle('Authorize access to the exact existing volume')
            self.acknowledge.setText('I authorize restoring the reviewed free drive letter to the exact existing NTFS volume. No member is attached, recreated, formatted or repaired.')
            self.execute.setText('Restore existing volume access')
        if review.payload.get('attachment_reconciliation'):
            self.setWindowTitle('Review interrupted attachment records')
            self.acknowledge.setText('I authorize a PC journal record for the proven existing array. Restoring its drive letter requires a separate review.')
            self.execute.setText('Reconcile attachment records')

    def confirmation(self):
        if not self.acknowledge.isChecked():
            raise ValueError('Explicit recovery acknowledgement is required.')
        if self.review.payload.get('attachment_reconciliation'):
            result = AttachmentReconciliationConfirmation(self.review, self.phrase.text(), self.acknowledge.isChecked())
        else:
            result = RecoveryConfirmation(self.review, self.phrase.text())
        result.check()
        return result


class RecoveryPage(QWidget):
    inspect_requested = Signal()
    review_requested = Signal()
    disconnect_requested = Signal()
    continue_requested = Signal()
    access_requested = Signal()
    reconciliation_requested = Signal()
    log_review_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        self.activity = QLabel('')
        self.activity.setWordWrap(True)
        self.activity.hide()
        layout.addWidget(self.activity)
        self.outcome = QLabel('')
        self.outcome.setWordWrap(True)
        self.outcome.hide()
        layout.addWidget(self.outcome)
        self.summary = QLabel('Inspect once to choose a recovery step. After each confirmed operation, current status is checked automatically.')
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)
        self.inspect_button = QPushButton('Inspect existing array (read-only)')
        self.review_button = QPushButton('Review reattaching exact existing members…')
        self.disconnect_button = QPushButton('Prepare safe disconnect (read-only; no detach)')
        self.continue_button = QPushButton('Review continuing verified partial recovery…')
        self.access_button = QPushButton('Review restoring access to verified existing volume…')
        self.reconciliation_button = QPushButton('Review interrupted attachment records (PC only)…')
        self.log_button = QPushButton('Prepare VHDX log recovery (local copies only)…')
        for button, signal in ((self.inspect_button, self.inspect_requested), (self.review_button, self.review_requested),
                               (self.disconnect_button, self.disconnect_requested)):
            button.clicked.connect(signal.emit)
            layout.addWidget(button)
        self.continue_button.clicked.connect(self.continue_requested.emit)
        layout.addWidget(self.continue_button)
        self.reconciliation_button.clicked.connect(self.reconciliation_requested.emit)
        layout.addWidget(self.reconciliation_button)
        self.access_button.clicked.connect(self.access_requested.emit)
        layout.addWidget(self.access_button)
        self.log_button.clicked.connect(self.log_review_requested.emit)
        layout.addWidget(self.log_button)
        self.ready = False
        self.continuation_ready = False
        self.reattach_after_reboot = False
        self.access_ready = False
        self.reconciliation_ready = False
        self.log_ready = False
        self.set_busy(False)

    def set_busy(self, busy):
        self.activity.setVisible(busy)
        if busy:
            self.activity.setText('Operation running. Member statuses below are from the last inspection.')
        self.inspect_button.setEnabled(not busy)
        self.disconnect_button.setEnabled(not busy)
        self.review_button.setEnabled(not busy and self.ready)
        self.continue_button.setEnabled(not busy and self.continuation_ready)
        self.reconciliation_button.setEnabled(not busy and self.reconciliation_ready)
        self.access_button.setEnabled(not busy and self.access_ready)
        self.log_button.setEnabled(not busy and self.log_ready)

    def set_activity(self, text):
        self.activity.setText(text)

    def set_outcome(self, text):
        self.outcome.setText(text)
        self.outcome.setVisible(bool(text))

    def next_action(self):
        if self.access_ready:
            return 'Next: Review restoring access to verified existing volume.'
        if self.reconciliation_ready:
            return 'Next: Review interrupted attachment records (PC only).'
        if self.continuation_ready:
            if self.reattach_after_reboot:
                return 'Next: Review reattaching the four original members after reboot.'
            return 'Next: Review continuing verified partial recovery.'
        if self.log_ready:
            return 'Next: Prepare VHDX log recovery (local copies only).'
        if self.ready:
            return 'Next: Review reattaching exact existing members.'
        if 'RECOVERED' == getattr(self,'status',None):
            return 'Existing array recovered; no recovery action needed.'
        return 'Review the current blockers. No storage mutation is authorized.'

    def set_result(self, result):
        self.status = result.get('status','RECOVERY REQUIRED')
        self.ready = result.get('status') == 'READY TO REATTACH' and not result.get('blockers')
        self.continuation_ready = result.get('continuation_ready') is True
        self.reattach_after_reboot = result.get('reattach_after_reboot') is True
        self.continue_button.setText('Review reattaching the four original members after reboot…'
                                     if self.reattach_after_reboot else 'Review continuing verified partial recovery…')
        self.access_ready = result.get('access_ready') is True
        self.reconciliation_ready = result.get('attachment_reconciliation_ready') is True
        self.log_ready = result.get('log_recovery_ready') is True
        lines = ['Last inspection: ' + result.get('status', 'RECOVERY REQUIRED')]
        if 'disconnect' in result:
            lines.insert(0, 'DISCONNECT PREPARATION ONLY — keep all USB members connected. No detach performed.')
        for slot, row in result.get('slots', {}).items():
            lines.append(f"Slot {slot}: USB {row['usb']} | VHDX {row['file']} | {row['attachment']} | identity {row['identity']}")
        live = result.get('live') or {}
        pool = live.get('pool') or {}
        mirror = live.get('mirror') or {}
        volume = live.get('volume') or {}
        disk_label = 'Virtual disk' + (' (' + mirror['resiliency'] + ')' if mirror.get('resiliency') else '')
        lines.append('Pool: ' + pool.get('health', 'NOT PROVEN') + ' | ' + disk_label + ': ' + mirror.get('health', 'NOT PROVEN'))
        volume_state = ', '.join(volume.get('operational', []))
        lines.append('Final volume: ' + volume.get('filesystem', 'NOT PROVEN') + ' / ' + volume.get('health', 'NOT PROVEN')
                     + (' / ' + volume_state if volume_state else '')
                     + (' / ' + volume['letter'] + ':' if volume.get('letter') else ''))
        lines.append(self.next_action())
        lines.extend(result.get('blockers', []))
        if self.reattach_after_reboot:
            lines.append('All four previous attachments were verified. All four original files are now detached after reboot.')
        elif self.continuation_ready:
            lines.append('Verified prefix available. Review continuation for ONLY Slot(s) ' + ', '.join(result['continuation_remaining']))
        if result.get('live') and volume.get('filesystem') == 'NTFS' and not volume.get('letter'):
            lines.append('Existing NTFS volume has no drive letter.')
            if volume.get('health') != 'Healthy' or (volume_state and volume_state != 'OK'):
                lines.append('Drive-letter restoration is blocked until volume health is verified.')
        if self.access_ready:
            lines.append('Next action: review access to the existing volume using ' + result['volume_access']['target_letter'] + ':')
        elif result.get('access_blocker'):
            lines.append('Access review: ' + result['access_blocker'])
        if result.get('attachment_reconciliation_blocker'):
            lines.append('Attachment records review: ' + result['attachment_reconciliation_blocker'])
        if self.log_ready:
            lines.append('Next action: prepare local reference/trial copies. Original VHDX log replay requires separate typed confirmation.')
        if result.get('status') == 'LOGS RECOVERED':
            lines.append('VHDX logs prepared; attachment still requires a separate review and confirmation.')
        if result.get('log_recovery_blocker'):
            lines.append('VHDX log preparation: ' + result['log_recovery_blocker'])
        self.summary.setText('\n'.join(lines))
        self.details.setPlainText(json.dumps(result, indent=2, sort_keys=True))
        self.set_busy(False)
