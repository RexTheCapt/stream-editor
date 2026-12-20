"""Claude inside the editor: a chat panel that runs the Claude Code CLI headless (like the ED copilot does),
from the editor's claude/ workspace (its CLAUDE.md), allowed to use only `sedit` (which drives this editor)
and Read (to look at frames it grabs). Replies stream in live; the conversation continues with --resume."""
from __future__ import annotations

import html
import json
import os
import shutil
from pathlib import Path

from PySide6.QtCore import QProcess, QProcessEnvironment, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QTextBrowser,
                               QVBoxLayout, QWidget)

APP = Path(__file__).resolve().parent.parent
WORKSPACE = APP / "claude"
ALLOWED = ["Bash(sedit:*)", "Bash(sedit *)", "Bash(sedit)", "Read", "Glob"]
EXTRA_PROMPT = ("You are running inside the stream editor's Claude panel. Use `sedit` for everything; "
                "the editor shows your edits live.")


class ClaudePanel(QWidget):
    busy_changed = Signal(bool)
    edited = Signal()

    def __init__(self, context_fn, parent=None):
        """context_fn() -> short string about the editor state (playhead, selection) prefixed to each message."""
        super().__init__(parent)
        self.context_fn = context_fn
        self.session = None
        self.proc = None
        self._out = b""
        self._streamed = False
        self._text_open = False
        self.claude = shutil.which("claude") or str(Path.home() / ".local/bin/claude")

        v = QVBoxLayout(self)
        v.setContentsMargins(4, 4, 4, 4)
        top = QHBoxLayout()
        top.addWidget(QLabel("<b>Claude</b>"))
        self.model = QComboBox()
        self.model.addItems(["sonnet", "opus", "haiku"])
        self.model.setToolTip("Claude model for this panel")
        top.addWidget(self.model)
        top.addStretch(1)
        self.new_btn = QPushButton("New chat")
        self.new_btn.clicked.connect(self.new_chat)
        top.addWidget(self.new_btn)
        v.addLayout(top)
        self.log = QTextBrowser()
        self.log.setOpenExternalLinks(False)
        self.log.setStyleSheet("QTextBrowser { background:#12151a; color:#dde3ea; }")
        v.addWidget(self.log, 1)
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText("Ask Claude to edit… e.g. \"cut a 10 minute highlight of the piracy\", "
                                      "\"add a title for each fight\", \"only the mic track on c4\"  (Ctrl+Enter)")
        self.input.setFixedHeight(80)
        v.addWidget(self.input)
        row = QHBoxLayout()
        self.status = QLabel("")
        self.status.setStyleSheet("color:#8a94a3")
        row.addWidget(self.status, 1)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop)
        self.send_btn = QPushButton("Send")
        self.send_btn.clicked.connect(self.send)
        row.addWidget(self.stop_btn)
        row.addWidget(self.send_btn)
        v.addLayout(row)
        QShortcut(QKeySequence("Ctrl+Return"), self.input, activated=self.send)
        QShortcut(QKeySequence("Ctrl+Enter"), self.input, activated=self.send)
        self._say("<span style='color:#8a94a3'>Claude can read transcripts, journal events, clipper markers and "
                  "frames of your recordings, and edits the timeline through <code>sedit</code>. "
                  "Every change can be undone with Ctrl+Z.</span>")

    # ------------------------------------------------------------ chat log
    def _say(self, h):
        self._close_text()
        self.log.append(h)
        self.log.moveCursor(QTextCursor.MoveOperation.End)

    def _close_text(self):
        self._text_open = False

    def _stream_text(self, txt):
        cur = self.log.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        if not self._text_open:
            self.log.append("")
            cur.movePosition(QTextCursor.MoveOperation.End)
            self._text_open = True
        cur.insertText(txt)
        self.log.setTextCursor(cur)
        self.log.ensureCursorVisible()

    # ------------------------------------------------------------ process
    def send(self):
        msg = self.input.toPlainText().strip()
        if not msg or self.proc:
            return
        self.input.clear()
        self._say(f"<p style='color:#90CAF9'><b>You:</b> {html.escape(msg)}</p>")
        ctx = self.context_fn()
        prompt = f"[editor: {ctx}]\n{msg}" if ctx else msg
        args = ["-p", prompt, "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--model", self.model.currentText(), "--append-system-prompt", EXTRA_PROMPT,
                "--allowedTools", *ALLOWED]
        if self.session:
            args += ["--resume", self.session]
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PATH", f"{APP / 'bin'}:{env.value('PATH')}")
        self.proc = QProcess(self)
        self.proc.setProcessEnvironment(env)
        self.proc.setWorkingDirectory(str(WORKSPACE))
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self._done)
        self._out = b""
        self._streamed = False
        self.proc.start(self.claude, args)
        self._set_busy(True)
        self.status.setText("thinking…")

    def stop(self):
        if self.proc:
            self.proc.kill()
            self.status.setText("stopped")

    def new_chat(self):
        self.stop()
        self.session = None
        self.log.clear()
        self._say("<span style='color:#8a94a3'>New conversation.</span>")

    def _set_busy(self, b):
        self.send_btn.setEnabled(not b)
        self.stop_btn.setEnabled(b)
        self.busy_changed.emit(b)

    def _read(self):
        self._out += bytes(self.proc.readAllStandardOutput())
        while b"\n" in self._out:
            line, self._out = self._out.split(b"\n", 1)
            try:
                ev = json.loads(line)
            except Exception:
                continue
            self._event(ev)

    def _event(self, ev):
        t = ev.get("type")
        if t == "system" and ev.get("subtype") == "init":
            self.session = ev.get("session_id") or self.session
        elif t == "stream_event":
            e = ev.get("event", {})
            if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                self._streamed = True
                self._stream_text(e["delta"]["text"])
            elif e.get("type") == "message_start":
                self._streamed = False
        elif t == "assistant":
            for block in ev.get("message", {}).get("content", []):
                if block.get("type") == "text" and not self._streamed:
                    self._stream_text(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    self._tool(block)
        elif t == "user":
            for block in ev.get("message", {}).get("content", []) if isinstance(ev.get("message", {}).get("content"), list) else []:
                if block.get("type") == "tool_result":
                    self._tool_result(block)
        elif t == "result":
            self.session = ev.get("session_id") or self.session
            cost = ev.get("total_cost_usd")
            secs = (ev.get("duration_ms") or 0) / 1000
            self.status.setText(f"done in {secs:.0f}s" + (f" · ${cost:.3f}" if cost else ""))
            if ev.get("is_error") or ev.get("subtype") not in ("success", None):
                self._say(f"<p style='color:#ff7070'>{html.escape(str(ev.get('result') or ev.get('subtype')))}</p>")

    def _tool(self, block):
        inp = block.get("input", {})
        name = block.get("name")
        if name == "Bash":
            what = inp.get("command", "")
        elif name == "Read":
            what = inp.get("file_path", "")
        else:
            what = json.dumps(inp)[:200]
        self.status.setText(f"running {name}…")
        self._say(f"<div style='color:#7d8794; font-family:monospace; font-size:small'>▸ {html.escape(what[:400])}</div>")

    def _tool_result(self, block):
        content = block.get("content")
        if isinstance(content, list):
            content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
        content = str(content or "")
        err = block.get("is_error")
        first = content.strip().splitlines()[0][:160] if content.strip() else ""
        n = len(content.strip().splitlines())
        more = f" (+{n - 1} lines)" if n > 1 else ""
        col = "#ff8a80" if err else "#5f6b7a"
        self._say(f"<div style='color:{col}; font-family:monospace; font-size:small'>&nbsp;&nbsp;{html.escape(first)}{more}</div>")
        self.edited.emit()

    def _done(self, code, _status):
        self._read()
        err = bytes(self.proc.readAllStandardError()).decode(errors="replace").strip()
        if code not in (0, 9, -9) and err:
            self._say(f"<p style='color:#ff7070'>claude exited {code}: {html.escape(err[-500:])}</p>")
        self.proc.deleteLater()
        self.proc = None
        self._close_text()
        self._set_busy(False)
        if self.status.text() == "thinking…":
            self.status.setText("")
