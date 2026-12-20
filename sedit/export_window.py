"""Small window that keeps an export going after the editor's main window is closed.

It follows the export's progress, closes itself when the export finishes (the app then quits, since it is
the last window), and stays open on failure so the error can be read. Closing it while the export runs asks
whether to cancel the export.
"""
import subprocess
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget

from .model import fmt_t


def notify(title, body):
    """Desktop notification (the window is gone by the time a successful export ends)."""
    try:
        subprocess.Popen(["notify-send", "--app-name=Stream Editor", "--icon=video-x-generic", title, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


class ExportWindow(QWidget):
    cancel_requested = Signal()

    def __init__(self, out, started, progress=0.0, message="exporting"):
        super().__init__(None, Qt.WindowType.Window)
        self.out = Path(out)
        self.started = started or time.time()
        self.running = True
        self.setWindowTitle(f"Exporting {self.out.name}")
        self.setMinimumWidth(460)
        v = QVBoxLayout(self)
        self.title = QLabel(f"<b>{self.out.name}</b><br><span style='color:#8a94a3'>{self.out.parent}</span>")
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.status = QLabel()
        self.status.setWordWrap(True)
        v.addWidget(self.title)
        v.addWidget(self.bar)
        v.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch(1)
        self.folder_btn = QPushButton("Open folder")
        self.folder_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.out.parent))))
        self.cancel_btn = QPushButton("Cancel export")
        self.cancel_btn.clicked.connect(self._ask_cancel)
        row.addWidget(self.folder_btn)
        row.addWidget(self.cancel_btn)
        v.addLayout(row)
        self._msg = message
        self._frac = progress
        self.timer = QTimer(self, interval=1000, timeout=self._tick)
        self.timer.start()
        self.on_progress(progress, message)

    # ------------------------------------------------------------ progress
    def on_progress(self, frac, message):
        self._frac, self._msg = frac, message
        self.bar.setValue(int(frac * 1000))
        self._tick()

    def _tick(self):
        if not self.running:
            return
        el = time.time() - self.started
        eta = ""
        if 0.03 < self._frac < 1:
            eta = f" · about {fmt_t(el / self._frac - el, ms=False)} left"
        self.status.setText(f"{self._msg} · {int(self._frac * 100)}% · {fmt_t(el, ms=False)} elapsed{eta}")

    def on_done(self, result, cancelled_type=()):
        """result: the export's dict, a Cancelled, or another exception."""
        self.running = False
        self.timer.stop()
        if isinstance(result, cancelled_type):
            notify("Export cancelled", self.out.name)
            self.close()
        elif isinstance(result, Exception):
            notify("Export failed", f"{self.out.name}: {str(result)[-200:]}")
            self.setWindowTitle(f"Export failed: {self.out.name}")
            self.bar.setStyleSheet("QProgressBar::chunk { background: #c0392b; }")
            self.status.setText(f"<b>Export failed.</b><br>{str(result)[-1500:]}")
            self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.cancel_btn.setText("Close")
            self.cancel_btn.clicked.disconnect()
            self.cancel_btn.clicked.connect(self.close)
            self.raise_()
            self.activateWindow()
        else:
            self.bar.setValue(1000)
            notify("Export finished", f"{self.out.name} ({fmt_t(result.get('duration', 0), ms=False)})")
            self.close()

    # ------------------------------------------------------------ cancel
    def _ask_cancel(self):
        if not self.running:
            self.close()
            return
        r = QMessageBox.question(self, "Cancel export", f"Stop exporting {self.out.name}?",
                                 QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                 QMessageBox.StandardButton.No)
        if r == QMessageBox.StandardButton.Yes and self.running:
            self.cancel_btn.setEnabled(False)
            self._msg = "cancelling"
            self._tick()
            self.cancel_requested.emit()

    def closeEvent(self, e):
        if self.running:       # closing while it runs = asking to cancel; the window closes once it has stopped
            e.ignore()
            self._ask_cancel()
            return
        e.accept()
