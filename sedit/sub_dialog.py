"""Dialog for editing one subtitle line: text plus start/end, shown in the time the panel uses
(timeline time on the timeline, source time in the source viewer)."""
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLineEdit, QPlainTextEdit,
                               QPushButton, QWidget)

from .model import EditError, fmt_t, parse_t


class SubDialog(QDialog):
    def __init__(self, parent, title, text, start, end, playhead):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(520, 220)
        f = QFormLayout(self)
        self.text = QPlainTextEdit(text)
        self.text.setTabChangesFocus(True)
        f.addRow("Text", self.text)
        self.start = self._time_row(f, "Start", start, playhead)
        self.end = self._time_row(f, "End", end, playhead)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        ok = bb.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Save")
        ok.setToolTip("Save the change (Ctrl+Enter)")
        f.addRow(bb)
        # Ctrl+Enter saves from anywhere in the dialog. The text box would otherwise take it as a newline,
        # so the key is caught on each field before the field sees it.
        for w in (self.text, self.start, self.end):
            w.installEventFilter(self)
        self.result_values = None
        self.text.setFocus()
        self.text.selectAll()

    @staticmethod
    def _is_save_key(ev):
        return ev.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and \
            bool(ev.modifiers() & Qt.KeyboardModifier.ControlModifier)

    def eventFilter(self, obj, ev):
        if ev.type() in (QEvent.Type.KeyPress, QEvent.Type.ShortcutOverride) and self._is_save_key(ev):
            if ev.type() == QEvent.Type.KeyPress:
                self._ok()
            ev.accept()
            return True
        return super().eventFilter(obj, ev)

    def keyPressEvent(self, ev):          # focus on a button or elsewhere in the dialog
        if self._is_save_key(ev):
            self._ok()
            return
        super().keyPressEvent(ev)

    def _time_row(self, form, label, t, playhead):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        e = QLineEdit(fmt_t(t))
        b = QPushButton("= playhead")
        b.setToolTip(f"Set to the playhead ({fmt_t(playhead)})")
        b.clicked.connect(lambda: e.setText(fmt_t(playhead)))
        h.addWidget(e, 1)
        h.addWidget(b)
        form.addRow(label, w)
        return e

    def _ok(self):
        try:
            a, b = parse_t(self.start.text()), parse_t(self.end.text())
        except EditError as ex:
            self.start.setToolTip(str(ex))
            return
        text = " ".join(self.text.toPlainText().split())     # subtitles are single-line cues
        if not text or b - a < 0.05:
            return
        self.result_values = (text, a, b)
        self.accept()
