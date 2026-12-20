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


def test_preview_shows_edited_subtitles(app, tmp_path):
    from sedit import media
    from sedit.player import Player
    srt = tmp_path / "r.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nhello Cubamaki\n\n")
    p = Project()
    p.add_source({"path": str(tmp_path / "r.mkv"), "duration": 10.0, "width": 1920, "height": 1080, "fps": 60.0,
                  "audio": [], "srt": str(srt)})
    p.add_clip("s1", 0, 10)
    pl = Player.__new__(Player)          # only the subtitle lookup, no mpv
    pl.project, pl.load_srt = p, media.load_srt
    assert pl._subs_now(2) == ["hello Cubamaki"]
    p.replace_in_subs("Cubamaki", "Kuwemaki", media.load_srt)
    assert pl._subs_now(2) == ["hello Kuwemaki"]


def test_sub_dialog_values(app):
    from sedit.sub_dialog import SubDialog
    d = SubDialog(None, "Edit", "old", 10.0, 12.0, 30.0)
    d.text.setPlainText("  new\ntext ")
    d.end.setText("0:00:13.5")
    d._ok()
    assert d.result_values == ("new text", 10.0, 13.5)
    d2 = SubDialog(None, "Edit", "x", 10.0, 12.0, 30.0)
    d2.end.setText("9")              # ends before it starts: refused, dialog stays open
    d2._ok()
    assert d2.result_values is None


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_sub_dialog_ctrl_enter_saves(app, key):
    from sedit.sub_dialog import SubDialog
    d = SubDialog(None, "Edit", "old", 10.0, 12.0, 30.0)
    d.show()
    d.activateWindow()
    d.text.setFocus()
    d.text.setPlainText("fixed")
    for w in (d.text, d.end):              # from the text box and from a time field
        d.result_values = None
        d.setResult(0)
        QTest.keyClick(w, key, Qt.KeyboardModifier.ControlModifier)
        assert d.result_values == ("fixed", 10.0, 12.0)
        assert d.result() == SubDialog.DialogCode.Accepted
    assert d.text.toPlainText() == "fixed"   # Ctrl+Enter didn't insert a newline


def _cut_x(w, p):
    return w.x_of(p.clips[0].length)          # the cut between clip 1 (0-10) and clip 2 (10-20)


def test_resize_at_cut_prefers_selected_clip(widget):
    w, p, seeks = widget
    a, b = p.clips
    y = int(w.lane_rects()["video"].center().y())
    for dx in (-3, 0, 3):                      # just left of, on, and just right of the cut
        pos = QPoint(int(_cut_x(w, p)) + dx, y)
        w.select([])
        h = w.hit(pos)
        assert (h.item, h.edge) == (a, "out")  # nothing selected: left clip's out edge, as before
        w.select([b.id])
        h = w.hit(pos)
        assert (h.item, h.edge) == (b, "in")   # right clip selected: its in edge wins
        w.select([a.id])
        h = w.hit(pos)
        assert (h.item, h.edge) == (a, "out")


def test_drag_cut_resizes_selected_clip(widget):
    w, p, seeks = widget
    a, b = p.clips
    w.select([b.id])
    y = int(w.lane_rects()["video"].center().y())
    x = int(_cut_x(w, p))
    QTest.mousePress(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(x, y))
    QTest.mouseMove(w, QPoint(x + 40, y))      # 2 s to the right
    QTest.mouseRelease(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(x + 40, y))
    assert (a.sin, a.sout) == (0, 10)          # left clip untouched
    assert abs(b.sin - 22) < 0.1 and b.sout == 30   # right clip's in point moved
    assert seeks == []


def _drag(w, a, b):
    QTest.mousePress(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, a)
    mid = QPoint((a.x() + b.x()) // 2, a.y())
    QTest.mouseMove(w, mid)
    QTest.mouseMove(w, b)
    QTest.mouseRelease(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, b)


def test_overlay_start_snaps_to_cut(widget):
    w, p, seeks = widget
    o = p.overlays[0]                                  # 2-6 s; cut between clips at 10 s
    y = int(w.lane_rects()["overlay"].center().y())
    _drag(w, QPoint(int(w.x_of(3)), y), QPoint(int(w.x_of(3 + 8.2)), y))   # start lands at 10.2: 4 px off
    assert abs(o.start - 10) < 1e-6 and abs(o.end - 14) < 1e-6


def test_overlay_end_snaps_to_cut(widget):
    w, p, seeks = widget
    o = p.overlays[0]
    y = int(w.lane_rects()["overlay"].center().y())
    _drag(w, QPoint(int(w.x_of(3)), y), QPoint(int(w.x_of(3 + 3.8)), y))   # end lands at 9.8: 4 px off the cut
    assert abs(o.end - 10) < 1e-6 and abs(o.start - 6) < 1e-6


def test_overlay_far_from_snap_points_moves_freely(widget):
    w, p, seeks = widget
    o = p.overlays[0]
    y = int(w.lane_rects()["overlay"].center().y())
    _drag(w, QPoint(int(w.x_of(3)), y), QPoint(int(w.x_of(3 + 15)), y))    # 17-21: nothing within 9 px
    assert abs(o.start - 17) < 0.06 and abs(o.dur - 4) < 1e-6


def test_snap_guide_matches_the_snapped_edge(widget):
    w, p, seeks = widget
    y = int(w.lane_rects()["overlay"].center().y())
    QTest.mousePress(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(int(w.x_of(3)), y))
    QTest.mouseMove(w, QPoint(int(w.x_of(5)), y))
    QTest.mouseMove(w, QPoint(int(w.x_of(3 + 8.2)), y))                    # start near the 10 s cut
    assert w._snap_line == 10 and w._drag["ghost"] == (10, 14)
    QTest.mouseRelease(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(int(w.x_of(11.2)), y))


def test_marker_snaps_to_cut(widget):
    w, p, seeks = widget
    m = p.add_marker(4, "Chapter")
    x0 = int(w.x_of(4))
    _drag(w, QPoint(x0, tl.RULER // 2), QPoint(int(w.x_of(9.8)), tl.RULER // 2))
    assert abs(m.t - 10) < 1e-6
    assert seeks == []                                  # dragging a marker doesn't move the playhead
