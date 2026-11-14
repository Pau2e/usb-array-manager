"""Visible feedback for user-started workers, independent of storage decisions."""

import sys
import time

from PySide6.QtCore import QObject, QSettings, QTimer, Qt, Slot
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QMessageBox, QProgressBar


class OperationFeedback(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.active = False
        self.dialog = None
        self.settings = QSettings("USBArrayManager", "USBArrayManager")
        self.label = QLabel("Ready")
        self.label.setMaximumWidth(650)
        self.label.setMinimumWidth(0)
        self.bar = QProgressBar()
        self.bar.setFixedWidth(190)
        self.bar.hide()
        self.sound = QCheckBox("Sound")
        self.sound.setChecked(self.settings.value("completion_sound", True, type=bool))
        self.sound.toggled.connect(
            lambda enabled: self.settings.setValue("completion_sound", enabled)
        )
        status = window.statusBar()
        status.addWidget(self.label, 1)
        status.addPermanentWidget(self.bar)
        status.addPermanentWidget(self.sound)
        self.timer = QTimer(window)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._render)

    def begin(self, title, *, notify=True, popup=True):
        if self.dialog:
            self.dialog.close()
        self.title = title
        self.message = "Starting…"
        self.started = time.monotonic()
        self.notify = notify
        self.popup = popup
        self.outcome = (False, "Worker ended without a verified result. Review Logs / Details.")
        self.active = True
        self.bar.setStyleSheet("")
        self.bar.setRange(0, 0)
        self.bar.show()
        self.timer.start()
        self._render()

    @Slot(str)
    def update(self, message, percent=None):
        if not self.active:
            return
        self.message = str(message)
        if percent is not None:
            self.bar.setRange(0, 100)
            self.bar.setValue(min(99, max(0, percent)))
        self._render()

    def _render(self):
        elapsed = int(time.monotonic() - self.started)
        text = f"{self.title} · {elapsed // 60:02}:{elapsed % 60:02} · {self.message}"
        self.label.setText(text[:160])
        self.label.setToolTip(text)

    def result(self, success, message):
        if self.active:
            self.outcome = (success, str(message))
            self.update(message)

    def finish(self):
        if not self.active:
            return
        self.active = False
        self.timer.stop()
        success, message = self.outcome
        self.bar.setRange(0, 100)
        self.bar.setValue(100 if success else 0)
        self.bar.setFormat("Complete" if success else "Needs review")
        self.bar.setStyleSheet("" if success else "QProgressBar::chunk { background: #b45309; }")
        self.label.setText(f"{self.title} · {'Complete' if success else 'Needs review'}")
        self.label.setToolTip(message)
        if not self.notify or self.window._closing:
            return
        QApplication.alert(self.window, 0)
        if self.sound.isChecked():
            self._play_sound(success)
        if not self.popup:
            return
        dialog = QMessageBox(self.window)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(self.title)
        dialog.setIcon(QMessageBox.Icon.Information if success else QMessageBox.Icon.Warning)
        dialog.setText("Operation complete" if success else "Operation needs review")
        dialog.setInformativeText(message[:1000])
        if len(message) > 1000:
            dialog.setDetailedText(message)
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        dialog.finished.connect(lambda: setattr(self, "dialog", None))
        self.dialog = dialog
        dialog.open()

    @staticmethod
    def _play_sound(success):
        if sys.platform == "win32":
            import winsound

            try:
                winsound.PlaySound(
                    "SystemAsterisk" if success else "SystemExclamation",
                    winsound.SND_ALIAS | winsound.SND_ASYNC,
                )
            except RuntimeError:
                QApplication.beep()
        else:
            QApplication.beep()
