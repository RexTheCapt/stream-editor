"""Viewer: libmpv rendered into a QOpenGLWidget, with overlays and subtitles painted on top by Qt.

Timeline mode plays the video lane as one mpv EDL (clips end to end), so mpv's time == timeline time.
Source mode plays one recording for picking in/out points. Per-clip audio track choices are applied when
the playhead enters a clip with a different mix (plain `aid` switch for one track at 0 dB, otherwise a
lavfi-complex amix graph). Overlays are drawn with the same Montserrat fonts and coordinates the exporter
uses, so the preview matches the render closely.
"""
from __future__ import annotations

import locale
import os
from pathlib import Path

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetricsF, QImage, QOpenGLContext, QPainter, QPen
from PySide6.QtOpenGLWidgets import QOpenGLWidget

locale.setlocale(locale.LC_NUMERIC, "C")   # libmpv refuses to start under a non-C numeric locale
import mpv  # noqa: E402

from .render import FONT_DIR, GREEN, ORANGE  # noqa: E402

WEIGHTS = {"SemiBold": QFont.Weight.DemiBold, "ExtraBold": QFont.Weight.ExtraBold, "Black": QFont.Weight.Black}
_FAMILIES: dict[str, str] = {}


def font_family(weight):
    if weight not in _FAMILIES:
        fid = QFontDatabase.addApplicationFont(str(FONT_DIR / f"Montserrat-{weight}.ttf"))
        fams = QFontDatabase.applicationFontFamilies(fid) if fid >= 0 else []
        _FAMILIES[weight] = fams[0] if fams else "Sans"
    return _FAMILIES[weight]


def overlay_font(weight, px):
    f = QFont(font_family(weight))
    f.setPixelSize(max(1, int(round(px))))
    f.setWeight(WEIGHTS.get(weight, QFont.Weight.Bold))
    return f


