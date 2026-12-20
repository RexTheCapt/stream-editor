"""Stream editor main window."""
from __future__ import annotations

import copy
import os
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, QThread, QThreadPool, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QKeySequence, QPalette
from PySide6.QtWidgets import (QAbstractSpinBox, QApplication, QCheckBox, QComboBox, QDockWidget, QFileDialog, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu,
                               QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollBar, QSplitter,
                               QTabWidget, QTextEdit, QToolButton, QVBoxLayout, QWidget)

from . import commands, media, render
from .claude_panel import ClaudePanel
from .inspector import Inspector
from .model import EditError, Marker, Project, fmt_t
from .player import Player
from .server import CommandServer
from .sub_dialog import SubDialog
from .export_window import ExportWindow
from .timeline import Timeline

OBS_DIR = Path.home() / "storage/Videos/OBS"
PROJECTS = OBS_DIR / "projects"
AUTOSAVE = media.CACHE / "autosave.sedit.json"


class Job(QRunnable):
    def __init__(self, fn, done=None):
        super().__init__()
        self.fn, self.done = fn, done

    def run(self):
        try:
            r = self.fn()
        except Exception as ex:  # noqa: BLE001
            r = ex
        if self.done:
            self.done(r)


class Bridge(QObject):
    """Thread -> UI signals."""
    media_ready = Signal()
    moments_ready = Signal(str, list)
    export_progress = Signal(float, str)
    export_done = Signal(object)


class ExportThread(QThread):
    def __init__(self, project, out, bridge):
        super().__init__()
        self.project, self.out, self.bridge = project, out, bridge
        self.cancelled = False

    def run(self):
        try:
            r = render.export(self.project, self.out, media.load_srt,
                              progress=lambda f, m: self.bridge.export_progress.emit(f, m),
                              cancel=lambda: self.cancelled)
        except Exception as ex:  # noqa: BLE001
            r = ex
        self.bridge.export_done.emit(r)


