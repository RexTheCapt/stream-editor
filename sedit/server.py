"""Local socket the `sedit` CLI talks to. One JSON request per connection:
{"argv": [...], "stdin": "...", "cwd": "..."} -> {"ok": true, "out": "..."}.
Commands run on the Qt main thread, so they are serialised with mouse edits."""
from __future__ import annotations

import json
import os
import traceback
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .commands import dispatch
from .model import EditError


def socket_path():
    return os.environ.get("SEDIT_SOCKET") or str(Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "stream-editor.sock")


class CommandServer(QObject):
    command_ran = Signal(list, str)      # argv, output (for the UI's log)

    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.path = socket_path()
        QLocalServer.removeServer(self.path)
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not self.server.listen(self.path):
            raise RuntimeError(f"cannot listen on {self.path}: {self.server.errorString()}")
        self.server.newConnection.connect(self._accept)
        self._buf = {}

    def _accept(self):
        while self.server.hasPendingConnections():
            s = self.server.nextPendingConnection()
            self._buf[s] = b""
            s.readyRead.connect(lambda s=s: self._read(s))
            s.disconnected.connect(lambda s=s: (self._buf.pop(s, None), s.deleteLater()))

    def _read(self, s: QLocalSocket):
        self._buf[s] = self._buf.get(s, b"") + bytes(s.readAll())
        if b"\n" not in self._buf[s]:
            return
        line = self._buf[s].split(b"\n", 1)[0]
        resp = self.handle(line)
        s.write(json.dumps(resp).encode() + b"\n")
        s.flush()
        s.disconnectFromServer()

    def handle(self, line: bytes):
        try:
            req = json.loads(line)
            argv, stdin, cwd = req.get("argv", []), req.get("stdin", ""), req.get("cwd")
        except Exception as ex:  # noqa: BLE001
            return {"ok": False, "out": f"bad request: {ex}"}
        old = os.getcwd()
        try:
            if cwd and os.path.isdir(cwd):
                os.chdir(cwd)
            out = dispatch(self.ctx, argv, stdin)
            text = out if isinstance(out, str) else json.dumps(out, indent=1)
            self.command_ran.emit(argv, text)
            return {"ok": True, "out": text}
        except EditError as ex:
            return {"ok": False, "out": str(ex)}
        except Exception as ex:  # noqa: BLE001
            traceback.print_exc()
            return {"ok": False, "out": f"{type(ex).__name__}: {ex}"}
        finally:
            os.chdir(old)

    def close(self):
        self.server.close()
        QLocalServer.removeServer(self.path)
