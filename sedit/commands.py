"""The editor's command language. The `sedit` CLI (and so Claude) and the UI's menu actions all go
through `dispatch(ctx, argv)`; edits land on the same undo stack as mouse edits.

ctx needs `.project` (model.Project). Optional UI hooks on ctx: seek(t), playhead() -> t, select(ids),
play(bool), export_start(path) -> str, export_status() -> dict, save(path) -> str, reload_sources().
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import shlex
from pathlib import Path

from . import media
from .model import AudioClip, Clip, EditError, Marker, Overlay, fmt_t, parse_t

JOURNAL_DIR = os.environ.get("ED_JOURNAL_DIR", str(
    Path.home() / "storage/SteamLibrary/steamapps/compatdata/359320/pfx/drive_c/users/steamuser/"
                  "Saved Games/Frontier Developments/Elite Dangerous"))
CLIPPER_MARKERS = Path(os.environ.get("CLIPPER_DATA", Path.home() / ".local/share/clipper")) / "markers.jsonl"
FRAME_DIR = Path("/tmp/ramdisk/stream-editor") if Path("/tmp/ramdisk").exists() else Path("/tmp/stream-editor")

# journal events that are noise for editing purposes
QUIET_EVENTS = {
    "Music", "ReceiveText", "FSSSignalDiscovered", "Fileheader", "NavRoute", "NavRouteClear", "Status", "Scan",
    "ReservoirReplenished", "Loadout", "Cargo", "Materials", "Statistics", "ModuleInfo", "FuelScoop", "Shutdown",
    "Friends", "ShipLocker", "LaunchDrone", "EngineerProgress", "Missions", "Reputation", "Rank", "Progress",
    "Powerplay", "Commander", "LoadGame", "Market", "Outfitting", "Shipyard", "StoredModules", "StoredShips",
    "SquadronStartup", "CarrierLocation", "Backpack", "SuitLoadout", "FSDTarget", "ShipTargeted", "Location",
    "ScanBaryCentre", "FSSAllBodiesFound", "FSSDiscoveryScan", "LeaveBody", "ApproachBody", "NpcCrewPaidWage",
    "SupercruiseDestinationDrop", "StartJump", "DockingRequested", "DockingGranted", "Undocked", "SAAScanComplete",
}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise EditError(f"{self.prog}: {message}")

    def exit(self, status=0, message=None):
        raise EditError(message or self.format_help())


def kv_pairs(items):
    out = {}
    for it in items or []:
        if "=" not in it:
            raise EditError(f"expected key=value, got {it!r}")
        k, v = it.split("=", 1)
        out[k.strip().replace("-", "_")] = v
    return out


def tracks_arg(s):
    """'0,2' or '0:0,2:-3' -> {"0": 0.0, "2": -3.0}; '' or 'none' -> {}"""
    if not s or s.strip().lower() in ("none", "-"):
        return {}
    out = {}
    for part in s.split(","):
        k, _, g = part.strip().partition(":")
        out[str(int(k))] = float(g) if g else 0.0
    return out


def rec_start_utc(path):
    """OBS names recordings YYYY-MM-DD_HH-MM-SS.mkv in local time."""
    m = re.search(r"(\d{4}-\d\d-\d\d)_(\d\d)-(\d\d)-(\d\d)", os.path.basename(path))
    if not m:
        return None
    local = dt.datetime.strptime(f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4)}", "%Y-%m-%d %H:%M:%S")
    return local.astimezone().astimezone(dt.timezone.utc)


def ft(t):
    return fmt_t(t)


# ------------------------------------------------------------------ text views

def state_text(p, playhead=None):
    st = p.starts()
    L = [f"project: {p.path or '(unsaved)'}   timeline {ft(p.video_duration)}   "
         f"{p.settings.width}x{p.settings.height}@{p.settings.fps:g}   playhead {ft(playhead) if playhead is not None else '-'}"]
    if p.settings.lane_mute:
        L.append("muted OBS tracks on whole timeline: " + ",".join(k for k, v in p.settings.lane_mute.items() if v))
    L.append("sources:")
    for s in p.sources.values():
        tr = ", ".join(f"{a['index']}={a['title']}" for a in s.audio)
        L.append(f"  {s.id}  {ft(s.duration)}  {s.path}  audio[{tr}]  srt={'yes' if s.srt else 'no'}")
    L.append("video clips (timeline start-end | source in-out | audio tracks{track:gain_dB}):")
    for i, c in enumerate(p.clips):
        extra = []
        if c.volume_db:
            extra.append(f"vol {c.volume_db:+g}dB")
        if c.fade_in or c.fade_out:
            extra.append(f"fade {c.fade_in:g}/{c.fade_out:g}")
        if c.label:
            extra.append(repr(c.label))
        L.append(f"  #{i:<3}{c.id:<6}{ft(st[i])} - {ft(st[i] + c.length)} | {c.src} {ft(c.sin)} - {ft(c.sout)} | "
                 f"{json.dumps(c.audio)} {' '.join(extra)}")
    if p.overlays:
        L.append("overlays:")
        for o in sorted(p.overlays, key=lambda o: o.start):
            what = repr(o.text) if o.kind == "text" else o.path
            L.append(f"  {o.id:<6}{o.kind:<6}{ft(o.start)} - {ft(o.end)}  {what}  x={o.x:.3f} y={o.y:.3f} size={o.size:.3f}"
                     f" color={o.color} box={o.box} fade={o.fade:g}")
    if p.music:
        L.append("music lane:")
        for a in sorted(p.music, key=lambda a: a.start):
            L.append(f"  {a.id:<6}{ft(a.start)} - {ft(a.end)}  {a.path} [{ft(a.sin)}-{ft(a.sout)}] gain {a.gain_db:+g}dB")
    if p.markers:
        L.append("markers (* = chapter):")
        for m in sorted(p.markers, key=lambda m: m.t):
            L.append(f"  {m.id:<6}{ft(m.t)} {'*' if m.chapter else ' '} {m.label}")
    return "\n".join(L)


def journal_events(path, frm=0.0, to=None, all_events=False):
    start = rec_start_utc(path)
    if start is None:
        raise EditError("can't tell the recording's start time from its file name")
    dur = media.probe(path)["duration"] if to is None else to
    end = start + dt.timedelta(seconds=dur)
    out = []
    day0 = (start - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    for f in sorted(glob.glob(os.path.join(JOURNAL_DIR, "Journal.*.log"))):
        m = re.search(r"Journal\.(\d{4}-\d\d-\d\d)", f)
        if m and (m.group(1) < day0 or m.group(1) > end.strftime("%Y-%m-%d")):
            continue
        for line in open(f, errors="replace"):
            try:
                e = json.loads(line)
                t = dt.datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00"))
            except Exception:
                continue
            if not (start <= t <= end) or (not all_events and e["event"] in QUIET_EVENTS):
                continue
            rel = (t - start).total_seconds()
            if rel < frm:
                continue
            x = {k: v for k, v in e.items() if k not in ("timestamp", "event") and not k.endswith("_Localised")
                 and k not in ("SystemAddress", "MarketID", "FactionID", "StarPos", "BodyID")}
            out.append(f"{ft(rel)} {e['event']} {json.dumps(x, ensure_ascii=False)[:220]}")
    return out


def clipper_markers(path):
    start = rec_start_utc(path)
    if start is None or not CLIPPER_MARKERS.exists():
        return []
    dur = media.probe(path)["duration"]
    out = []
    for line in CLIPPER_MARKERS.read_text().splitlines():
        try:
            m = json.loads(line)
            t = dt.datetime.fromisoformat(m["utc"])
        except Exception:
            continue
        rel = (t - start).total_seconds()
        if 0 <= rel <= dur:
            out.append(f"{ft(rel)}  {m.get('label', '')}  (source={m.get('source')}, pre={m.get('pre')}, post={m.get('post')})")
    return out


# ------------------------------------------------------------------ parser

def build_parser():
    P = Parser(prog="sedit", description="Stream editor control. Times: seconds or h:mm:ss(.ms). "
               "Timeline times unless noted; source times are inside the recording.")
    sub = P.add_subparsers(dest="cmd", required=True, parser_class=Parser)

    def cmd(name, help_):
        return sub.add_parser(name, help=help_, description=help_)

    cmd("state", "Show the whole project: sources, clips, overlays, music, markers, playhead.").add_argument("--json", action="store_true")
    x = cmd("transcript", "Subtitle cues of a SOURCE recording, in source time (speech + COPILOT lines).")
    x.add_argument("src"); x.add_argument("--from", dest="frm", default="0"); x.add_argument("--to"); x.add_argument("--grep")
    x = cmd("subs", "Subtitles as they fall on the timeline (timeline time), with this project's edits. "
            "Each line shows its [ref] for the sub-* commands.")
    x.add_argument("--from", dest="frm", default="0"); x.add_argument("--to"); x.add_argument("--grep")
    x.add_argument("--deleted", action="store_true", help="also list lines deleted in this project")
    x = cmd("sub-edit", "Change a subtitle line (stored in the project; the .srt is never changed). "
            "REF from 'subs'/'transcript', e.g. s1@1192.750 or t3. --start/--end are SOURCE times.")
    x.add_argument("ref"); x.add_argument("--text"); x.add_argument("--start"); x.add_argument("--end")
    x = cmd("sub-delete", "Remove subtitle lines from this project.")
    x.add_argument("refs", nargs="+")
    x = cmd("sub-restore", "Drop this project's edits to .srt lines (back to what the .srt says).")
    x.add_argument("refs", nargs="+")
    x = cmd("sub-add", "Add a subtitle line at timeline time T lasting DUR seconds (lands in the recording under T).")
    x.add_argument("t"); x.add_argument("dur"); x.add_argument("text")
    x = cmd("sub-replace", "Replace text in every subtitle line (one undo step), e.g. a name Whisper misheard. "
            "Case-insensitive unless --case.")
    x.add_argument("find"); x.add_argument("replace"); x.add_argument("--src", help="only this recording")
    x.add_argument("--regex", action="store_true"); x.add_argument("--case", action="store_true")
    x = cmd("events", "Elite Dangerous journal events during a SOURCE recording (source time).")
    x.add_argument("src"); x.add_argument("--from", dest="frm", default="0"); x.add_argument("--to"); x.add_argument("--all", action="store_true")
    x = cmd("markers-clipper", "Clipper 'clip that' markers inside a SOURCE recording (source time).")
    x.add_argument("src")
    x = cmd("add-source", "Add a recording to the project.")
    x.add_argument("path")
    x = cmd("add-clip", "Add a piece of SRC [IN, OUT] (source times) to the video lane. Default: at the end.")
    x.add_argument("src"); x.add_argument("sin"); x.add_argument("sout")
    x.add_argument("--index", type=int, help="position in the clip order")
    x.add_argument("--time", help="insert at this timeline time (splits the clip there)")
    x.add_argument("--tracks", help="audio tracks, e.g. '0' or '0:0,2:-3' (track:gain_dB). Default: project default")
    x.add_argument("--label", default="")
    x = cmd("split", "Cut at timeline time T (default: the video lane only).")
    x.add_argument("t"); x.add_argument("--all-lanes", action="store_true", help="also cut overlays and music there")
    x = cmd("trim", "Set a video clip's source in/out (extend or shorten).")
    x.add_argument("id"); x.add_argument("--in", dest="sin"); x.add_argument("--out", dest="sout")
    x = cmd("nudge", "Move a clip edge by DELTA seconds (negative = earlier). Works for clips, overlays, music.")
    x.add_argument("id"); x.add_argument("edge", choices=["in", "out"]); x.add_argument("delta", type=float)
    x = cmd("move", "Reorder a video clip to INDEX, or move an overlay/music/marker to --start.")
    x.add_argument("id"); x.add_argument("index", nargs="?", type=int)
    x.add_argument("--start"); x.add_argument("--dur")
    x = cmd("delete", "Delete items (video clips close the gap).")
    x.add_argument("ids", nargs="+")
    cmd("dup", "Duplicate an item (placed right after it).").add_argument("id")
    x = cmd("audio", "Choose which source audio tracks a clip plays, e.g. --tracks 0 or '0:0,2:-4'. 'none' = silent.")
    x.add_argument("ids", nargs="+"); x.add_argument("--tracks", required=True)
    x = cmd("lane-mute", "Mute/unmute an OBS audio track on the whole timeline.")
    x.add_argument("track", type=int); x.add_argument("state", choices=["on", "off"])
    x = cmd("default-audio", "Tracks given to newly added clips, e.g. '0' or '0,2:-3'.")
    x.add_argument("tracks")
    x = cmd("set", "Set fields: e.g. set c3 volume_db=-4 fade_in=0.5 label='Fight'; set o2 text='Hi' color=#ff8000 size=0.05 x=0.1 y=0.8 box=false; set m1 label=Intro chapter=true; set a1 gain_db=-12.")
    x.add_argument("id"); x.add_argument("pairs", nargs="+")
    x = cmd("text", "Add a text overlay. Style: x y (0-1, top-left) size (font px / height) color font(ExtraBold|SemiBold|Black) box box_color box_opacity fade opacity.")
    x.add_argument("start"); x.add_argument("dur"); x.add_argument("text"); x.add_argument("pairs", nargs="*")
    x = cmd("image", "Add an image overlay (png/jpg). Style: x y size (width / frame width) opacity fade.")
    x.add_argument("start"); x.add_argument("dur"); x.add_argument("path"); x.add_argument("pairs", nargs="*")
    x = cmd("music", "Add an audio file to the music lane at timeline START.")
    x.add_argument("path"); x.add_argument("start"); x.add_argument("--in", dest="sin", default="0")
    x.add_argument("--out", dest="sout"); x.add_argument("--gain", type=float, default=0.0)
    x = cmd("marker", "Add a marker (a YouTube chapter unless --note).")
    x.add_argument("t"); x.add_argument("label"); x.add_argument("--note", action="store_true")
    cmd("undo", "Undo the last edit.")
    cmd("redo", "Redo.")
    cmd("seek", "Move the playhead (timeline time).").add_argument("t")
    cmd("playhead", "Print the playhead time.")
    cmd("select", "Select items in the editor.").add_argument("ids", nargs="*")
    cmd("play", "Start playback.")
    cmd("pause", "Pause playback.")
    x = cmd("frame", "Save a frame to a JPG you can Read: timeline time T, or --src S with source time T.")
    x.add_argument("t"); x.add_argument("--src"); x.add_argument("--height", type=int, default=720)
    x = cmd("export", "Start exporting the timeline (runs in the editor's background).")
    x.add_argument("path", nargs="?")
    cmd("export-status", "Progress of the running/last export.")
    cmd("screenshot", "Save a PNG of the editor window (viewer with overlays, timeline, panels) you can Read.")
    cmd("save", "Save the project.").add_argument("path", nargs="?")
    x = cmd("batch", "Run several commands as ONE undo step: -e 'cmd' repeated, or one command per line on stdin.")
    x.add_argument("-e", dest="lines", action="append", default=[], help="a command, e.g. -e 'split 12' -e 'delete c3'")
    return P


PARSER = build_parser()


def help_text():
    return PARSER.format_help() + "\n" + "\n".join(
        f"  {name}: {sp.description}" for name, sp in PARSER._subparsers._group_actions[0].choices.items())


def dispatch(ctx, argv, stdin=""):
    """Run one command. Returns a str (text) or a JSON-able object. Raises EditError on bad input."""
    if argv and argv[0] in ("help", "--help", "-h"):
        return help_text()
    a = PARSER.parse_args(argv)
    p = ctx.project
    c = a.cmd

    def src_path(sid):
        if sid in p.sources:
            return p.sources[sid].path
        if Path(sid).exists():
            return str(Path(sid).resolve())
        raise EditError(f"no source {sid!r} (use a source id like s1 or a file path)")

    if c == "state":
        ph = ctx.playhead() if hasattr(ctx, "playhead") else None
        return p.summary() | {"playhead": ph} if a.json else state_text(p, ph)
    if c == "transcript":
        s = p.sources.get(a.src)
        path = s.srt if s else media.find_srt(src_path(a.src))
        if not path:
            raise EditError(f"{a.src} has no .srt sidecar (run stream_subs.py on the recording first)")
        frm, to = parse_t(a.frm), parse_t(a.to) if a.to else 1e12
        rx = re.compile(a.grep, re.I) if a.grep else None
        if s:   # in the project: show its edits and the refs the sub-* commands take
            rows = [(x, y, t, ref, st) for x, y, t, ref, st in p.source_cues(s.id, media.load_srt)]
        else:
            rows = [(x, y, t, None, "") for x, y, t in media.load_srt(path)]
        return "\n".join(f"{ft(x)} - {ft(y)}  " + (f"[{ref}{'*' if st else ''}] " if ref else "") + t
                         for x, y, t, ref, st in rows
                         if y >= frm and x <= to and (not rx or rx.search(t))) or "(no cues)"
    if c == "subs":
        frm, to = parse_t(a.frm), parse_t(a.to) if a.to else 1e12
        rx = re.compile(a.grep, re.I) if a.grep else None
        mark = {"": "", "edited": "*", "added": "+", "deleted": " DELETED"}
        return "\n".join(f"{ft(x)} - {ft(y)}  [{ref}{mark[st]}] {t}"
                          for x, y, t, _src, ref, st, _off in p.timeline_cues(media.load_srt, a.deleted)
                          if y >= frm and x <= to and (not rx or rx.search(t))) \
            or "(no subtitles on the timeline)"
    if c == "sub-edit":
        if a.text is None and a.start is None and a.end is None:
            raise EditError("give --text, --start and/or --end")
        ref = p.edit_sub(a.ref, media.load_srt, text=a.text, start=a.start, end=a.end)
        return f"edited {ref}"
    if c == "sub-delete":
        with p.edit("delete subtitles"):
            for r in a.refs:
                p.delete_sub(r, media.load_srt)
        return f"deleted {len(a.refs)} line(s)"
    if c == "sub-restore":
        with p.edit("restore subtitles"):
            for r in a.refs:
                p.restore_sub(r, media.load_srt)
        return f"restored {len(a.refs)} line(s) from the .srt"
    if c == "sub-add":
        e = p.add_sub_at(a.t, a.dur, a.text, media.load_srt)
        return f"added {e.id} ({e.src} {ft(e.start)} - {ft(e.end)})"
    if c == "sub-replace":
        n = p.replace_in_subs(a.find, a.replace, media.load_srt, sid=a.src, regex=a.regex, case=a.case)
        return f"changed {n} line(s)"
    if c == "events":
        path = src_path(a.src)
        ev = journal_events(path, parse_t(a.frm), None, a.all)
        if a.to:
            lim = parse_t(a.to)
            ev = [e for e in ev if parse_t(e.split()[0]) <= lim]
        return "\n".join(ev) or "(no journal events in that window)"
    if c == "markers-clipper":
        return "\n".join(clipper_markers(src_path(a.src))) or "(no clipper markers in this recording)"
    if c == "add-source":
        s = p.add_source(media.probe(a.path))
        if hasattr(ctx, "reload_sources"):
            ctx.reload_sources()
        return f"{s.id} {s.path} ({ft(s.duration)}, {len(s.audio)} audio tracks, srt={'yes' if s.srt else 'no'})"
    if c == "add-clip":
        aud = tracks_arg(a.tracks) if a.tracks is not None else None
        if a.time is not None:
            n = p.insert_at_time(a.src, a.sin, a.sout, parse_t(a.time), audio=aud, label=a.label)
        else:
            n = p.add_clip(a.src, a.sin, a.sout, index=a.index, audio=aud, label=a.label)
        return f"added {n.id} at {ft(p.clip_start(n.id))} ({n.length:.3f}s)"
    if c == "split":
        made = p.split(parse_t(a.t), lanes=("video", "overlays", "music") if a.all_lanes else ("video",))
        return f"split -> new {', '.join(made)}" if made else "nothing to split there (at an edge or past the end)"
    if c == "trim":
        p.trim(a.id, a.sin, a.sout)
        x = p.find(a.id)
        return f"{a.id} now {ft(x.sin)} - {ft(x.sout)} ({x.length:.3f}s)"
    if c == "nudge":
        p.trim_edge(a.id, a.edge, a.delta)
        return f"nudged {a.id} {a.edge} by {a.delta:+g}s"
    if c == "move":
        x = p.find(a.id)
        if isinstance(x, Clip):
            if a.index is None:
                if a.start is None:
                    raise EditError("give INDEX or --start for a video clip")
                return f"{a.id} -> index {p.move_to_time(a.id, parse_t(a.start))}"
            p.move_clip(a.id, a.index)
            return f"{a.id} -> index {p.clip_index(a.id)}"
        p.set_times(a.id, a.start if a.start is not None else (x.t if isinstance(x, Marker) else x.start), a.dur)
        return f"moved {a.id}"
    if c == "delete":
        p.delete(a.ids)
        return f"deleted {' '.join(a.ids)}"
    if c == "dup":
        return f"duplicated as {p.duplicate(a.id).id}"
    if c == "audio":
        tr = tracks_arg(a.tracks)
        with p.edit("clip audio"):
            for i in a.ids:
                p.set_audio(i, tr)
        return f"audio {json.dumps(tr)} on {' '.join(a.ids)}"
    if c == "lane-mute":
        with p.edit("lane mute"):
            m = dict(p.settings.lane_mute)
            if a.state == "on":
                m[str(a.track)] = True
            else:
                m.pop(str(a.track), None)
            p.settings.lane_mute = m
        return f"track {a.track} muted={a.state == 'on'}"
    if c == "default-audio":
        with p.edit("default audio"):
            p.settings.default_audio = tracks_arg(a.tracks)
        return f"new clips get {json.dumps(p.settings.default_audio)}"
    if c == "set":
        p.update(a.id, **kv_pairs(a.pairs))
        return f"updated {a.id}"
    if c == "text":
        o = p.add_text(a.start, a.dur, a.text.replace("\\n", "\n"), **kv_pairs(a.pairs))
        return f"added {o.id}"
    if c == "image":
        o = p.add_image(a.start, a.dur, str(Path(a.path).expanduser().resolve()), **kv_pairs(a.pairs))
        return f"added {o.id}"
    if c == "music":
        m = p.add_music(str(Path(a.path).expanduser().resolve()), a.start, a.sin, a.sout, a.gain)
        return f"added {m.id} {ft(m.start)} - {ft(m.end)}"
    if c == "marker":
        m = p.add_marker(a.t, a.label, chapter=not a.note)
        return f"added {m.id}"
    if c == "undo":
        return f"undid {p.undo() or 'nothing'}"
    if c == "redo":
        return f"redid {p.redo() or 'nothing'}"
    if c in ("seek", "playhead", "select", "play", "pause", "export", "export-status", "screenshot") \
            and not hasattr(ctx, "seek"):
        raise EditError("this needs the running editor")
    if c == "seek":
        ctx.seek(parse_t(a.t))
        return f"playhead {ft(parse_t(a.t))}"
    if c == "playhead":
        return ft(ctx.playhead())
    if c == "select":
        for i in a.ids:
            p.find(i)
        ctx.select(a.ids)
        return f"selected {' '.join(a.ids) or 'nothing'}"
    if c == "play":
        ctx.play(True)
        return "playing"
    if c == "pause":
        ctx.play(False)
        return "paused"
    if c == "frame":
        if a.src:
            path, st = src_path(a.src), parse_t(a.t)
        else:
            hit = p.to_source(parse_t(a.t))
            if not hit:
                raise EditError("no clip at that time")
            path, st = p.sources[hit[0]].path, hit[1]
        FRAME_DIR.mkdir(parents=True, exist_ok=True)
        out = FRAME_DIR / f"frame_{re.sub(r'[^0-9a-z]', '_', a.t)}_{a.src or 'tl'}.jpg"
        media.grab_frame(path, st, out, a.height)
        return f"{out}  (source time {ft(st)}; overlays and subtitles are not drawn in this frame)"
    if c == "export":
        return ctx.export_start(a.path)
    if c == "export-status":
        return ctx.export_status()
    if c == "screenshot":
        FRAME_DIR.mkdir(parents=True, exist_ok=True)
        return ctx.screenshot(str(FRAME_DIR / "editor.png"))
    if c == "save":
        if hasattr(ctx, "save"):
            return ctx.save(path=a.path, interactive=False)
        p.save(a.path)
        return f"saved {p.path}"
    if c == "batch":
        lines = a.lines + [l for l in stdin.splitlines() if l.strip() and not l.strip().startswith("#")]
        out = []
        with p.edit("batch"):
            for line in lines:
                argv2 = shlex.split(line)
                if argv2 and argv2[0] == "sedit":
                    argv2 = argv2[1:]
                if argv2 and argv2[0] in ("batch", "undo", "redo"):
                    raise EditError(f"{argv2[0]} is not allowed inside batch")
                r = dispatch(ctx, argv2)
                out.append(r if isinstance(r, str) else json.dumps(r))
        return "\n".join(out)
    raise EditError(f"unknown command {c}")