class Player(QOpenGLWidget):
    time_changed = Signal(float)       # current position (timeline or source time, see .mode)
    _mpv_update = Signal()
    _pos_update = Signal(float)
    pause_changed = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(320, 180)
        self.project = None
        self.load_srt = None
        self.mode = "timeline"          # or "source"
        self.source_id = None
        self.show_subs = True
        self.show_overlays = True
        self.in_point = None             # source monitor marks
        self.out_point = None
        self._edl_path = None
        self._edl_sig = None
        self._audio_sig = None
        self._img_cache: dict[str, QImage] = {}
        self._pos = 0.0
        self._ctx = None
        locale.setlocale(locale.LC_NUMERIC, "C")   # QApplication resets it to the user's locale
        self.mpv = mpv.MPV(vo="libmpv", hwdec="auto-safe", keep_open="yes", sid="no", sub_auto="no",
                           osd_level=0, input_default_bindings=False, input_vo_keyboard=False, hr_seek="yes",
                           pause=True, idle="yes", audio_display="no", loglevel="error")
        self._mpv_update.connect(self.update)
        self._pos_update.connect(self._on_pos)
        self.mpv.observe_property("time-pos", lambda _n, v: v is not None and self._pos_update.emit(float(v)))
        self.mpv.observe_property("pause", lambda _n, v: self.pause_changed.emit(bool(v)))
        self._seek_after_load = None
        self.mpv.register_event_callback(self._on_event)

    # ------------------------------------------------------------ GL
    def initializeGL(self):
        def gpa(_ctx, name):
            ctx = QOpenGLContext.currentContext()
            addr = ctx.getProcAddress(name.decode()) if ctx else 0
            return int(addr) if addr else 0
        self._gpa = mpv.MpvGlGetProcAddressFn(gpa)
        self._ctx = mpv.MpvRenderContext(self.mpv, "opengl", opengl_init_params={"get_proc_address": self._gpa})
        self._ctx.update_cb = self._mpv_update.emit

    def paintGL(self):
        if not self._ctx:
            return
        r = self.devicePixelRatio()
        self._reset_gl_state()
        self._ctx.render(flip_y=True, opengl_fbo={"w": int(self.width() * r), "h": int(self.height() * r),
                                                   "fbo": self.defaultFramebufferObject()})
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        try:
            self._paint_extras(p)
        finally:
            p.end()

    # glPixelStorei targets, then capabilities: QPainter's GL paint engine (overlays, subtitles) leaves e.g.
    # GL_UNPACK_ROW_LENGTH / scissor / blend set after each frame. mpv then uploads its dither texture with the
    # wrong row layout on the next frame, which shows as rows of coloured dots over dark areas of the video.
    # The export never goes through this path, so only the preview had the artifacts.
    _PIXEL_STORE = ((0x0CF5, 4), (0x0CF2, 0), (0x0CF3, 0), (0x0CF4, 0), (0x806E, 0), (0x806D, 0),   # UNPACK_*
                    (0x0D05, 4), (0x0D02, 0), (0x0D03, 0), (0x0D04, 0))                            # PACK_*
    _DISABLE = (0x0C11, 0x0BE2, 0x0B90, 0x0B71, 0x0B44)  # SCISSOR, BLEND, STENCIL, DEPTH, CULL_FACE

    def _reset_gl_state(self):
        ctx = QOpenGLContext.currentContext()
        if not ctx:
            return
        f = ctx.functions()
        for pname, val in self._PIXEL_STORE:
            f.glPixelStorei(pname, val)
        for cap in self._DISABLE:
            f.glDisable(cap)

    def closeEvent(self, e):
        self.shutdown()
        super().closeEvent(e)

    def shutdown(self):
        if self._ctx:
            self.makeCurrent()
            self._ctx.free()
            self._ctx = None
        try:
            self.mpv.terminate()
        except Exception:
            pass

    # ------------------------------------------------------------ geometry
    def frame_rect(self):
        """Where the video frame sits in the widget (letterboxed to the project aspect)."""
        if self.mode == "source" and self.project and self.source_id in self.project.sources:
            s = self.project.sources[self.source_id]
            W, H = s.width, s.height
        elif self.project:
            W, H = self.project.settings.width, self.project.settings.height
        else:
            W, H = 16, 9
        w, h = self.width(), self.height()
        scale = min(w / W, h / H)
        fw, fh = W * scale, H * scale
        return QRectF((w - fw) / 2, (h - fh) / 2, fw, fh)

    # ------------------------------------------------------------ painting overlays / subs / marks
    def _paint_extras(self, p):
        fr = self.frame_rect()
        if self.mode == "source":
            self._paint_source_marks(p, fr)
            return
        if not self.project:
            return
        t = self._pos
        if self.show_overlays:
            for o in sorted(self.project.overlays, key=lambda o: o.start):
                if o.start <= t < o.end:
                    self._paint_overlay(p, fr, o, t)
        if self.show_subs and self.load_srt:
            self._paint_subs(p, fr, t)

    def _paint_overlay(self, p, fr, o, t):
        a = o.opacity
        if o.fade > 0:
            a *= max(0.0, min(1.0, (t - o.start) / o.fade, (o.end - t) / o.fade))
        if a <= 0:
            return
        S = self.project.settings
        k = fr.height() / S.height
        x, y = fr.left() + o.x * fr.width(), fr.top() + o.y * fr.height()
        p.save()
        p.setOpacity(a)
        if o.kind == "text":
            px = max(8, round(o.size * S.height)) * k
            f = overlay_font(o.font, px)
            fm = QFontMetricsF(f)
            lines = o.text.split("\n")
            lh = fm.ascent() + fm.descent()
            tw = max((fm.horizontalAdvance(l) for l in lines), default=0)
            th = lh * len(lines)
            if o.box:
                pad = max(4, round(round(o.size * S.height) * 0.34)) * k
                bc = QColor(o.box_color)
                bc.setAlphaF(max(0.0, min(1.0, o.box_opacity)))
                p.fillRect(QRectF(x - pad, y - pad, tw + 2 * pad, th + 2 * pad), bc)
            else:
                p.setPen(QColor(0, 0, 0, 150))
                p.setFont(f)
                for i, l in enumerate(lines):
                    p.drawText(x + 2 * k, y + 2 * k + fm.ascent() + i * lh, l)
            p.setPen(QColor(o.color))
            p.setFont(f)
            for i, l in enumerate(lines):
                p.drawText(x, y + fm.ascent() + i * lh, l)
        elif o.kind == "image" and o.path:
            img = self._img_cache.get(o.path)
            if img is None and Path(o.path).exists():
                img = QImage(o.path)
                self._img_cache[o.path] = img
            if img is not None and not img.isNull():
                w = o.size * fr.width()
                h = w * img.height() / max(1, img.width())
                p.drawImage(QRectF(x, y, w, h), img)
        p.restore()

    def _paint_subs(self, p, fr, t):
        cues = [c for c in self._subs_now(t)]
        if not cues:
            return
        px = fr.height() * 0.034
        f = overlay_font("SemiBold", px)
        fm = QFontMetricsF(f)
        p.setFont(f)
        y = fr.bottom() - fr.height() * 0.05
        for text in reversed(cues):
            lines = self._wrap(text, fm, fr.width() * 0.85)
            for line in reversed(lines):
                w = fm.horizontalAdvance(line)
                x = fr.left() + (fr.width() - w) / 2
                p.fillRect(QRectF(x - 8, y - fm.ascent() - 4, w + 16, fm.ascent() + fm.descent() + 8), QColor(0, 0, 0, 140))
                col = ORANGE if text.startswith("COPILOT:") else GREEN if text.startswith("ATC:") else "#ffffff"
                p.setPen(QColor(col))
                p.drawText(x, y, line)
                y -= fm.ascent() + fm.descent() + 8

    def _subs_now(self, t):
        hit = self.project.to_source(t)
        if not hit:
            return []
        st = hit[1]       # this project's subtitle edits applied, same as the export
        return [text for a, b, text, _ref, _st in self.project.source_cues(hit[0], self.load_srt) if a <= st < b][-2:]

    @staticmethod
    def _wrap(text, fm, maxw):
        words, lines, cur = text.split(), [], ""
        for w in words:
            nxt = (cur + " " + w).strip()
            if fm.horizontalAdvance(nxt) > maxw and cur:
                lines.append(cur)
                cur = w
            else:
                cur = nxt
        if cur:
            lines.append(cur)
        return lines

    def _paint_source_marks(self, p, fr):
        p.setPen(QPen(QColor("#ffb000"), 2))
        f = QFont()
        f.setPixelSize(16)
        f.setBold(True)
        p.setFont(f)
        txt = "SOURCE  "
        if self.in_point is not None:
            txt += f"IN {fmt(self.in_point)}  "
        if self.out_point is not None:
            txt += f"OUT {fmt(self.out_point)}  "
        if self.in_point is not None and self.out_point is not None:
            txt += f"({self.out_point - self.in_point:.2f}s)"
        p.fillRect(QRectF(fr.left() + 8, fr.top() + 8, QFontMetricsF(f).horizontalAdvance(txt) + 16, 26),
                   QColor(0, 0, 0, 170))
        p.drawText(fr.left() + 16, fr.top() + 27, txt)

    # ------------------------------------------------------------ loading
    def _on_event(self, ev):
        pass

    def set_project(self, project, load_srt):
        self.project = project
        self.load_srt = load_srt
        self._edl_sig = None
        # start where the project was saved (refresh() loads the timeline at _pos)
        t = min(max(0.0, getattr(project, "playhead", 0.0)), max(0.0, project.video_duration - 0.05))
        self._pos = self._tl_pos = t
        self.refresh(force=True)
        self.time_changed.emit(t)

    def edl_text(self):
        lines = ["# mpv EDL v0"]
        for c in self.project.clips:
            path = self.project.sources[c.src].path
            lines.append(f"%{len(path.encode())}%{path},{c.sin:.6f},{c.length:.6f}")
        return "\n".join(lines) + "\n"

    def refresh(self, force=False):
        """Reload the timeline EDL if the video lane changed; keep the playhead."""
        if self.mode != "timeline" or not self.project:
            self.update()
            return
        txt = self.edl_text()
        if not force and txt == self._edl_sig:
            self._audio_sig = None
            self._apply_audio(self._pos)
            self.update()
            return
        self._edl_sig = txt
        self._audio_sig = None
        if not self.project.clips:
            self.mpv.command("stop")
            self.update()
            return
        d = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "stream-editor"
        d.mkdir(parents=True, exist_ok=True)
        self._edl_path = d / f"timeline_{os.getpid()}.edl"
        self._edl_path.write_text(txt)
        pos = min(self._pos, max(0.0, self.project.video_duration - 0.05))
        paused = self.mpv.pause
        self.mpv.loadfile(str(self._edl_path), "replace", start=f"{pos:.3f}")
        self.mpv.pause = paused
        self._pos = pos
        self._apply_audio(pos)

    def show_timeline(self):
        if self.mode != "timeline":
            self.mode = "timeline"
            self._pos = getattr(self, "_tl_pos", 0.0)
            self.refresh(force=True)

    def show_source(self, sid, t=None):
        if self.mode == "timeline":
            self._tl_pos = self._pos
        self.mode = "source"
        self._audio_sig = None
        if self.source_id != sid:
            self.in_point = self.out_point = None
        self.source_id = sid
        src = self.project.sources[sid]
        self._edl_sig = None
        self.mpv["lavfi-complex"] = ""
        self.mpv.loadfile(src.path, "replace", start=f"{t or 0:.3f}")
        self.mpv.pause = True
        self.mpv.aid = 1 if src.audio else "no"
        self._pos = t or 0.0

    # ------------------------------------------------------------ audio mix in preview
    def _apply_audio(self, t):
        if self.mode != "timeline" or not self.project or not self.project.clips:
            return
        _, c, _ = self.project.clip_at(t)
        if c is None:
            return
        mute = self.project.settings.lane_mute
        tracks = [(int(k), g) for k, g in sorted(c.audio.items(), key=lambda kv: int(kv[0])) if not mute.get(k)]
        sig = (tuple(tracks), c.volume_db)
        if sig == self._audio_sig:
            return
        self._audio_sig = sig
        try:
            if not tracks:
                self.mpv["lavfi-complex"] = ""
                self.mpv.aid = "no"
            elif len(tracks) == 1 and tracks[0][1] == 0 and c.volume_db == 0:
                self.mpv["lavfi-complex"] = ""
                self.mpv.aid = tracks[0][0] + 1
            else:
                parts = [f"[aid{k + 1}]volume={g + c.volume_db:.2f}dB[a{k}]" for k, g in tracks]
                mix = "".join(f"[a{k}]" for k, _ in tracks)
                graph = ";".join(parts) + (f";{mix}amix=inputs={len(tracks)}:normalize=0[ao]" if len(tracks) > 1
                                           else f";[a{tracks[0][0]}]anull[ao]")
                self.mpv["lavfi-complex"] = graph
                self.mpv.vid = 1
        except Exception:
            pass

    # ------------------------------------------------------------ transport
    def _on_pos(self, v):
        self._pos = v
        if self.mode == "timeline":
            self._apply_audio(v)
        self.time_changed.emit(v)

    def position(self):
        return self._pos

    def seek(self, t, exact=True):
        if self.mode == "timeline" and self.project:
            t = max(0.0, min(t, max(0.0, self.project.video_duration - 1e-3)))
        else:
            t = max(0.0, t)
        self._pos = t
        try:
            self.mpv.seek(t, "absolute+exact" if exact else "absolute+keyframes")
        except Exception:
            pass
        if self.mode == "timeline":
            self._apply_audio(t)
        self.time_changed.emit(t)
        self.update()

    def toggle_play(self):
        self.mpv.pause = not self.mpv.pause

    def play(self, on=True):
        self.mpv.pause = not on

    def is_playing(self):
        return not self.mpv.pause

    def step(self, frames):
        self.mpv.pause = True
        self.mpv.command("frame-step" if frames > 0 else "frame-back-step")

    def set_speed(self, s):
        self.mpv.speed = s


def fmt(t):
    h, r = divmod(max(0, t), 3600)
    m, s = divmod(r, 60)
    return f"{int(h)}:{int(m):02}:{s:06.3f}"
