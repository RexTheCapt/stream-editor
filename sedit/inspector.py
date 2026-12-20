"""Property panel for whatever is selected (clip, overlay, music, marker) or the project settings."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton,
                               QScrollArea, QSpinBox, QVBoxLayout, QWidget)

from .model import AudioClip, Clip, Marker, Overlay, fmt_t, parse_t


def dspin(lo, hi, step=0.1, dec=2, suffix=""):
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setDecimals(dec)
    s.setKeyboardTracking(False)
    if suffix:
        s.setSuffix(suffix)
    return s


class TimeEdit(QLineEdit):
    committed = Signal(float)

    def __init__(self):
        super().__init__()
        self.setPlaceholderText("h:mm:ss.ms")
        self.editingFinished.connect(self._commit)
        self._v = None

    def set(self, v):
        self._v = v
        self.setText(fmt_t(v))

    def _commit(self):
        try:
            v = parse_t(self.text())
        except Exception:
            self.set(self._v or 0)
            return
        if self._v is None or abs(v - self._v) > 1e-4:
            self._v = v
            self.committed.emit(v)


class ColorButton(QPushButton):
    picked = Signal(str)

    def __init__(self):
        super().__init__()
        self.clicked.connect(self._pick)
        self.value = "#ffffff"

    def set(self, c):
        self.value = c
        self.setText(c)
        self.setStyleSheet(f"background:{c}; color:{'#000' if QColor(c).lightness() > 128 else '#fff'}")

    def _pick(self):
        c = QColorDialog.getColor(QColor(self.value), self, "Colour")
        if c.isValid():
            self.set(c.name())
            self.picked.emit(c.name())


class Inspector(QScrollArea):
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.project = None
        self.item = None
        self._loading = False
        self.body = QWidget()
        self.lay = QVBoxLayout(self.body)
        self.lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.setWidget(self.body)
        self.setMinimumWidth(300)

    def set_project(self, p):
        self.project = p
        self.show_item(None)

    def _clear(self):
        while self.lay.count():
            w = self.lay.takeAt(0).widget()
            if w:
                w.deleteLater()

    def _do(self, fn):
        if self._loading:
            return
        self._own = True
        try:
            fn()
        except Exception as ex:  # noqa: BLE001
            self._own = False
            self.status.emit(str(ex))
            self.refresh()
        finally:
            self._own = False

    _own = False

    def refresh(self):
        """Rebuild after an edit made elsewhere (timeline, Claude, undo). Edits made in this panel already
        show their value, and rebuilding would steal focus from the field being edited."""
        if self._own:
            return
        if self.item is not None and self.project is not None:
            try:
                self.item = self.project.find(self.item.id)
            except Exception:
                self.item = None
        self.show_item(self.item)

    def show_item(self, item):
        self.item = item
        self._loading = True
        self._clear()
        try:
            if self.project is None:
                return
            if isinstance(item, Clip):
                self._clip(item)
            elif isinstance(item, Overlay):
                self._overlay(item)
            elif isinstance(item, AudioClip):
                self._music(item)
            elif isinstance(item, Marker):
                self._marker(item)
            else:
                self._settings()
        finally:
            self._loading = False

    # ------------------------------------------------------------ forms
    def _title(self, text):
        l = QLabel(f"<b>{text}</b>")
        self.lay.addWidget(l)

    def _clip(self, c):
        p = self.project
        src = p.sources[c.src]
        self._title(f"Video clip {c.id}")
        g = QGroupBox("Clip")
        f = QFormLayout(g)
        lab = QLineEdit(c.label)
        lab.editingFinished.connect(lambda: self._do(lambda: p.update(c.id, label=lab.text())))
        f.addRow("Label", lab)
        f.addRow("Source", QLabel(f"{src.id}  {src.path.rsplit('/', 1)[-1]}"))
        f.addRow("Timeline", QLabel(f"{fmt_t(p.clip_start(c.id))}  ({c.length:.3f}s)"))
        tin, tout = TimeEdit(), TimeEdit()
        tin.set(c.sin)
        tout.set(c.sout)
        tin.committed.connect(lambda v: self._do(lambda: p.trim(c.id, sin=v)))
        tout.committed.connect(lambda v: self._do(lambda: p.trim(c.id, sout=v)))
        f.addRow("Source in", tin)
        f.addRow("Source out", tout)
        vol = dspin(-60, 24, 0.5, 1, " dB")
        vol.setValue(c.volume_db)
        vol.valueChanged.connect(lambda v: self._do(lambda: p.update(c.id, volume_db=v)))
        f.addRow("Volume", vol)
        fi, fo = dspin(0, 10, 0.1, 2, " s"), dspin(0, 10, 0.1, 2, " s")
        fi.setValue(c.fade_in)
        fo.setValue(c.fade_out)
        fi.valueChanged.connect(lambda v: self._do(lambda: p.update(c.id, fade_in=v)))
        fo.valueChanged.connect(lambda v: self._do(lambda: p.update(c.id, fade_out=v)))
        f.addRow("Fade in", fi)
        f.addRow("Fade out", fo)
        self.lay.addWidget(g)

        ag = QGroupBox("Audio tracks heard in this clip")
        gl = QGridLayout(ag)
        for row, a in enumerate(src.audio):
            k = str(a["index"])
            cb = QCheckBox(f"A{a['index'] + 1}  {a['title']}")
            cb.setChecked(k in c.audio)
            gain = dspin(-60, 24, 0.5, 1, " dB")
            gain.setValue(c.audio.get(k, 0.0))
            gain.setEnabled(k in c.audio)

            def changed(_=None, k=k, cb=cb, gain=gain):
                new = dict(c.audio)
                if cb.isChecked():
                    new[k] = gain.value()
                else:
                    new.pop(k, None)
                gain.setEnabled(cb.isChecked())
                self._do(lambda: p.set_audio(c.id, new))
            cb.toggled.connect(changed)
            gain.valueChanged.connect(changed)
            gl.addWidget(cb, row, 0)
            gl.addWidget(gain, row, 1)
        btns = QHBoxLayout()
        b1 = QPushButton("Apply to all clips")
        b1.setToolTip("Give every clip from the same source this track selection")
        b1.clicked.connect(lambda: self._do(lambda: self._audio_to_all(c)))
        b2 = QPushButton("Make default")
        b2.setToolTip("New clips get this track selection")
        b2.clicked.connect(lambda: self._do(lambda: self._audio_default(c)))
        btns.addWidget(b1)
        btns.addWidget(b2)
        gl.addLayout(btns, len(src.audio), 0, 1, 2)
        self.lay.addWidget(ag)

    def _audio_to_all(self, c):
        with self.project.edit("audio to all clips"):
            for x in self.project.clips:
                if x.src == c.src or len(self.project.sources[x.src].audio) >= max([int(k) + 1 for k in c.audio] or [0]):
                    self.project.set_audio(x.id, dict(c.audio))

    def _audio_default(self, c):
        with self.project.edit("default audio"):
            self.project.settings.default_audio = dict(c.audio)
        self.status.emit(f"new clips will use tracks {c.audio}")

    def _overlay(self, o):
        p = self.project
        self._title(f"{'Text' if o.kind == 'text' else 'Image'} overlay {o.id}")
        g = QGroupBox("Timing")
        f = QFormLayout(g)
        st = TimeEdit()
        st.set(o.start)
        st.committed.connect(lambda v: self._do(lambda: p.set_times(o.id, start=v)))
        du = dspin(0.1, 36000, 0.5, 2, " s")
        du.setValue(o.dur)
        du.valueChanged.connect(lambda v: self._do(lambda: p.set_times(o.id, dur=v)))
        fade = dspin(0, 5, 0.1, 2, " s")
        fade.setValue(o.fade)
        fade.valueChanged.connect(lambda v: self._do(lambda: p.update(o.id, fade=v)))
        f.addRow("Start", st)
        f.addRow("Duration", du)
        f.addRow("Fade", fade)
        self.lay.addWidget(g)
        g2 = QGroupBox("Look")
        f2 = QFormLayout(g2)
        if o.kind == "text":
            te = QPlainTextEdit(o.text)
            te.setFixedHeight(70)
            ap = QPushButton("Apply text")
            ap.clicked.connect(lambda: self._do(lambda: p.update(o.id, text=te.toPlainText())))
            f2.addRow("Text", te)
            f2.addRow("", ap)
            font = QComboBox()
            font.addItems(["ExtraBold", "SemiBold", "Black"])
            font.setCurrentText(o.font)
            font.currentTextChanged.connect(lambda v: self._do(lambda: p.update(o.id, font=v)))
            f2.addRow("Font", font)
            size = QSpinBox()
            size.setRange(8, 400)
            size.setKeyboardTracking(False)
            size.setSuffix(f" px @{p.settings.height}p")
            size.setValue(int(round(o.size * p.settings.height)))
            size.valueChanged.connect(lambda v: self._do(lambda: p.update(o.id, size=v / p.settings.height)))
            f2.addRow("Size", size)
            col = ColorButton()
            col.set(o.color)
            col.picked.connect(lambda v: self._do(lambda: p.update(o.id, color=v)))
            f2.addRow("Colour", col)
            box = QCheckBox("Background box")
            box.setChecked(o.box)
            box.toggled.connect(lambda v: self._do(lambda: p.update(o.id, box=v)))
            f2.addRow("", box)
            bcol = ColorButton()
            bcol.set(o.box_color)
            bcol.picked.connect(lambda v: self._do(lambda: p.update(o.id, box_color=v)))
            f2.addRow("Box colour", bcol)
            bop = dspin(0, 1, 0.05, 2)
            bop.setValue(o.box_opacity)
            bop.valueChanged.connect(lambda v: self._do(lambda: p.update(o.id, box_opacity=v)))
            f2.addRow("Box opacity", bop)
        else:
            path = QLineEdit(o.path)
            path.setReadOnly(True)
            br = QPushButton("Choose image…")

            def choose():
                fn, _ = QFileDialog.getOpenFileName(self, "Image", o.path or "", "Images (*.png *.jpg *.jpeg *.webp)")
                if fn:
                    self._do(lambda: p.update(o.id, path=fn))
            br.clicked.connect(choose)
            f2.addRow("File", path)
            f2.addRow("", br)
            size = dspin(0.01, 1.0, 0.01, 3)
            size.setValue(o.size)
            size.valueChanged.connect(lambda v: self._do(lambda: p.update(o.id, size=v)))
            f2.addRow("Width (of frame)", size)
        x, y = dspin(-0.5, 1.5, 0.01, 3), dspin(-0.5, 1.5, 0.01, 3)
        x.setValue(o.x)
        y.setValue(o.y)
        x.valueChanged.connect(lambda v: self._do(lambda: p.update(o.id, x=v)))
        y.valueChanged.connect(lambda v: self._do(lambda: p.update(o.id, y=v)))
        f2.addRow("X (0-1)", x)
        f2.addRow("Y (0-1)", y)
        op = dspin(0, 1, 0.05, 2)
        op.setValue(o.opacity)
        op.valueChanged.connect(lambda v: self._do(lambda: p.update(o.id, opacity=v)))
        f2.addRow("Opacity", op)
        pos = QHBoxLayout()
        for name, (px, py) in {"↖": (0.03, 0.05), "↙": (0.03, 0.80), "⊙": (0.4, 0.45), "↗": (0.7, 0.05), "↘": (0.7, 0.80)}.items():
            b = QPushButton(name)
            b.setFixedWidth(34)
            b.setToolTip("Quick position")
            b.clicked.connect(lambda _=False, px=px, py=py: self._do(lambda: p.update(o.id, x=px, y=py)))
            pos.addWidget(b)
        w = QWidget()
        w.setLayout(pos)
        f2.addRow("Place", w)
        self.lay.addWidget(g2)

    def _music(self, a):
        p = self.project
        self._title(f"Music / SFX {a.id}")
        g = QGroupBox(a.path.rsplit("/", 1)[-1])
        f = QFormLayout(g)
        st, sin, sout = TimeEdit(), TimeEdit(), TimeEdit()
        st.set(a.start)
        sin.set(a.sin)
        sout.set(a.sout)
        st.committed.connect(lambda v: self._do(lambda: p.set_times(a.id, start=v)))
        sin.committed.connect(lambda v: self._do(lambda: p.update(a.id, sin=v)))
        sout.committed.connect(lambda v: self._do(lambda: p.update(a.id, sout=v)))
        f.addRow("Timeline start", st)
        f.addRow("File in", sin)
        f.addRow("File out", sout)
        gain = dspin(-60, 24, 0.5, 1, " dB")
        gain.setValue(a.gain_db)
        gain.valueChanged.connect(lambda v: self._do(lambda: p.update(a.id, gain_db=v)))
        f.addRow("Gain", gain)
        fi, fo = dspin(0, 30, 0.1, 2, " s"), dspin(0, 30, 0.1, 2, " s")
        fi.setValue(a.fade_in)
        fo.setValue(a.fade_out)
        fi.valueChanged.connect(lambda v: self._do(lambda: p.update(a.id, fade_in=v)))
        fo.valueChanged.connect(lambda v: self._do(lambda: p.update(a.id, fade_out=v)))
        f.addRow("Fade in", fi)
        f.addRow("Fade out", fo)
        self.lay.addWidget(g)

    def _marker(self, m):
        p = self.project
        self._title(f"Marker {m.id}")
        g = QGroupBox()
        f = QFormLayout(g)
        lab = QLineEdit(m.label)
        lab.editingFinished.connect(lambda: self._do(lambda: p.update(m.id, label=lab.text())))
        t = TimeEdit()
        t.set(m.t)
        t.committed.connect(lambda v: self._do(lambda: p.set_times(m.id, v)))
        ch = QCheckBox("YouTube chapter")
        ch.setChecked(m.chapter)
        ch.toggled.connect(lambda v: self._do(lambda: p.update(m.id, chapter=v)))
        f.addRow("Label", lab)
        f.addRow("Time", t)
        f.addRow("", ch)
        self.lay.addWidget(g)

    def _settings(self):
        p = self.project
        s = p.settings
        self._title("Project")
        g = QGroupBox("Output")
        f = QFormLayout(g)
        w, h = QSpinBox(), QSpinBox()
        for sp, v in ((w, s.width), (h, s.height)):
            sp.setRange(16, 7680)
            sp.setSingleStep(2)
            sp.setKeyboardTracking(False)
            sp.setValue(v)

        def setres():
            with p.edit("resolution"):
                p.settings.width, p.settings.height = w.value() // 2 * 2, h.value() // 2 * 2
        w.valueChanged.connect(lambda _: self._do(setres))
        h.valueChanged.connect(lambda _: self._do(setres))
        f.addRow("Width", w)
        f.addRow("Height", h)
        fps = dspin(1, 240, 1, 3)
        fps.setValue(s.fps)

        def setfps(v):
            with p.edit("fps"):
                p.settings.fps = v
        fps.valueChanged.connect(lambda v: self._do(lambda: setfps(v)))
        f.addRow("FPS", fps)
        lu = dspin(-40, -5, 0.5, 1, " LUFS")
        lu.setValue(s.loudness_lufs)

        def setlu(v):
            with p.edit("loudness"):
                p.settings.loudness_lufs = v
        lu.valueChanged.connect(lambda v: self._do(lambda: setlu(v)))
        f.addRow("Loudness", lu)
        cq = QSpinBox()
        cq.setRange(10, 40)
        cq.setValue(s.cq)
        cq.setKeyboardTracking(False)

        def setcq(v):
            with p.edit("quality"):
                p.settings.cq = v
        cq.valueChanged.connect(lambda v: self._do(lambda: setcq(v)))
        f.addRow("NVENC CQ (lower = better)", cq)
        out = QLineEdit(s.output)
        out.setPlaceholderText("chosen on export")

        def setout():
            with p.edit("output path"):
                p.settings.output = out.text().strip()
        out.editingFinished.connect(lambda: self._do(setout))
        f.addRow("Output file", out)
        self.lay.addWidget(g)
        info = QLabel(f"Timeline {fmt_t(p.video_duration)} · {len(p.clips)} clips · {len(p.overlays)} overlays · "
                      f"{len(p.music)} music · {len(p.chapters())} chapters")
        info.setWordWrap(True)
        self.lay.addWidget(info)
        tip = QLabel("<small>Keys: Space play/pause · J/K/L shuttle · ←/→ frame · Shift+←/→ 1 s · S split · "
                     "Del delete · Ctrl+Z / Ctrl+Shift+Z undo/redo · M marker · I/O mark in/out in source view · "
                     "E append, Shift+E insert at playhead · Ctrl+wheel zoom · \\ fit · double-click an audio "
                     "segment to toggle that track</small>")
        tip.setWordWrap(True)
        self.lay.addWidget(tip)
