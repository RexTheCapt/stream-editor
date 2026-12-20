"""Timeline widget: ruler + markers, overlay lane, video lane (filmstrip), one lane per OBS audio track
(waveforms, per-clip on/off), music lane. Mouse: click or drag on the ruler to move the playhead; clicks in
the lanes only select (never seek). Drag a body to move, drag an edge
to trim or extend, Ctrl+wheel to zoom, wheel to scroll, double-click an audio segment to toggle that track
for the clip. Edits are applied once on release, so one drag = one undo step."""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QMenu, QWidget

from . import media
from .model import AudioClip, Clip, Marker, Overlay

RULER = 26
LANE_OV = 30
LANE_V = 64
LANE_A = 34
LANE_M = 34
HEAD = 118         # lane header width
EDGE = 7           # px grab zone for trimming
SNAP_PX = 9

C_BG = QColor("#15181d")
C_LANE = QColor("#1c2027")
C_LANE2 = QColor("#20252d")
C_HEAD = QColor("#262b33")
C_TEXT = QColor("#d8dde6")
C_DIM = QColor("#7d8794")
C_CLIP = QColor("#2f6db3")
C_CLIP_SEL = QColor("#4d95e8")
C_OV = QColor("#8a5bd6")
C_OV_IMG = QColor("#3f9b8e")
C_AUD = QColor("#2c8a52")
C_AUD_OFF = QColor("#3a3f47")
C_MUS = QColor("#b07a2c")
C_PLAY = QColor("#ff4f4f")
C_MARK = QColor("#ffb000")
C_SNAP = QColor("#ffe08a")


@dataclass
class Hit:
    kind: str           # clip | overlay | music | marker | audio | ruler | empty
    item: object = None
    edge: str | None = None     # "in" | "out" | None (body)
    track: int | None = None