class MainWindow(QMainWindow):
    def __init__(self, path=None):
        super().__init__()
        self.setWindowTitle("Stream Editor")
        self.resize(1700, 1000)
        self.bridge = Bridge()
        self.pool = QThreadPool.globalInstance()
        self.project = Project()
        self.export_thread = None
        self.export_window = None
        self.export_state = {"running": False}
        self.source_sel = None
        self._media_jobs = set()

        # ---------------- widgets
        self.player = Player()
        self.timeline = Timeline()
        self.inspector = Inspector()
        self.claude = ClaudePanel(self.claude_context)
        self.hscroll = QScrollBar(Qt.Orientation.Horizontal)

        center = QWidget()
        cv = QVBoxLayout(center)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.addWidget(self.player, 1)
        cv.addLayout(self._transport())
        tl = QWidget()
        tv = QVBoxLayout(tl)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(0)
        tv.addWidget(self.timeline, 1)
        tv.addWidget(self.hscroll)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(center)
        split.addWidget(tl)
        split.setSizes([620, 380])
        self.setCentralWidget(split)

        self._left_dock()
        rd = QDockWidget("Inspector", self)
        rd.setObjectName("inspector")
        rd.setWidget(self.inspector)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, rd)
        cd = QDockWidget("Claude", self)
        cd.setObjectName("claude")
        cd.setWidget(self.claude)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, cd)
        self.tabifyDockWidget(rd, cd)
        rd.raise_()
        self.claude_dock = cd

        self.progress = QProgressBar()
        self.progress.setMaximumWidth(260)
        self.progress.setVisible(False)
        self.cancel_btn = QPushButton("Cancel export")
        self.cancel_btn.setVisible(False)
        self.cancel_btn.clicked.connect(self.cancel_export)
        self.statusBar().addPermanentWidget(self.progress)
        self.statusBar().addPermanentWidget(self.cancel_btn)
        self._menus()

        # ---------------- wiring
        self.player.time_changed.connect(self._on_time)
        self.player.pause_changed.connect(lambda p: self.play_btn.setText("▶" if p else "❚❚"))
        self.timeline.seek_requested.connect(self._timeline_seek)
        self.timeline.selection_changed.connect(self._on_selection)
        self.timeline.status.connect(self.msg)
        self.timeline.edit_marker.connect(self._edit_marker)
        self.inspector.status.connect(self.msg)
        self.hscroll.valueChanged.connect(self._hscroll)
        self.claude.edited.connect(lambda: self.timeline.update())
        self.bridge.media_ready.connect(self._media_ready)
        self.bridge.moments_ready.connect(self._moments_ready)
        self.bridge.export_progress.connect(self._export_progress)
        self.bridge.export_done.connect(self._export_done)
        self.server = CommandServer(self)
        self.server.command_ran.connect(lambda argv, out: self.msg("sedit " + " ".join(argv[:4])))
        QApplication.instance().installEventFilter(self)
        self.autosave_timer = QTimer(self, interval=60000, timeout=self.autosave)
        self.autosave_timer.start()
        QApplication.instance().applicationStateChanged.connect(self._app_state)
        self.ui_timer = QTimer(self, interval=200, timeout=self._sync_scroll)
        self.ui_timer.start()

        self.set_project(Project())
        if path:
            QTimer.singleShot(0, lambda: self.open_any(path))

    # ------------------------------------------------------------ layout pieces
    def _transport(self):
        h = QHBoxLayout()
        h.setContentsMargins(6, 2, 6, 2)
        self.mode_btn = QPushButton("Timeline")
        self.mode_btn.setCheckable(True)
        self.mode_btn.setToolTip("Tab: switch between the timeline and the source viewer")
        self.mode_btn.clicked.connect(self.toggle_mode)
        h.addWidget(self.mode_btn)
        for txt, fn, tip in (("⏮", lambda: self.seek(0), "Start"), ("◀◀", lambda: self.jump(-5), "Back 5 s"),
                             ("▶", self.player.toggle_play, "Play/pause (Space)"), ("▶▶", lambda: self.jump(5), "Forward 5 s")):
            b = QToolButton()
            b.setText(txt)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            h.addWidget(b)
            if txt == "▶":
                self.play_btn = b
        self.time_lbl = QLabel("0:00:00.000")
        self.time_lbl.setStyleSheet("font-family:monospace; font-size:15px; padding:0 10px")
        h.addWidget(self.time_lbl)
        h.addStretch(1)
        self.in_btn = QPushButton("Mark in (I)")
        self.out_btn = QPushButton("Mark out (O)")
        self.app_btn = QPushButton("Append (E)")
        self.ins_btn = QPushButton("Insert at playhead (Shift+E)")
        self.in_btn.clicked.connect(lambda: self.mark("in"))
        self.out_btn.clicked.connect(lambda: self.mark("out"))
        self.app_btn.clicked.connect(lambda: self.source_to_timeline(False))
        self.ins_btn.clicked.connect(lambda: self.source_to_timeline(True))
        for b in (self.in_btn, self.out_btn, self.app_btn, self.ins_btn):
            h.addWidget(b)
        self._source_buttons(False)
        return h

    def _source_buttons(self, on):
        for b in (self.in_btn, self.out_btn, self.app_btn, self.ins_btn):
            b.setVisible(on)
        self.mode_btn.setText("Source viewer" if on else "Timeline")
        self.mode_btn.setChecked(on)
        self._fill_transcript()               # the transcript follows whichever view is showing

    def _left_dock(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(4, 4, 4, 4)
        v.addWidget(QLabel("<b>Recordings</b>"))
        self.bin = QListWidget()
        self.bin.itemDoubleClicked.connect(lambda it: self.open_source(it.data(Qt.ItemDataRole.UserRole)))
        self.bin.currentItemChanged.connect(lambda it, _: it and self.select_source(it.data(Qt.ItemDataRole.UserRole)))
        v.addWidget(self.bin, 1)
        row = QHBoxLayout()
        b = QPushButton("Add recording…")
        b.clicked.connect(self.add_recording)
        row.addWidget(b)
        b2 = QPushButton("Whole to timeline")
        b2.setToolTip("Append the whole selected recording to the timeline")
        b2.clicked.connect(self.whole_to_timeline)
        row.addWidget(b2)
        v.addLayout(row)
        tabs = QTabWidget()
        tw = QWidget()
        tv = QVBoxLayout(tw)
        tv.setContentsMargins(0, 0, 0, 0)
        th = QHBoxLayout()
        self.tr_label = QLabel("")
        self.tr_label.setStyleSheet("color:#8a94a3")
        self.tr_follow = QCheckBox("Follow")
        self.tr_follow.setChecked(True)
        self.tr_follow.setToolTip("Highlight the line at the playhead and keep it in view")
        th.addWidget(self.tr_label, 1)
        th.addWidget(self.tr_follow)
        sr = QHBoxLayout()
        sr.setSpacing(2)
        self._tr_buttons = []
        for label, tip, fn in (("+", "Add a subtitle line at the playhead", self._sub_add),
                               ("A→B", "Replace a word in every subtitle line (e.g. a name Whisper misheard)",
                                self._sub_replace)):
            b = QToolButton()
            b.setText(label)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            self._tr_buttons.append(b)
        self.tr_search = QLineEdit()
        self.tr_search.setPlaceholderText("Search transcript…")
        self.tr_search.textChanged.connect(self._fill_transcript)
        self.tr_list = QListWidget()
        self.tr_list.setWordWrap(True)
        self.tr_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.tr_list.itemDoubleClicked.connect(self._jump_item)
        self.tr_list.setToolTip("Double-click: jump there · F2: edit line · Del: remove line · right-click for more.\n"
                                "Edits are kept in this project; the recording's .srt is never changed.")
        self.tr_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tr_list.customContextMenuRequested.connect(self._sub_menu)
        tv.addLayout(th)
        sr.addWidget(self.tr_search, 1)
        for b in self._tr_buttons:
            sr.addWidget(b)
        tv.addLayout(sr)
        tv.addWidget(self.tr_list, 1)
        self._tr_cues, self._tr_items, self._tr_cur = [], {}, None
        tabs.addTab(tw, "Transcript")
        mw = QWidget()
        mv = QVBoxLayout(mw)
        mv.setContentsMargins(0, 0, 0, 0)
        self.mo_list = QListWidget()
        self.mo_list.setWordWrap(True)
        self.mo_list.itemDoubleClicked.connect(self._jump_item)
        mv.addWidget(self.mo_list, 1)
        tabs.addTab(mw, "Moments")
        v.addWidget(tabs, 2)
        d = QDockWidget("Media", self)
        d.setObjectName("media")
        d.setWidget(w)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, d)

    def _menus(self):
        mb = self.menuBar()

        def add(menu, text, fn, key=None, tip=None):
            a = QAction(text, self)
            if key:
                a.setShortcut(QKeySequence(key))
                a.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            a.triggered.connect(lambda: self.guard(fn))
            menu.addAction(a)
            return a
        f = mb.addMenu("&File")
        add(f, "New project", self.new_project, "Ctrl+N")
        add(f, "Open project…", self.open_dialog, "Ctrl+O")
        add(f, "Save", self.save, "Ctrl+S")
        add(f, "Save as…", lambda: self.save(ask=True), "Ctrl+Shift+S")
        f.addSeparator()
        add(f, "Add recording…", self.add_recording, "Ctrl+I")
        add(f, "Import ed-longform EDL…", self.import_edl)
        add(f, "Add music / SFX at playhead…", self.add_music)
        add(f, "Add image overlay at playhead…", self.add_image)
        f.addSeparator()
        add(f, "Export…", self.export_dialog, "Ctrl+E")
        f.addSeparator()
        add(f, "Quit", self.close, "Ctrl+Q")
        e = mb.addMenu("&Edit")
        add(e, "Undo", lambda: self.msg(f"undid {self.project.undo() or 'nothing'}"), "Ctrl+Z")
        add(e, "Redo", lambda: self.msg(f"redid {self.project.redo() or 'nothing'}"), "Ctrl+Shift+Z")
        e.addSeparator()
        add(e, "Split at playhead (S)", self.split)
        add(e, "Split all lanes at playhead", lambda: self.project.split(self.player.position(),
                                                                         lanes=("video", "overlays", "music")), "Ctrl+Shift+B")
        add(e, "Delete selected (Del)", self.delete_selected)
        add(e, "Duplicate selected", self.duplicate_selected, "Ctrl+D")
        add(e, "Add text at playhead", self.add_text, "T")
        add(e, "Add chapter marker at playhead (M)", self.add_marker)
        v = mb.addMenu("&View")
        add(v, "Fit timeline (\\)", self.timeline.fit)
        add(v, "Zoom in", lambda: self.timeline.zoom(1.5), "Ctrl+=")
        add(v, "Zoom out", lambda: self.timeline.zoom(1 / 1.5), "Ctrl+-")
        a = add(v, "Show subtitles", lambda: self._toggle("show_subs"))
        a.setCheckable(True)
        a.setChecked(True)
        a = add(v, "Show overlays", lambda: self._toggle("show_overlays"))
        a.setCheckable(True)
        a.setChecked(True)
        add(v, "Claude panel", lambda: (self.claude_dock.show(), self.claude_dock.raise_(), self.claude.input.setFocus()),
            "Ctrl+K")
        h = mb.addMenu("&Help")
        add(h, "sedit commands", lambda: QMessageBox.information(self, "sedit", commands.help_text()[:6000]))

    def _toggle(self, attr):
        setattr(self.player, attr, not getattr(self.player, attr))
        self.player.update()

    # ------------------------------------------------------------ project lifecycle
    def set_project(self, p):
        self.project.listeners.clear()
        self.project = p
        p.listeners.append(self._on_edit)
        self.timeline.set_project(p)
        self.inspector.set_project(p)
        p.refresh_subtitle_files(media.find_srt)            # .srt files made since the project was saved
        self.player.set_project(p, media.load_srt)
        self.player.show_timeline()
        self.timeline.set_playhead(self.player.position())   # saved playhead
        self.timeline.follow = True
        self._source_buttons(False)
        self.reload_sources()
        self._title()
        for s in p.sources.values():
            self._build_media(s.path, len(s.audio))
        for a in p.music:
            self._build_media(a.path, 1, thumbs=False)

    def _app_state(self, state):
        """Back in the editor (e.g. after running stream_subs.py in a terminal): pick up new .srt files."""
        if state == Qt.ApplicationState.ApplicationActive:
            changed = self.project.refresh_subtitle_files(media.find_srt)
            if changed:
                self.reload_sources(keep=True)
                self.msg("subtitles found for " + ", ".join(changed))

    def _on_edit(self, label):
        self._fill_transcript()               # clip times or subtitle edits changed: rebuild the list
        self.timeline.update()
        self.player.refresh()
        self.inspector.refresh()
        self._title()
        self.timeline.selected = [i for i in self.timeline.selected if self._exists(i)]
        for a in self.project.music:
            self._build_media(a.path, 1, thumbs=False)
        self.reload_sources(keep=True)

    def _exists(self, id_):
        try:
            self.project.find(id_)
            return True
        except EditError:
            return False

    def _title(self):
        name = Path(self.project.path).name if self.project.path else "untitled"
        self.setWindowTitle(f"{'• ' if self.project.dirty else ''}{name} — Stream Editor")

    def new_project(self):
        if not self._maybe_save():
            return
        self.set_project(Project())

    def open_dialog(self):
        if not self._maybe_save():
            return
        PROJECTS.mkdir(parents=True, exist_ok=True)
        fn, _ = QFileDialog.getOpenFileName(self, "Open", str(PROJECTS),
                                            "Projects (*.sedit.json);;Recordings (*.mkv *.mp4 *.mov);;ed-longform EDL (edl.json)")
        if fn:
            self.open_any(fn)

    def open_any(self, path):
        path = str(Path(path).expanduser().resolve())
        if path.endswith(".sedit.json"):
            self.set_project(Project.load(path))
            self.msg(f"opened {path}")
        elif path.endswith(".json"):
            p = Project()
            notes = media.import_longform_edl(p, path)
            p._undo.clear()
            self.set_project(p)
            self.msg("imported EDL" + (": " + "; ".join(notes) if notes else ""))
        else:
            self.set_project(Project())
            s = self.add_source_path(path)
            if s:
                self.open_source(s.id)

    def _maybe_save(self):
        if not self.project.dirty or not (self.project.clips or self.project.sources):
            return True
        r = QMessageBox.question(self, "Unsaved changes", "Save the current project first?",
                                 QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard |
                                 QMessageBox.StandardButton.Cancel)
        if r == QMessageBox.StandardButton.Cancel:
            return False
        if r == QMessageBox.StandardButton.Save:
            return bool(self.save())
        return True

    def save(self, ask=False, path=None, interactive=True):
        """interactive=False (sedit/Claude): never open a file dialog, which would block the command."""
        if path:
            path = str(Path(path).expanduser())
        elif not interactive and not self.project.path:
            raise EditError("the project has never been saved: give a path, e.g. sedit save ~/storage/Videos/OBS/"
                            "projects/NAME.sedit.json")
        elif ask or not self.project.path:
            PROJECTS.mkdir(parents=True, exist_ok=True)
            guess = PROJECTS / (Path(next(iter(self.project.sources.values())).path).stem + ".sedit.json"
                                if self.project.sources else "untitled.sedit.json")
            path, _ = QFileDialog.getSaveFileName(self, "Save project", str(guess), "Projects (*.sedit.json)")
            if not path:
                return None
        if path and not path.endswith(".sedit.json"):
            path += ".sedit.json"
        self.project.playhead = self.playhead()
        self.project.save(path)
        Path(str(self.project.path) + ".autosave").unlink(missing_ok=True)
        self._title()
        self.msg(f"saved {self.project.path}")
        return f"saved {self.project.path}"

    def autosave(self):
        if not self.project.dirty or not (self.project.clips or self.project.sources):
            return
        try:
            target = Path(str(self.project.path) + ".autosave") if self.project.path else AUTOSAVE
            target.parent.mkdir(parents=True, exist_ok=True)
            import json
            self.project.playhead = self.playhead()
            target.write_text(json.dumps(self.project.to_file()))
        except Exception as ex:  # noqa: BLE001
            self.msg(f"autosave failed: {ex}")

    def closeEvent(self, e):
        if not self._maybe_save():
            e.ignore()
            return
        exporting = bool(self.export_thread and self.export_thread.isRunning())
        self.server.close()
        self.autosave_timer.stop()
        self.claude.stop()
        self.player.shutdown()
        if exporting:
            # keep exporting: the export renders its own copy of the project, so the editor can go away.
            # A small window follows it and closes when it is done; the app quits with that last window.
            self.export_window = ExportWindow(self.export_state["output"], self.export_state.get("started"),
                                              self.export_state.get("progress", 0.0),
                                              self.export_state.get("message", "exporting"))
            self.bridge.export_progress.connect(self.export_window.on_progress)
            self.bridge.export_done.connect(lambda r: self.export_window.on_done(r, render.Cancelled))
            self.export_window.cancel_requested.connect(self.cancel_export)
            self.export_window.show()
        e.accept()

    # ------------------------------------------------------------ sources
    def add_recording(self):
        fn, _ = QFileDialog.getOpenFileName(self, "Add recording", str(OBS_DIR), "Video (*.mkv *.mp4 *.mov *.webm)")
        if fn:
            s = self.add_source_path(fn)
            if s:
                self.open_source(s.id)

    def add_source_path(self, path):
        try:
            s = self.project.add_source(media.probe(path))
        except Exception as ex:  # noqa: BLE001
            QMessageBox.warning(self, "Cannot add", str(ex))
            return None
        self.reload_sources()
        self._build_media(s.path, len(s.audio))
        return s

    def reload_sources(self, keep=False):
        cur = self.source_sel
        self.bin.blockSignals(True)
        self.bin.clear()
        for s in self.project.sources.values():
            it = QListWidgetItem(f"{s.id}  {Path(s.path).name}\n     {fmt_t(s.duration, ms=False)} · {len(s.audio)} audio"
                                 f" · {'subs' if s.srt else 'no subs'}")
            it.setData(Qt.ItemDataRole.UserRole, s.id)
            it.setToolTip(s.path)
            self.bin.addItem(it)
            if s.id == cur:
                self.bin.setCurrentItem(it)
        self.bin.blockSignals(False)
        if not keep or cur not in self.project.sources:
            first = cur if cur in self.project.sources else next(iter(self.project.sources), None)
            if first:
                self.select_source(first)
        self.timeline._fix_height()

    def select_source(self, sid):
        if sid == self.source_sel and self.mo_list.count():
            return
        self.source_sel = sid
        if self.player.mode == "source":
            self._fill_transcript()
        self._load_moments(sid)

    def _build_media(self, path, ntracks, thumbs=True):
        key = (path, thumbs)
        if key in self._media_jobs or not Path(path).exists():
            return
        self._media_jobs.add(key)

        def work():
            media.build_peaks(path, ntracks)
            if thumbs:
                media.build_thumbs(path)
        self.msg(f"analysing {Path(path).name} (waveforms{', thumbnails' if thumbs else ''})…")
        self.pool.start(Job(work, lambda _r: self.bridge.media_ready.emit()))

    def _media_ready(self):
        self.timeline._music_peaks.clear()
        self.timeline.refresh_media()
        self.msg("waveforms/thumbnails ready")

    def _fill_transcript(self):
        if hasattr(self, "tr_list"):
            keep = (self.tr_list.verticalScrollBar().value(), self.tr_list.currentRow())
            self._fill_transcript_rows()
            self.tr_list.verticalScrollBar().setValue(keep[0])
            if 0 <= keep[1] < self.tr_list.count():
                self.tr_list.setCurrentRow(keep[1])

    def _fill_transcript_rows(self):
        """Timeline mode: the subtitles as they fall on the edit, in timeline time. Source viewer: the
        recording's own transcript, in source time. The line at the playhead is highlighted (see _follow)."""
        if not hasattr(self, "tr_list"):
            return
        self.tr_list.clear()
        self._tr_items, self._tr_cur = {}, None
        q = self.tr_search.text().strip().lower()
        if self.player.mode == "timeline":
            self._tr_kind, sid = "timeline", None
            rows = self.project.timeline_cues(media.load_srt, include_deleted=True)
            self.tr_label.setText("Timeline")
            self.tr_label.setToolTip("Subtitles as they fall on the edit, in timeline time")
            empty = "(no subtitles on the timeline: the clips' recordings have no .srt)" if self.project.clips \
                else "(the timeline is empty)"
        else:
            sid = self.player.source_id or self.source_sel
            s = self.project.sources.get(sid)
            self._tr_kind = "source"
            rows = [(a, b, t, sid, ref, st, 0.0)
                    for a, b, t, ref, st in self.project.source_cues(sid, media.load_srt, include_deleted=True)] \
                if s else []
            self.tr_label.setText(f"Source {sid}" if s else "Source")
            self.tr_label.setToolTip(Path(s.path).name if s else "")
            empty = "(no .srt next to this recording: run stream_subs.py on it)"
        self._tr_cues = [r[:3] for r in rows]
        if not rows:
            self.tr_list.addItem(empty)
            return
        for i, (a, b, text, src, ref, state, off) in enumerate(rows):
            if q and q not in text.lower():
                continue
            mark = {"edited": " ✎", "added": " +"}.get(state, "")
            it = QListWidgetItem(f"{fmt_t(a, ms=False)}{mark}  {text}")
            it.setData(Qt.ItemDataRole.UserRole, (self._tr_kind, sid, a))
            it.setData(Qt.ItemDataRole.UserRole + 1, {"ref": ref, "src": src, "off": off, "state": state,
                                                      "start": a, "end": b, "text": text})
            if state == "deleted":
                f = it.font()
                f.setStrikeOut(True)
                it.setFont(f)
                it.setForeground(QColor("#6b7380"))
                it.setToolTip("Removed in this project (right-click → Restore)")
            elif text.startswith("COPILOT:"):
                it.setForeground(QColor(render.ORANGE))
            if state in ("edited", "added"):
                it.setToolTip("Changed in this project" if state == "edited" else "Added in this project")
            self.tr_list.addItem(it)
            self._tr_items[i] = it
        self._follow(self.player.position(), force=True, scroll=False)

    def _follow(self, t, force=False, scroll=True):
        """Keep the transcript at the playhead: the last line that started is highlighted (bright while it is
        being spoken, dim in the pause after it) and, with Follow on, scrolled to the centre."""
        if not self._tr_cues:
            return
        i = media.last_started(self._tr_cues, t)
        speaking = i is not None and media.cue_index(self._tr_cues, t) == i
        if (i, speaking) == self._tr_cur and not force:
            return
        old = self._tr_items.get(self._tr_cur[0]) if self._tr_cur else None
        if old is not None:
            old.setBackground(QColor(0, 0, 0, 0))
        self._tr_cur = (i, speaking)
        it = self._tr_items.get(i)
        if it is None and i is not None and self._tr_items:   # line hidden by the search: nearest shown one
            shown = [k for k in self._tr_items if k <= i]
            it = self._tr_items[shown[-1]] if shown else None
        if it is not None:
            it.setBackground(QColor("#2d4a6e") if speaking else QColor("#222c38"))
            self._tr_cur = (list(self._tr_items.keys())[list(self._tr_items.values()).index(it)], speaking)
            if self.tr_follow.isChecked() and scroll:
                self.tr_list.scrollToItem(it, QListWidget.ScrollHint.PositionAtCenter)
        elif self.tr_follow.isChecked() and scroll and i is None:
            self.tr_list.scrollToTop()

    # ------------------------------------------------------------ transcript editing (kept in the project)
    def _sub_data(self, it=None):
        it = it or self.tr_list.currentItem()
        return it.data(Qt.ItemDataRole.UserRole + 1) if it else None

    def _sub_run(self, fn, *args, **kw):
        try:
            fn(*args, **kw)
        except EditError as ex:
            self.msg(str(ex))
            return False
        return True

    def _sub_edit(self, it=None):
        d = self._sub_data(it)
        if not d or d["state"] == "deleted":
            return
        dlg = SubDialog(self, "Edit subtitle line", d["text"], d["start"], d["end"], self.player.position())
        if dlg.exec() and dlg.result_values:
            text, a, b = dlg.result_values
            if self._sub_run(self.project.edit_sub, d["ref"], media.load_srt, text=text,
                             start=a - d["off"], end=b - d["off"]):
                self.msg(f"subtitle edited ({d['ref']})")

    def _sub_delete(self):
        items = [i for i in self.tr_list.selectedItems() if self._sub_data(i)]
        live = [self._sub_data(i)["ref"] for i in items if self._sub_data(i)["state"] != "deleted"]
        if not live:
            return
        def go():
            with self.project.edit("delete subtitles"):
                for r in live:
                    self.project.delete_sub(r, media.load_srt)
        if self._sub_run(go):
            self.msg(f"removed {len(live)} subtitle line(s) (Ctrl+Z to undo)")

    def _sub_restore(self):
        refs = [self._sub_data(i)["ref"] for i in self.tr_list.selectedItems()
                if self._sub_data(i) and self._sub_data(i)["state"] in ("edited", "deleted")]
        if not refs:
            return
        def go():
            with self.project.edit("restore subtitles"):
                for r in refs:
                    self.project.restore_sub(r, media.load_srt)
        if self._sub_run(go):
            self.msg(f"restored {len(refs)} line(s) from the .srt")

    def _sub_set_edge(self, edge):
        d = self._sub_data()
        if not d or d["state"] == "deleted":
            return
        t = self.player.position() - d["off"]
        if self._tr_kind == "timeline":
            hit = self.project.to_source(self.player.position())
            if not hit or hit[0] != d["src"]:
                self.msg("the playhead isn't on the same recording as that line")
                return
            t = hit[1]
        self._sub_run(self.project.edit_sub, d["ref"], media.load_srt, **{edge: t})

    def _sub_add(self):
        t = self.player.position()
        if self._tr_kind == "timeline":
            hit = self.project.to_source(t)
            if not hit:
                self.msg("put the playhead on a clip to add a subtitle line there")
                return
            sid, off = hit[0], t - hit[1]
        else:
            sid, off = self.player.source_id, 0.0
            if not sid:
                return
        dlg = SubDialog(self, "Add subtitle line", "", t, t + 2.0, t)
        if dlg.exec() and dlg.result_values:
            text, a, b = dlg.result_values
            if self._sub_run(self.project.add_sub, sid, a - off, b - off, text):
                self.msg("subtitle line added")

    def _sub_replace(self):
        find, ok = QInputDialog.getText(self, "Replace in subtitles", "Find (case-insensitive):",
                                        text=self.tr_search.text())
        if not ok or not find.strip():
            return
        repl, ok = QInputDialog.getText(self, "Replace in subtitles", f"Replace “{find}” with:")
        if not ok:
            return
        n = [0]
        if self._sub_run(lambda: n.__setitem__(0, self.project.replace_in_subs(find, repl, media.load_srt))):
            self.msg(f"changed {n[0]} subtitle line(s) in all recordings (Ctrl+Z to undo)")

    def _sub_menu(self, pos):
        it = self.tr_list.itemAt(pos)
        d = self._sub_data(it)
        m = QMenu(self)
        if d:
            if not it.isSelected():
                self.tr_list.setCurrentItem(it)
            live = d["state"] != "deleted"
            m.addAction("Jump here", lambda: self._jump_item(it))
            a = m.addAction("Edit line…\tF2", lambda: self._sub_edit(it)); a.setEnabled(live)
            a = m.addAction("Start at playhead", lambda: self._sub_set_edge("start")); a.setEnabled(live)
            a = m.addAction("End at playhead", lambda: self._sub_set_edge("end")); a.setEnabled(live)
            m.addSeparator()
            a = m.addAction("Remove line\tDel", self._sub_delete); a.setEnabled(live)
            a = m.addAction("Restore original (from .srt)", self._sub_restore)
            a.setEnabled(d["state"] in ("edited", "deleted"))
            m.addSeparator()
        m.addAction("Add line at playhead…", self._sub_add)
        m.addAction("Replace in all lines…", self._sub_replace)
        m.exec(self.tr_list.viewport().mapToGlobal(pos))

    def _load_moments(self, sid):
        s = self.project.sources.get(sid)
        self.mo_list.clear()
        if not s:
            return
        self.mo_list.addItem("loading clipper markers and journal events…")

        def work():
            out = []
            for line in commands.clipper_markers(s.path):
                out.append(("★ " + line, line.split()[0]))
            try:
                for line in commands.journal_events(s.path, 0.0, s.duration):
                    out.append((line, line.split()[0]))
            except Exception as ex:  # noqa: BLE001
                out.append((f"(journal: {ex})", None))
            out.sort(key=lambda x: x[1] or "")
            return out
        self.pool.start(Job(work, lambda r: self.bridge.moments_ready.emit(sid, r if isinstance(r, list) else
                                                                           [(f"error: {r}", None)])))

    def _moments_ready(self, sid, rows):
        if sid != self.source_sel:
            return
        self.mo_list.clear()
        if not rows:
            self.mo_list.addItem("(no clipper markers or journal events for this recording)")
        for text, t in rows:
            it = QListWidgetItem(text)
            if t:
                from .model import parse_t
                it.setData(Qt.ItemDataRole.UserRole, (sid, parse_t(t)))
            if text.startswith("★"):
                it.setForeground(QColor("#ffb000"))
            self.mo_list.addItem(it)

    def _jump_item(self, it):
        d = it.data(Qt.ItemDataRole.UserRole)
        if not d:
            return
        if len(d) == 3:                       # transcript line
            kind, sid, t = d
            if kind == "timeline":
                self._timeline_seek(t)
            else:
                self.player.seek(t)
            return
        sid, t = d                            # moment (clipper marker / journal event): source time
        self.open_source(sid, max(0.0, t - 2))

    # ------------------------------------------------------------ source viewer
    def open_source(self, sid, t=None):
        if sid not in self.project.sources:
            return
        self.player.show_source(sid, t)
        self._source_buttons(True)
        self.select_source(sid)
        self.player.setFocus()

    def toggle_mode(self):
        if self.player.mode == "timeline":
            sid = self.source_sel or next(iter(self.project.sources), None)
            if sid:
                self.open_source(sid, self.player.position() if self.player.source_id == sid else None)
            else:
                self._source_buttons(False)
        else:
            self.player.show_timeline()
            self._source_buttons(False)
            self.timeline.set_playhead(self.player.position())

    def mark(self, which):
        if self.player.mode != "source":
            return
        t = self.player.position()
        if which == "in":
            self.player.in_point = t
            if self.player.out_point is not None and self.player.out_point <= t:
                self.player.out_point = None
        else:
            self.player.out_point = t
            if self.player.in_point is not None and self.player.in_point >= t:
                self.player.in_point = None
        self.player.update()

    def source_to_timeline(self, at_playhead):
        if self.player.mode != "source":
            return
        sid = self.player.source_id
        src = self.project.sources[sid]
        a = self.player.in_point if self.player.in_point is not None else self.player.position()
        b = self.player.out_point if self.player.out_point is not None else min(src.duration, a + 10)
        if at_playhead:
            t = getattr(self.player, "_tl_pos", self.timeline.playhead)
            c = self.project.insert_at_time(sid, a, b, t)
        else:
            c = self.project.add_clip(sid, a, b)
        self.msg(f"added {c.id} ({c.length:.2f}s) at {fmt_t(self.project.clip_start(c.id))}")
        self.player._tl_pos = self.project.clip_start(c.id) + c.length
        self.player.in_point = self.player.out_point = None
        self.player.update()

    def whole_to_timeline(self):
        sid = self.source_sel
        if sid:
            s = self.project.sources[sid]
            c = self.project.add_clip(sid, 0, s.duration)
            self.msg(f"added {c.id} (whole recording)")

    # ------------------------------------------------------------ transport / timeline sync
    def _on_time(self, t):
        self.time_lbl.setText(fmt_t(t) + ("  (source)" if self.player.mode == "source" else ""))
        self._follow(t)
        if self.player.mode == "timeline":
            self.timeline.set_playhead(t)

    def _timeline_seek(self, t):
        if self.player.mode != "timeline":
            self.player.show_timeline()
            self._source_buttons(False)
        self.timeline.follow = True
        self.player.seek(t)
        self.timeline.set_playhead(min(t, self.project.video_duration))

    def seek(self, t):
        self.player.seek(t)
        if self.player.mode == "timeline":
            self.timeline.set_playhead(t)

    def jump(self, dt):
        self.seek(max(0.0, self.player.position() + dt))

    def _hscroll(self, v):
        if self._syncing:
            return
        self.timeline.scroll = v / 10.0
        self.timeline.follow = False
        self.timeline.update()

    _syncing = False

    def _sync_scroll(self):
        tl = self.timeline
        vis = (tl.width() - 118) / max(tl.pps, 1e-6)
        total = max(self.project.duration, vis)
        self._syncing = True
        self.hscroll.setRange(0, int(max(0, total - vis + vis * 0.1) * 10))
        self.hscroll.setPageStep(int(vis * 10))
        self.hscroll.setValue(int(tl.scroll * 10))
        self._syncing = False

    def _on_selection(self, ids):
        item = None
        if len(ids) == 1:
            try:
                item = self.project.find(ids[0])
            except EditError:
                pass
        self.inspector.show_item(item)

    # ------------------------------------------------------------ edit actions
    def guard(self, fn):
        try:
            fn()
        except EditError as ex:
            self.msg(str(ex))
        except Exception as ex:  # noqa: BLE001
            self.msg(f"{type(ex).__name__}: {ex}")

    def split(self):
        t = self.player.position() if self.player.mode == "timeline" else self.timeline.playhead
        made = self.project.split(t)
        self.msg(f"split at {fmt_t(t)}" if made else "nothing to split at the playhead")

    def delete_selected(self):
        ids = list(self.timeline.selected)
        if ids:
            self.project.delete(ids)
            self.timeline.select([])
            self.msg(f"deleted {' '.join(ids)}")

    def duplicate_selected(self):
        for i in list(self.timeline.selected):
            self.project.duplicate(i)

    def add_text(self):
        o = self.project.add_text(self.timeline.playhead, 4.0, "Text")
        self.timeline.select([o.id])

    def add_marker(self):
        m = self.project.add_marker(self.timeline.playhead, "Chapter")
        self._edit_marker(m)

    def _edit_marker(self, m: Marker):
        txt, ok = QInputDialog.getText(self, "Marker", "Chapter title (empty = keep):", text=m.label)
        if ok and txt.strip():
            self.project.update(m.id, label=txt.strip())
        self.timeline.select([m.id])

    def add_music(self):
        fn, _ = QFileDialog.getOpenFileName(self, "Music / SFX", str(Path.home() / "Music"),
                                            "Audio (*.mp3 *.ogg *.opus *.wav *.flac *.m4a *.aac)")
        if fn:
            a = self.project.add_music(fn, self.timeline.playhead)
            self._build_media(fn, 1, thumbs=False)
            self.timeline.select([a.id])

    def add_image(self):
        fn, _ = QFileDialog.getOpenFileName(self, "Image overlay", str(Path.home() / "Pictures"),
                                            "Images (*.png *.jpg *.jpeg *.webp)")
        if fn:
            o = self.project.add_image(self.timeline.playhead, 5.0, fn)
            self.timeline.select([o.id])

    def import_edl(self):
        fn, _ = QFileDialog.getOpenFileName(self, "ed-longform EDL", str(OBS_DIR / "longform"), "EDL (*.json)")
        if fn and self._maybe_save():
            self.open_any(fn)

    # ------------------------------------------------------------ keys
    def eventFilter(self, obj, ev):
        from PySide6.QtCore import QEvent
        if ev.type() != QEvent.Type.KeyPress or not self.isActiveWindow():
            return False
        fw = QApplication.focusWidget()
        if isinstance(fw, (QLineEdit, QPlainTextEdit, QTextEdit, QAbstractSpinBox)) or \
                (isinstance(fw, QComboBox) and fw.isEditable()):
            return False
        k, mod = ev.key(), ev.modifiers()
        shift = bool(mod & Qt.KeyboardModifier.ShiftModifier)
        ctrl = bool(mod & Qt.KeyboardModifier.ControlModifier)
        if ctrl:
            return False
        K = Qt.Key
        if fw is self.tr_list and k in (K.Key_F2, K.Key_Delete, K.Key_Backspace):
            self._sub_edit() if k == K.Key_F2 else self._sub_delete()
            return True
        acts = {
            K.Key_Space: self.player.toggle_play,
            K.Key_K: lambda: self.player.play(False),
            K.Key_L: lambda: (self.player.set_speed(1.0 if self.player.is_playing() is False else
                                                    min(8.0, self.player.mpv.speed * 2)), self.player.play(True)),
            K.Key_J: lambda: self.jump(-5),
            K.Key_Left: (lambda: self.jump(-1)) if shift else (lambda: self.player.step(-1)),
            K.Key_Right: (lambda: self.jump(1)) if shift else (lambda: self.player.step(1)),
            K.Key_Home: lambda: self.seek(0),
            K.Key_S: self.split,
            K.Key_Delete: self.delete_selected,
            K.Key_Backspace: self.delete_selected,
            K.Key_M: self.add_marker,
            K.Key_I: lambda: self.mark("in"),
            K.Key_O: lambda: self.mark("out"),
            K.Key_E: lambda: self.source_to_timeline(shift),
            K.Key_Tab: self.toggle_mode,
            K.Key_Backslash: self.timeline.fit,
            K.Key_Plus: lambda: self.timeline.zoom(1.5),
            K.Key_Equal: lambda: self.timeline.zoom(1.5),
            K.Key_Minus: lambda: self.timeline.zoom(1 / 1.5),
        }
        fn = acts.get(k)
        if fn is None:
            return False
        if k == K.Key_K or k == K.Key_Space:
            self.player.set_speed(1.0)
        self.guard(fn)
        return True

    # ------------------------------------------------------------ export
    def export_dialog(self):
        if not self.project.clips:
            self.msg("nothing on the timeline")
            return
        default = self.project.settings.output or str(
            OBS_DIR / "longform" / ((Path(self.project.path).name.replace(".sedit.json", "") if self.project.path
                                     else "stream_edit") + ".mp4"))
        fn, _ = QFileDialog.getSaveFileName(self, "Export video", default, "MP4 (*.mp4)")
        if fn:
            self.export_start(fn)

    def export_start(self, path=None):
        if self.export_thread and self.export_thread.isRunning():
            return "an export is already running: see `sedit export-status`"
        if not self.project.clips:
            raise EditError("nothing on the timeline")
        out = path or self.project.settings.output or str(OBS_DIR / "longform" / "stream_edit.mp4")
        out = str(Path(out).expanduser().resolve())
        if not out.endswith(".mp4"):
            out += ".mp4"
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        if self.project.settings.output != out:
            with self.project.edit("output path"):
                self.project.settings.output = out
        snap = Project()
        snap.restore(copy.deepcopy(self.project.snapshot()))
        self.export_state = {"running": True, "output": out, "progress": 0.0, "message": "starting",
                             "started": time.time()}
        self.export_thread = ExportThread(snap, out, self.bridge)
        self.export_thread.start()
        self.progress.setVisible(True)
        self.cancel_btn.setVisible(True)
        self.progress.setValue(0)
        return f"export started -> {out}"

    def export_status(self):
        return dict(self.export_state)

    def cancel_export(self):
        if self.export_thread:
            self.export_thread.cancelled = True

    def _export_progress(self, f, m):
        self.progress.setValue(int(f * 100))
        self.progress.setFormat(f"{m} %p%")
        self.export_state.update(progress=round(f, 3), message=m)

    def _export_done(self, r):
        if getattr(self, "export_window", None) is not None:   # editor already closed: that window reports it
            self.export_state["running"] = False
            return
        self.progress.setVisible(False)
        self.cancel_btn.setVisible(False)
        self.export_state["running"] = False
        if isinstance(r, render.Cancelled):
            self.export_state["message"] = "cancelled"
            self.msg("export cancelled")
        elif isinstance(r, Exception):
            self.export_state["message"] = f"failed: {r}"
            QMessageBox.warning(self, "Export failed", str(r)[-2000:])
        else:
            self.export_state.update(message="done", result=r)
            self.msg(f"exported {r['output']}  ({fmt_t(r['duration'], ms=False)}, {r['subtitles']} subtitle cues, "
                     f"{r['chapters']} chapters, gain {r['gain_db']:+.1f} dB)")

    # ------------------------------------------------------------ ctx for `sedit`
    def playhead(self):
        return self.player.position() if self.player.mode == "timeline" else self.timeline.playhead

    def select(self, ids):
        self.timeline.select(ids)

    def play(self, on):
        if self.player.mode != "timeline":
            self.toggle_mode()
        self.player.play(on)

    def claude_context(self):
        sel = ",".join(self.timeline.selected) or "nothing"
        mode = "" if self.player.mode == "timeline" else f" · source viewer on {self.player.source_id} at {fmt_t(self.player.position())}"
        return (f"project {Path(self.project.path).name if self.project.path else '(unsaved)'} · playhead "
                f"{fmt_t(self.playhead())} · selected {sel}{mode}")

    def screenshot(self, path):
        self.player.update()
        QApplication.processEvents()
        pm = self.grab()
        # QOpenGLWidget content is not in a plain grab on every platform: paint the viewer's own framebuffer in
        from PySide6.QtGui import QPainter
        img = self.player.grabFramebuffer()
        p = QPainter(pm)
        p.drawImage(self.player.mapTo(self, self.player.rect().topLeft()), img.scaled(self.player.size()))
        p.end()
        pm.save(path)
        return path

    def msg(self, text):
        self.statusBar().showMessage(text, 8000)


def dark(app):
    app.setStyle("Fusion")
    pal = QPalette()
    base, alt, text = QColor("#1b1f25"), QColor("#232830"), QColor("#dde3ea")
    for role, col in ((QPalette.ColorRole.Window, alt), (QPalette.ColorRole.WindowText, text),
                      (QPalette.ColorRole.Base, base), (QPalette.ColorRole.AlternateBase, alt),
                      (QPalette.ColorRole.Text, text), (QPalette.ColorRole.Button, QColor("#2b313a")),
                      (QPalette.ColorRole.ButtonText, text), (QPalette.ColorRole.Highlight, QColor("#3d7ccc")),
                      (QPalette.ColorRole.HighlightedText, QColor("#ffffff")), (QPalette.ColorRole.ToolTipBase, base),
                      (QPalette.ColorRole.ToolTipText, text), (QPalette.ColorRole.PlaceholderText, QColor("#7d8794"))):
        pal.setColor(role, col)
    app.setPalette(pal)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("stream-editor")
    app.setDesktopFileName("stream-editor")
    dark(app)
    w = MainWindow(sys.argv[1] if len(sys.argv) > 1 else None)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
