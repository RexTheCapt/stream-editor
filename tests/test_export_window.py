"""The small progress window that takes over an export when the editor is closed."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from sedit import export_window as ew  # noqa: E402
from sedit.render import Cancelled  # noqa: E402


@pytest.fixture
def win(monkeypatch):
    QApplication.instance() or QApplication([])
    sent = []
    monkeypatch.setattr(ew, "notify", lambda t, b: sent.append((t, b)))
    w = ew.ExportWindow("/tmp/out/video.mp4", started=None, progress=0.25, message="rendering clip 3/38")
    w.show()
    return w, sent


def test_shows_progress(win):
    w, _ = win
    assert w.bar.value() == 250 and "rendering clip 3/38" in w.status.text() and "25%" in w.status.text()
    w.on_progress(0.5, "measuring loudness")
    assert w.bar.value() == 500 and "measuring loudness" in w.status.text()


def test_closes_on_success_and_notifies(win):
    w, sent = win
    w.on_done({"output": "/tmp/out/video.mp4", "duration": 950.0}, Cancelled)
    assert not w.isVisible()
    assert sent[0][0] == "Export finished" and "video.mp4" in sent[0][1]


def test_stays_open_on_failure(win):
    w, sent = win
    w.on_done(RuntimeError("ffmpeg: disk full"), Cancelled)
    assert w.isVisible() and "disk full" in w.status.text() and w.cancel_btn.text() == "Close"
    assert sent[0][0] == "Export failed"
    w.cancel_btn.click()
    assert not w.isVisible()


def test_closing_while_running_asks_to_cancel(win, monkeypatch):
    w, _ = win
    asked = []
    cancels = []
    w.cancel_requested.connect(lambda: cancels.append(1))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(1) or QMessageBox.StandardButton.No)
    w.close()
    assert w.isVisible() and asked and not cancels                 # "No": keeps exporting, window stays
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    w.close()
    assert w.isVisible() and cancels == [1]                        # "Yes": cancel requested, waits for the stop
    assert "cancelling" in w.status.text()
    w.on_done(Cancelled(), Cancelled)
    assert not w.isVisible()