class Timeline(QWidget):
    seek_requested = Signal(float)
    selection_changed = Signal(list)
    status = Signal(str)
    edit_marker = Signal(object)
    request_split = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.project = None
        self.pps = 8.0              # pixels per second
        self.scroll = 0.0           # seconds at the left edge of the lanes
        self.playhead = 0.0
        self.selected: list[str] = []
        self.follow = True
        self._drag = None
        self._snap_line = None
        self._peaks = {}            # source path -> list of arrays (per track) or None
        self._thumbs = {}           # source path -> [(t, path)]
        self._pix = {}              # thumb path -> QPixmap
        self._music_peaks = {}
        self.setMinimumHeight(RULER + LANE_OV + LANE_V + LANE_A * 2 + LANE_M + 10)

    # ------------------------------------------------------------ data
    def set_project(self, p):
        self.project = p
        self.selected = []
        self.refresh_media()
        self.fit()

    def refresh_media(self):
        if not self.project:
            return
        for s in self.project.sources.values():
            pk = media.load_peaks(s.path, len(s.audio)) if s.audio else []
            self._peaks[s.path] = pk
            self._thumbs[s.path] = media.list_thumbs(s.path)
        self._fix_height()
        self.update()

    def n_tracks(self):
        if not self.project or not self.project.sources:
            return 1
        return max(1, max(len(s.audio) for s in self.project.sources.values()))

    def track_titles(self):
        titles = {}
        for s in self.project.sources.values() if self.project else []:
            for a in s.audio:
                titles.setdefault(a["index"], a.get("title") or f"track {a['index'] + 1}")
        return [titles.get(i, f"track {i + 1}") for i in range(self.n_tracks())]

    def _fix_height(self):
        h = RULER + LANE_OV + LANE_V + LANE_A * self.n_tracks() + LANE_M + 6
        self.setMinimumHeight(h)

    # ------------------------------------------------------------ geometry
    def x_of(self, t):
        return HEAD + (t - self.scroll) * self.pps

    def t_of(self, x):
        return max(0.0, (x - HEAD) / self.pps + self.scroll)

    def lane_rects(self):
        w = self.width()
        y = RULER
        lanes = {"overlay": QRectF(0, y, w, LANE_OV)}
        y += LANE_OV
        lanes["video"] = QRectF(0, y, w, LANE_V)
        y += LANE_V
        for i in range(self.n_tracks()):
            lanes[f"a{i}"] = QRectF(0, y, w, LANE_A)
            y += LANE_A
        lanes["music"] = QRectF(0, y, w, LANE_M)
        return lanes

    def fit(self):
        if not self.project:
            return
        d = max(10.0, self.project.duration)
        self.pps = max(0.02, (self.width() - HEAD - 20) / d)
        self.scroll = 0.0
        self.update()

    def zoom(self, factor, at_x=None):
        at_x = HEAD + (self.width() - HEAD) / 2 if at_x is None else at_x
        t = self.t_of(at_x)
        self.pps = max(0.01, min(600.0, self.pps * factor))
        self.scroll = max(0.0, t - (at_x - HEAD) / self.pps)
        self.update()

    def set_playhead(self, t):
        self.playhead = t
        if self.follow and not self._drag:
            vis = (self.width() - HEAD) / self.pps
            if t > self.scroll + vis * 0.95 or t < self.scroll:
                self.scroll = max(0.0, t - vis * 0.1)
        self.update()

    # ------------------------------------------------------------ painting
    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.fillRect(self.rect(), C_BG)
        if not self.project:
            p.setPen(C_DIM)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Open or create a project")
            return
        lanes = self.lane_rects()
        for i, (name, r) in enumerate(lanes.items()):
            p.fillRect(r, C_LANE if i % 2 else C_LANE2)
        p.setClipRect(QRectF(HEAD, 0, self.width() - HEAD, self.height()))
        self._paint_clips(p, lanes)
        self._paint_overlays(p, lanes["overlay"])
        self._paint_music(p, lanes["music"])
        self._paint_ghost(p, lanes)
        p.setClipping(False)
        self._paint_ruler(p)
        self._paint_heads(p, lanes)
        # playhead + snap line
        x = self.x_of(self.playhead)
        if x >= HEAD:
            p.setPen(QPen(C_PLAY, 1.5))
            p.drawLine(QPointF(x, 0), QPointF(x, self.height()))
            p.setBrush(C_PLAY)
            p.drawPolygon(QPolygonF([QPointF(x - 6, 0), QPointF(x + 6, 0), QPointF(x, 9)]))
        if self._snap_line is not None:
            sx = self.x_of(self._snap_line)
            p.setPen(QPen(C_SNAP, 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(sx, RULER), QPointF(sx, self.height()))

    def _paint_ruler(self, p):
        p.fillRect(QRectF(0, 0, self.width(), RULER), QColor("#101317"))
        vis = (self.width() - HEAD) / self.pps
        steps = [0.1, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600]
        step = next((s for s in steps if s * self.pps >= 70), 3600)
        t = (self.scroll // step) * step
        f = QFont()
        f.setPixelSize(10)
        p.setFont(f)
        while t <= self.scroll + vis + step:
            x = self.x_of(t)
            if x >= HEAD:
                p.setPen(C_DIM)
                p.drawLine(QPointF(x, RULER - 8), QPointF(x, RULER))
                h, r = divmod(t, 3600)
                m, s = divmod(r, 60)
                lab = (f"{int(h)}:{int(m):02}:{s:04.1f}" if step < 1 else f"{int(h)}:{int(m):02}:{int(s):02}") if h else \
                      (f"{int(m)}:{s:04.1f}" if step < 1 else f"{int(m)}:{int(s):02}")
                p.setPen(C_TEXT)
                p.drawText(QPointF(x + 3, 11), lab)
            t += step
        # markers
        for m in self.project.markers:
            x = self.x_of(m.t)
            if x < HEAD - 5:
                continue
            sel = m.id in self.selected
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#ffffff") if sel else (C_MARK if m.chapter else QColor("#6fb3ff")))
            p.drawPolygon(QPolygonF([QPointF(x - 5, 13), QPointF(x + 5, 13), QPointF(x, RULER - 1)]))
            if m.label and self.pps * 10 > 30:
                p.setPen(C_MARK if m.chapter else QColor("#6fb3ff"))
                p.drawText(QPointF(x + 6, RULER - 3), m.label[:40])

    def _paint_heads(self, p, lanes):
        f = QFont()
        f.setPixelSize(11)
        p.setFont(f)
        titles = self.track_titles()
        mute = self.project.settings.lane_mute
        for name, r in lanes.items():
            hr = QRectF(0, r.top(), HEAD - 2, r.height() - 1)
            p.fillRect(hr, C_HEAD)
            p.setPen(C_TEXT)
            if name == "overlay":
                txt = "Overlays"
            elif name == "video":
                txt = "V1  Video"
            elif name == "music":
                txt = "Music / SFX"
            else:
                i = int(name[1:])
                txt = f"A{i + 1} {titles[i]}"
                muted = mute.get(str(i))
                mb = QRectF(HEAD - 26, r.top() + 7, 20, r.height() - 14)
                p.fillRect(mb, QColor("#c0392b") if muted else QColor("#3a404a"))
                p.drawText(mb, Qt.AlignmentFlag.AlignCenter, "M")
                if muted:
                    p.fillRect(QRectF(HEAD, r.top(), self.width() - HEAD, r.height()), QColor(0, 0, 0, 90))
            p.setPen(C_TEXT)
            fm = QFontMetrics(f)
            p.drawText(QRectF(6, r.top(), HEAD - 34, r.height()), Qt.AlignmentFlag.AlignVCenter,
                       fm.elidedText(txt, Qt.TextElideMode.ElideRight, HEAD - 34))

    def _paint_clips(self, p, lanes):
        vr = lanes["video"]
        f = QFont()
        f.setPixelSize(11)
        p.setFont(f)
        for c, st in zip(self.project.clips, self.project.starts()):
            x0, x1 = self.x_of(st), self.x_of(st + c.length)
            if x1 < HEAD or x0 > self.width():
                continue
            r = QRectF(x0, vr.top() + 2, max(1.0, x1 - x0), vr.height() - 4)
            sel = c.id in self.selected
            p.fillRect(r, C_CLIP_SEL if sel else C_CLIP)
            src = self.project.sources.get(c.src)
            if src:
                self._paint_filmstrip(p, r, src, c)
            p.setPen(QPen(QColor("#ffffff") if sel else QColor("#0d2340"), 2 if sel else 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(r)
            if r.width() > 40:
                lab = c.label or f"{c.src} {media_fmt(c.sin)}"
                p.fillRect(QRectF(r.left() + 1, r.top() + 1, min(r.width() - 2, QFontMetrics(f).horizontalAdvance(lab) + 8), 15),
                           QColor(0, 0, 0, 150))
                p.setPen(QColor("#ffffff"))
                p.drawText(QRectF(r.left() + 4, r.top() + 1, r.width() - 6, 15), Qt.AlignmentFlag.AlignVCenter, lab)
            if c.fade_in > 0:
                fw = c.fade_in * self.pps
                p.setPen(QPen(QColor("#ffffff"), 1))
                p.drawLine(QPointF(r.left(), r.bottom()), QPointF(r.left() + fw, r.top()))
            if c.fade_out > 0:
                fw = c.fade_out * self.pps
                p.setPen(QPen(QColor("#ffffff"), 1))
                p.drawLine(QPointF(r.right() - fw, r.top()), QPointF(r.right(), r.bottom()))
            # audio lanes for this clip
            for i in range(self.n_tracks()):
                ar = lanes[f"a{i}"]
                seg = QRectF(x0, ar.top() + 2, max(1.0, x1 - x0), ar.height() - 4)
                has = src is not None and i < len(src.audio)
                on = has and str(i) in c.audio
                if not has:
                    continue
                p.fillRect(seg, C_AUD if on else C_AUD_OFF)
                self._paint_wave(p, seg, src, i, c.sin, c.sout, on)
                p.setPen(QPen(QColor("#ffffff") if sel else QColor("#10301e"), 1))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(seg)
                g = c.audio.get(str(i))
                if on and g and seg.width() > 50:
                    p.setPen(QColor("#ffffff"))
                    p.drawText(QRectF(seg.left() + 3, seg.top(), 60, 13), Qt.AlignmentFlag.AlignVCenter, f"{g:+g} dB")

    def _paint_filmstrip(self, p, r, src, c):
        th = self._thumbs.get(src.path)
        if not th:
            return
        h = r.height() - 18
        tw = h * 16 / 9
        if tw < 8:
            return
        n = int(r.width() // tw) + 1
        x = r.left()
        left_vis = max(r.left(), HEAD)
        times = [t for t, _ in th]
        import bisect
        for k in range(n):
            if x + tw < left_vis:
                x += tw
                continue
            if x > self.width():
                break
            st = c.sin + (x - r.left()) / self.pps
            j = min(len(th) - 1, max(0, bisect.bisect_left(times, st) - (0 if bisect.bisect_left(times, st) == 0 else 1)))
            path = th[j][1]
            pm = self._pix.get(path)
            if pm is None:
                pm = QPixmap(str(path))
                self._pix[path] = pm
            w = min(tw, r.right() - x)
            if w > 1 and not pm.isNull():
                p.drawPixmap(QRectF(x, r.top() + 16, w, h), pm, QRectF(0, 0, pm.width() * w / tw, pm.height()))
            x += tw

    def _paint_wave(self, p, seg, src, track, sin, sout, on):
        pk = self._peaks.get(src.path)
        if not pk or track >= len(pk) or pk[track] is None:
            return
        arr = pk[track]
        x0 = max(seg.left(), HEAD)
        x1 = min(seg.right(), self.width())
        if x1 <= x0:
            return
        cols = int(x1 - x0)
        a = sin + (x0 - seg.left()) / self.pps
        b = sin + (x1 - seg.left()) / self.pps
        ia, ib = int(a * media.PEAKS_PER_SEC), int(b * media.PEAKS_PER_SEC)
        ia, ib = max(0, ia), min(len(arr), max(ia + 1, ib))
        if ib <= ia:
            return
        chunk = arr[ia:ib]
        import numpy as np
        if len(chunk) >= cols:
            edges = np.linspace(0, len(chunk), cols + 1).astype(int)
            vals = np.maximum.reduceat(chunk, edges[:-1])
        else:
            vals = np.interp(np.linspace(0, len(chunk) - 1, cols), np.arange(len(chunk)), chunk)
        vals = np.sqrt(np.clip(vals, 0, 1))      # sqrt: quieter speech still visible
        mid = seg.center().y()
        hh = seg.height() / 2 - 2
        path = QPainterPath()
        path.moveTo(x0, mid)
        for k, v in enumerate(vals):
            path.lineTo(x0 + k, mid - v * hh)
        for k in range(len(vals) - 1, -1, -1):
            path.lineTo(x0 + k, mid + vals[k] * hh)
        path.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(200, 255, 215, 170) if on else QColor(150, 155, 165, 90))
        p.drawPath(path)

    def _paint_overlays(self, p, lr):
        f = QFont()
        f.setPixelSize(11)
        p.setFont(f)
        # stack overlapping overlays into sub-rows
        rows = []
        for o in sorted(self.project.overlays, key=lambda o: o.start):
            for i, end in enumerate(rows):
                if o.start >= end - 1e-6:
                    rows[i] = o.end
                    o._row = i
                    break
            else:
                o._row = len(rows)
                rows.append(o.end)
        n = max(1, len(rows))
        rh = (lr.height() - 4) / n
        for o in self.project.overlays:
            x0, x1 = self.x_of(o.start), self.x_of(o.end)
            if x1 < HEAD or x0 > self.width():
                continue
            r = QRectF(x0, lr.top() + 2 + o._row * rh, max(2.0, x1 - x0), rh - 1)
            sel = o.id in self.selected
            col = C_OV if o.kind == "text" else C_OV_IMG
            p.fillRect(r, col.lighter(140) if sel else col)
            p.setPen(QPen(QColor("#ffffff") if sel else col.darker(160), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(r)
            p.setPen(QColor("#ffffff"))
            lab = ("T " + o.text.replace("\n", " ")) if o.kind == "text" else ("▣ " + o.path.rsplit("/", 1)[-1])
            p.drawText(r.adjusted(3, 0, -2, 0), Qt.AlignmentFlag.AlignVCenter, lab)

    def _paint_music(self, p, lr):
        f = QFont()
        f.setPixelSize(11)
        p.setFont(f)
        for a in self.project.music:
            x0, x1 = self.x_of(a.start), self.x_of(a.end)
            if x1 < HEAD or x0 > self.width():
                continue
            r = QRectF(x0, lr.top() + 2, max(2.0, x1 - x0), lr.height() - 4)
            sel = a.id in self.selected
            p.fillRect(r, C_MUS.lighter(140) if sel else C_MUS)
            pk = self._music_peaks.get(a.path)
            if pk is None and a.path not in self._music_peaks:
                pl = media.load_peaks(a.path, 1)
                self._music_peaks[a.path] = pl[0] if pl and pl[0] is not None else None
                pk = self._music_peaks[a.path]
            if pk is not None:
                self._peaks.setdefault(a.path, [pk])
                fake = type("S", (), {"path": a.path})
                self._paint_wave(p, r, fake, 0, a.sin, a.sout, True)
            p.setPen(QPen(QColor("#ffffff") if sel else C_MUS.darker(170), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(r)
            p.setPen(QColor("#ffffff"))
            p.drawText(r.adjusted(3, 0, -2, 0), Qt.AlignmentFlag.AlignVCenter, f"♪ {a.label}  {a.gain_db:+g} dB")

    def _paint_ghost(self, p, lanes):
        d = self._drag
        if not d or not d.get("moved"):
            return
        p.setPen(QPen(QColor("#ffffff"), 1, Qt.PenStyle.DashLine))
        p.setBrush(QColor(255, 255, 255, 40))
        item = d["hit"].item
        if d["mode"] == "move_clip":
            x = self.x_of(d["drop_t"])
            vr = lanes["video"]
            p.setPen(QPen(C_SNAP, 3))
            p.drawLine(QPointF(x, vr.top()), QPointF(x, vr.bottom()))
            return
        if isinstance(item, Marker) and "ghost" in d:     # a marker: show where it will land, ruler to bottom
            x = self.x_of(d["ghost"][0])
            p.setPen(QPen(QColor("#ffb000"), 2, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(x, 0), QPointF(x, self.height()))
            return
        if d["mode"] in ("move", "trim"):
            a, b = d["ghost"]
            lane = lanes["overlay"] if isinstance(item, Overlay) else lanes["music"] if isinstance(item, AudioClip) \
                else lanes["video"]
            p.drawRect(QRectF(self.x_of(a), lane.top() + 1, self.x_of(b) - self.x_of(a), lane.height() - 2))

    # ------------------------------------------------------------ hit testing
    def hit(self, pos):
        x, y = pos.x(), pos.y()
        if not self.project:
            return Hit("empty")
        if x < HEAD:
            lanes = self.lane_rects()
            for name, r in lanes.items():
                if r.contains(pos) and name.startswith("a"):
                    return Hit("header", track=int(name[1:]), edge="mute" if x > HEAD - 28 else None)
            return Hit("empty")
        t = self.t_of(x)
        if y < RULER:
            for m in self.project.markers:
                if abs(self.x_of(m.t) - x) <= 6:
                    return Hit("marker", m)
            return Hit("ruler")
        lanes = self.lane_rects()

        def edge_of(x0, x1):
            if abs(x - x0) <= EDGE and x1 - x0 > EDGE * 2.5:
                return "in"
            if abs(x - x1) <= EDGE:
                return "out"
            return None

        def pick(kind, spans):
            """spans: [(item, x0, x1)] in lane order. Where two items' grab zones overlap (e.g. the cut between
            two clips), a selected item wins, so the clip you selected is the one that gets resized; otherwise
            the first match in lane order, as before."""
            cands = []
            for it, x0, x1 in spans:
                if x0 - EDGE <= x <= x1 + EDGE:
                    e = edge_of(x0, x1)
                    if e or x0 <= x <= x1:
                        cands.append((it, e))
            if not cands:
                return Hit("empty")
            sel = [c for c in cands if c[0].id in self.selected]
            it, e = (sorted(sel, key=lambda c: c[1] is None)[0] if sel else cands[0])
            return Hit(kind, it, e)

        if lanes["video"].contains(pos):
            return pick("clip", [(c, self.x_of(st), self.x_of(st + c.length))
                                 for c, st in zip(self.project.clips, self.project.starts())])
        if lanes["overlay"].contains(pos):
            lr = lanes["overlay"]
            n = max(1, max((getattr(q, "_row", 0) for q in self.project.overlays), default=0) + 1)
            rh = (lr.height() - 4) / n
            spans = []
            for o in sorted(self.project.overlays, key=lambda o: -getattr(o, "_row", 0)):
                row = getattr(o, "_row", 0)
                if lr.top() + 2 + row * rh <= y <= lr.top() + 2 + (row + 1) * rh:
                    spans.append((o, self.x_of(o.start), self.x_of(o.end)))
            return pick("overlay", spans)
        if lanes["music"].contains(pos):
            return pick("music", [(a, self.x_of(a.start), self.x_of(a.end)) for a in self.project.music])
        for name, r in lanes.items():
            if name.startswith("a") and r.contains(pos):
                i, c, _ = self.project.clip_at(t)
                if c is not None:
                    return Hit("audio", c, track=int(name[1:]))
        return Hit("empty")

    def snap(self, t, exclude=()):
        pts = [s for s in self.project.snap_points() if not any(abs(s - e) < 1e-6 for e in exclude)]
        pts.append(self.playhead)
        best, bd = None, SNAP_PX / self.pps
        for s in pts:
            if abs(s - t) < bd:
                best, bd = s, abs(s - t)
        self._snap_line = best
        return t if best is None else best

    # ------------------------------------------------------------ mouse
    def mousePressEvent(self, e):
        if not self.project:
            return
        pos = e.position()
        h = self.hit(pos)
        if e.button() == Qt.MouseButton.RightButton:
            self._context(h, e.globalPosition().toPoint(), self.t_of(pos.x()))
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return
        t = self.t_of(pos.x())
        if h.kind == "header":
            if h.edge == "mute":
                from .commands import dispatch
                on = not self.project.settings.lane_mute.get(str(h.track))
                dispatch(self, ["lane-mute", str(h.track), "on" if on else "off"])
            return
        if h.kind == "ruler":
            # only the ruler moves the playhead (click or drag); clicks in the lanes just select
            self._drag = {"mode": "scrub", "hit": h}
            self.seek_requested.emit(t)
            return
        if h.kind == "empty":
            if not (e.modifiers() & Qt.KeyboardModifier.ControlModifier):
                self._select([])
            return
        item = h.item
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            sel = list(self.selected)
            sel.remove(item.id) if item.id in sel else sel.append(item.id)
            self._select(sel)
        elif item.id not in self.selected:
            self._select([item.id])
        mode = "trim" if h.edge else ("move_clip" if h.kind == "clip" else "move")
        if h.kind == "audio":
            mode = "none"
        self._drag = {"mode": mode, "hit": h, "x0": pos.x(), "t0": t, "moved": False}
        if h.kind == "marker":
            self._drag["mode"] = "move"
        self._update_ghost(t)

    def mouseMoveEvent(self, e):
        pos = e.position()
        d = self._drag
        if not d:
            h = self.hit(pos)
            self.setCursor(Qt.CursorShape.SizeHorCursor if h.edge in ("in", "out") else
                           Qt.CursorShape.PointingHandCursor if h.kind in ("clip", "overlay", "music", "marker")
                           else Qt.CursorShape.ArrowCursor)
            return
        t = self.t_of(pos.x())
        if d["mode"] == "scrub":
            self.seek_requested.emit(t)
            return
        if d["mode"] == "none":
            return
        if abs(pos.x() - d["x0"]) > 3:
            d["moved"] = True
        self._update_ghost(t)
        self.update()

    def _update_ghost(self, t):
        d = self._drag
        if not d or d["mode"] in ("scrub", "none"):
            return
        item = d["hit"].item
        dt = t - d["t0"]
        if isinstance(item, Clip):
            st = self.project.clip_start(item.id)
            if d["mode"] == "move_clip":
                d["drop_t"] = self.snap(t, exclude=())
                return
            src = self.project.sources[item.src]
            if d["hit"].edge == "in":
                nin = min(max(0.0, item.sin + dt), item.sout - 0.1)
                new_start = self.snap(st + (nin - item.sin))
                nin = min(max(0.0, item.sin + (new_start - st)), item.sout - 0.1)
                d["delta"] = nin - item.sin
                d["ghost"] = (st, st + item.sout - nin)
            else:
                end = self.snap(st + item.length + dt, exclude=(st + item.length,))
                nout = max(min(src.duration, item.sin + (end - st)), item.sin + 0.1)
                d["delta"] = nout - item.sout
                d["ghost"] = (st, st + nout - item.sin)
        elif isinstance(item, Marker):
            d["new_t"] = self.snap(max(0.0, item.t + dt), exclude=(item.t,))
            d["ghost"] = (d["new_t"], d["new_t"])
        else:
            a0, a1 = item.start, item.end
            if d["mode"] == "move":
                ns = max(0.0, a0 + dt)
                dur = a1 - a0
                # snap whichever edge (start or end) is nearest a snap point; the guide line shows that point
                s1 = self.snap(ns, exclude=(a0, a1))
                l1 = self._snap_line
                s2 = self.snap(ns + dur, exclude=(a0, a1))
                l2 = self._snap_line
                opts = [(abs(s1 - ns), s1, l1)] if l1 is not None else []
                if l2 is not None:
                    opts.append((abs(s2 - (ns + dur)), s2 - dur, l2))
                if opts:
                    _, ns, self._snap_line = min(opts, key=lambda o: o[0])
                else:
                    self._snap_line = None
                d["new_start"] = max(0.0, ns)
                d["ghost"] = (d["new_start"], d["new_start"] + a1 - a0)
            elif d["hit"].edge == "in":
                ns = min(self.snap(max(0.0, a0 + dt), exclude=(a0,)), a1 - 0.1)
                d["delta"] = ns - a0
                d["ghost"] = (ns, a1)
            else:
                ne = max(self.snap(a1 + dt, exclude=(a1,)), a0 + 0.1)
                d["delta"] = ne - a1
                d["ghost"] = (a0, ne)

    def mouseReleaseEvent(self, e):
        d, self._drag = self._drag, None
        self._snap_line = None
        if not d:
            return
        item = d["hit"].item
        try:
            if d.get("moved"):
                if d["mode"] == "move_clip":
                    self.project.move_to_time(item.id, d["drop_t"])
                elif d["mode"] == "trim":
                    if abs(d.get("delta", 0)) > 1e-4:
                        self.project.trim_edge(item.id, d["hit"].edge, d["delta"])
                elif d["mode"] == "move":
                    if isinstance(item, Marker):
                        self.project.set_times(item.id, d["new_t"])
                    else:
                        self.project.set_times(item.id, d["new_start"])
        except Exception as ex:   # noqa: BLE001
            self.status.emit(str(ex))
        self.update()

    def mouseDoubleClickEvent(self, e):
        h = self.hit(e.position())
        if h.kind == "audio":
            self.project.toggle_track(h.item.id, h.track)
            on = str(h.track) in h.item.audio
            self.status.emit(f"{h.item.id}: track A{h.track + 1} {'on' if on else 'off'}")
        elif h.kind == "marker":
            self.edit_marker.emit(h.item)
        elif h.kind == "ruler":
            m = self.project.add_marker(self.t_of(e.position().x()), "Chapter")
            self.edit_marker.emit(m)

    def wheelEvent(self, e):
        dy = e.angleDelta().y() or e.angleDelta().x()
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.25 if dy > 0 else 0.8, e.position().x())
        else:
            self.scroll = max(0.0, self.scroll - dy / 120 * 80 / self.pps)
            self.follow = False
            self.update()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.update()

    # ------------------------------------------------------------ selection / menus
    def _select(self, ids):
        self.selected = ids
        self.selection_changed.emit(ids)
        self.update()

    def select(self, ids):
        self._select(list(ids))

    def _context(self, h, gpos, t):
        m = QMenu(self)
        p = self.project
        if h.item is not None and h.item.id not in self.selected:
            self._select([h.item.id])

        def act(text, fn, enabled=True):
            a = QAction(text, m)
            a.setEnabled(enabled)
            a.triggered.connect(lambda: self._safe(fn))
            m.addAction(a)
        act("Split here", lambda: p.split(t))
        act("Split all lanes here", lambda: p.split(t, lanes=("video", "overlays", "music")))
        if h.item is not None:
            m.addSeparator()
            act("Duplicate", lambda: p.duplicate(h.item.id))
            act("Delete", lambda: p.delete(self.selected or [h.item.id]))
        if isinstance(h.item, Clip):
            c = h.item
            src = p.sources[c.src]
            sub = m.addMenu("Audio tracks")
            for a in src.audio:
                k = str(a["index"])
                ac = QAction(f"A{a['index'] + 1} {a['title']}", sub)
                ac.setCheckable(True)
                ac.setChecked(k in c.audio)
                ac.triggered.connect(lambda checked, k=k: self._safe(lambda: p.toggle_track(c.id, k, checked)))
                sub.addAction(ac)
            act("Fade in/out 0.5 s", lambda: p.update(c.id, fade_in=0.5, fade_out=0.5))
            act("Remove fades", lambda: p.update(c.id, fade_in=0, fade_out=0))
        m.addSeparator()
        act("Add chapter marker here", lambda: self.edit_marker.emit(p.add_marker(t, "Chapter")))
        act("Add text here", lambda: p.add_text(t, 4, "Text"))
        m.exec(gpos)

    def _safe(self, fn):
        try:
            fn()
        except Exception as ex:  # noqa: BLE001
            self.status.emit(str(ex))


def media_fmt(t):
    h, r = divmod(t, 3600)
    m, s = divmod(r, 60)
    return f"{int(h)}:{int(m):02}:{int(s):02}"
