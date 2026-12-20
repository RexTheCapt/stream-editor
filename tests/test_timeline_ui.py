"""Timeline mouse behaviour, driven offscreen: only the ruler moves the playhead."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sedit import timeline as tl  # noqa: E402
from sedit.model import Project  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def widget(app):
    p = Project()
    p.add_source({"path": "/x/rec.mkv", "duration": 100.0, "width": 1920, "height": 1080, "fps": 60.0,
                  "audio": [{"index": 0, "title": "Everything", "channels": 2}], "srt": None})
    p.add_clip("s1", 0, 10)
    p.add_clip("s1", 20, 30)
    p.add_text(2, 4, "hi")
    w = tl.Timeline()
    w.resize(tl.HEAD + 400, 300)
    w.set_project(p)
    w.pps = 20.0          # 20 px per second
    w.scroll = 0.0
    seeks = []
    w.seek_requested.connect(seeks.append)
    w.show()
    return w, p, seeks


def at(w, t, lane):
    r = w.lane_rects()[lane] if lane != "ruler" else None
    y = int(r.center().y()) if r else tl.RULER // 2
    return QPoint(int(w.x_of(t)), y)


def test_click_clip_selects_without_seeking(widget):
    w, p, seeks = widget
    QTest.mouseClick(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at(w, 15, "video"))
    assert w.selected == [p.clips[1].id]
    assert seeks == []


def test_click_overlay_and_audio_select_without_seeking(widget):
    w, p, seeks = widget
    QTest.mouseClick(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at(w, 4, "overlay"))
    assert w.selected == [p.overlays[0].id]
    QTest.mouseClick(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at(w, 5, "a0"))
    assert w.selected == [p.clips[0].id]
    assert seeks == []


def test_click_empty_lane_deselects_without_seeking(widget):
    w, p, seeks = widget
    w.select([p.clips[0].id])
    QTest.mouseClick(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at(w, 15, "music"))
    assert w.selected == []
    assert seeks == []


def test_ruler_click_and_drag_seek(widget):
    w, p, seeks = widget
    QTest.mouseClick(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at(w, 7, "ruler"))
    assert seeks and abs(seeks[-1] - 7) < 0.1
    QTest.mousePress(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at(w, 3, "ruler"))
    QTest.mouseMove(w, at(w, 12, "ruler"))
    QTest.mouseRelease(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at(w, 12, "ruler"))
    assert abs(seeks[-1] - 12) < 0.1
    assert w.selected == []        # the ruler never changes the selection
