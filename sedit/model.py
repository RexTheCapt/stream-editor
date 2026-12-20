"""Project model for the stream editor. Pure Python (no Qt), so it can be tested and driven by the
`sedit` CLI the same way the UI drives it.

Timeline layout
  * Video lane (V1) is magnetic: clips sit end to end in list order, no gaps. A clip's timeline start
    is the sum of the lengths before it. Moving a clip = reordering it.
  * Overlay lane: text / image overlays at absolute timeline times (free position, may overlap).
  * Music lane: extra audio files (music, SFX) at absolute timeline times.
  * Markers: points on the timeline; markers flagged `chapter` become YouTube chapters on export.
Times are seconds (float). Source times are positions inside the source file.

Every edit goes through `Project.edit(label)` (a context manager) so it lands on the undo stack as one step.
"""
from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

EPS = 1e-3
MIN_LEN = 0.1  # shortest clip/overlay the editor will make


@dataclass
class Source:
    id: str
    path: str
    duration: float
    width: int = 2560
    height: int = 1440
    fps: float = 60.0
    audio: list = field(default_factory=list)   # [{"index": n, "title": "Everything", "channels": 2}]
    srt: str | None = None                       # subtitle sidecar for this recording, if any


@dataclass
class Clip:
    id: str
    src: str
    sin: float
    sout: float
    audio: dict = field(default_factory=dict)    # {"0": gain_db, ...}: the source audio tracks heard; {} = silent
    volume_db: float = 0.0
    fade_in: float = 0.0                         # video+audio fade from/to black
    fade_out: float = 0.0
    label: str = ""

    @property
    def length(self):
        return self.sout - self.sin


@dataclass
class Overlay:
    id: str
    kind: str                                    # "text" | "image"
    start: float
    dur: float
    text: str = ""
    path: str = ""                               # image file
    x: float = 0.03                              # top-left, as a fraction of the frame
    y: float = 0.80
    size: float = 0.045                          # text: font px / frame height; image: width / frame width
    color: str = "#ffffff"
    font: str = "ExtraBold"                      # Montserrat weight file: ExtraBold | SemiBold | Black
    box: bool = True
    box_color: str = "#0b1a2a"
    box_opacity: float = 0.75
    opacity: float = 1.0
    fade: float = 0.4

    @property
    def end(self):
        return self.start + self.dur


@dataclass
class AudioClip:
    id: str
    path: str
    start: float                                 # timeline position
    sin: float
    sout: float
    gain_db: float = 0.0
    fade_in: float = 0.0
    fade_out: float = 0.0
    label: str = ""

    @property
    def length(self):
        return self.sout - self.sin

    @property
    def end(self):
        return self.start + self.length


@dataclass
class Marker:
    id: str
    t: float
    label: str = ""
    chapter: bool = True


@dataclass
class SubEdit:
    """A change to one subtitle line, kept in the project (the recording's .srt is never modified).
    orig = start time (source seconds) of the .srt line it changes; None = a line added in the editor.
    Times are source times, so the edit follows the line through any trims and moves of the clips."""
    id: str
    src: str
    orig: float | None
    start: float
    end: float
    text: str
    deleted: bool = False


@dataclass
class Settings:
    width: int = 2560
    height: int = 1440
    fps: float = 60.0
    loudness_lufs: float = -14.0
    default_audio: dict = field(default_factory=lambda: {"0": 0.0})   # tracks given to newly added clips
    lane_mute: dict = field(default_factory=dict)  # {"0": True}: OBS track muted on the whole timeline
    output: str = ""
    cq: int = 20


KINDS = {"c": Clip, "o": Overlay, "a": AudioClip, "m": Marker}
NEXT0 = {"s": 1, "c": 1, "o": 1, "a": 1, "m": 1, "t": 1}


class EditError(ValueError):
    pass


def fmt_t(t, ms=True):
    t = max(0.0, t)
    h, r = divmod(t, 3600)
    m, s = divmod(r, 60)
    return f"{int(h)}:{int(m):02}:{s:06.3f}" if ms else f"{int(h)}:{int(m):02}:{int(s):02}"


def parse_t(s):
    """'1:02:03.5', '62:03', '3723.5' or a number -> seconds."""
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip()
    v = 0.0
    try:
        for p in s.split(":"):
            v = v * 60 + float(p)
    except ValueError:
        raise EditError(f"not a time: {s!r} (use seconds or h:mm:ss.ms)") from None
    return v


class Project:
    def __init__(self):
        self.sources: dict[str, Source] = {}
        self.clips: list[Clip] = []
        self.overlays: list[Overlay] = []
        self.music: list[AudioClip] = []
        self.markers: list[Marker] = []
        self.sub_edits: list[SubEdit] = []
        self._cue_cache: dict = {}
        self.settings = Settings()
        self.path: str | None = None
        self.playhead = 0.0          # where the timeline playhead was at the last save (view state, not undone)
        self._next = dict(NEXT0)
        self._undo: list[tuple[str, dict]] = []
        self._redo: list[tuple[str, dict]] = []
        self._depth = 0
        self.listeners = []          # callables(label) run after every finished edit / undo / redo
        self.dirty = False

    # ------------------------------------------------------------ ids / lookup
    def new_id(self, kind):
        n = self._next[kind]
        self._next[kind] += 1
        return f"{kind}{n}"

    def find(self, id_):
        for coll in (self.clips, self.overlays, self.music, self.markers):
            for x in coll:
                if x.id == id_:
                    return x
        raise EditError(f"no item with id {id_!r}")

    def clip_index(self, id_):
        for i, c in enumerate(self.clips):
            if c.id == id_:
                return i
        raise EditError(f"no video clip with id {id_!r}")

    # ------------------------------------------------------------ timeline maths
    def starts(self):
        out, t = [], 0.0
        for c in self.clips:
            out.append(t)
            t += c.length
        return out

    def clip_start(self, id_):
        return self.starts()[self.clip_index(id_)]

    @property
    def duration(self):
        ends = [sum(c.length for c in self.clips)]
        ends += [o.end for o in self.overlays] + [a.end for a in self.music]
        return max(ends) if ends else 0.0

    @property
    def video_duration(self):
        return sum(c.length for c in self.clips)

    def clip_at(self, t):
        """(index, clip, offset into clip) for timeline time t, or (None, None, None) past the end."""
        acc = 0.0
        for i, c in enumerate(self.clips):
            if t < acc + c.length - EPS or (i == len(self.clips) - 1 and t <= acc + c.length):
                return i, c, max(0.0, t - acc)
            acc += c.length
        return None, None, None

    def to_source(self, t):
        """Timeline time -> (source id, source time), or None."""
        i, c, off = self.clip_at(t)
        return None if c is None else (c.src, c.sin + off)

    def from_source(self, src, st):
        """All timeline times showing source time `st` of `src` (a moment can appear in several clips)."""
        out = []
        for c, s in zip(self.clips, self.starts()):
            if c.src == src and c.sin - EPS <= st <= c.sout + EPS:
                out.append(s + st - c.sin)
        return out

    def snap_points(self):
        pts = {0.0}
        for c, s in zip(self.clips, self.starts()):
            pts.add(s)
            pts.add(s + c.length)
        for o in self.overlays:
            pts.update((o.start, o.end))
        for a in self.music:
            pts.update((a.start, a.end))
        pts.update(m.t for m in self.markers)
        return sorted(pts)

    # ------------------------------------------------------------ undo
    @contextmanager
    def edit(self, label):
        if self._depth == 0:
            before = self.snapshot()
        self._depth += 1
        try:
            yield
        except Exception:
            self._depth -= 1
            if self._depth == 0:
                self.restore(before)       # a failed edit leaves nothing half-done
            raise
        self._depth -= 1
        if self._depth == 0:
            if self.snapshot() != before:
                self._undo.append((label, before))
                del self._undo[:-300]
                self._redo.clear()
                self.dirty = True
            self._notify(label)

    def undo(self):
        if not self._undo:
            return None
        label, snap = self._undo.pop()
        self._redo.append((label, self.snapshot()))
        self.restore(snap)
        self.dirty = True
        self._notify("undo " + label)
        return label

    def redo(self):
        if not self._redo:
            return None
        label, snap = self._redo.pop()
        self._undo.append((label, self.snapshot()))
        self.restore(snap)
        self.dirty = True
        self._notify("redo " + label)
        return label

    def _notify(self, label):
        self._cue_cache.clear()
        for fn in list(self.listeners):
            fn(label)

    # ------------------------------------------------------------ (de)serialisation
    def snapshot(self):
        return {
            "version": 1,
            "settings": asdict(self.settings),
            "sources": [asdict(s) for s in self.sources.values()],
            "clips": [asdict(c) for c in self.clips],
            "overlays": [asdict(o) for o in self.overlays],
            "music": [asdict(a) for a in self.music],
            "markers": [asdict(m) for m in self.markers],
            "sub_edits": [asdict(e) for e in self.sub_edits],
            "next": dict(self._next),
        }

    def restore(self, d):
        d = copy.deepcopy(d)
        self.settings = Settings(**d.get("settings", {}))
        self.sources = {s["id"]: Source(**s) for s in d.get("sources", [])}
        self.clips = [Clip(**c) for c in d.get("clips", [])]
        self.overlays = [Overlay(**o) for o in d.get("overlays", [])]
        self.music = [AudioClip(**a) for a in d.get("music", [])]
        self.markers = [Marker(**m) for m in d.get("markers", [])]
        self.sub_edits = [SubEdit(**e) for e in d.get("sub_edits", [])]
        self._cue_cache = {}
        self._next = {**NEXT0, **(d.get("next") or {})}   # projects saved before a kind existed lack its key
        # never hand out an id that is already in use
        for k, coll in (("s", self.sources.values()), ("c", self.clips), ("o", self.overlays),
                        ("a", self.music), ("m", self.markers), ("t", self.sub_edits)):
            for x in coll:
                try:
                    self._next[k] = max(self._next[k], int(x.id[1:]) + 1)
                except ValueError:
                    pass

    def save(self, path=None):
        path = path or self.path
        if not path:
            raise EditError("no project path")
        p = Path(path)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_file(), indent=1))
        tmp.replace(p)
        self.path = str(p)
        self.dirty = False

    def to_file(self):
        """What goes in the project file: the edit state plus view state like the playhead. The playhead is
        kept out of snapshot() so undo/redo never moves it."""
        return self.snapshot() | {"playhead": round(max(0.0, float(self.playhead)), 3)}

    @classmethod
    def load(cls, path):
        p = cls()
        d = json.loads(Path(path).read_text())
        p.restore(d)
        try:
            p.playhead = max(0.0, float(d.get("playhead", 0.0)))
        except (TypeError, ValueError):
            p.playhead = 0.0
        p.path = str(path)
        return p

    # ------------------------------------------------------------ sources
    def refresh_subtitle_files(self, find_srt):
        """Look again for each recording's .srt, e.g. after stream_subs.py was run on a recording that was
        added without one (or the .srt was removed). Not an undoable edit. Returns the changed source ids."""
        changed = []
        for s in self.sources.values():
            if s.srt and Path(s.srt).exists():
                continue
            new = find_srt(s.path)
            if new != s.srt:
                s.srt = new
                changed.append(s.id)
        if changed:
            self.dirty = True
            self._notify("subtitle files changed")
        return changed

    def add_source(self, info: dict):
        """info as returned by media.probe(); returns the Source (reuses one with the same path)."""
        for s in self.sources.values():
            if s.path == info["path"]:
                return s
        with self.edit("add source"):
            s = Source(id=self.new_id("s"), **info)
            self.sources[s.id] = s
            if not self.clips and not self.sources_used():
                self.settings.width, self.settings.height, self.settings.fps = s.width, s.height, s.fps
        return s

    def sources_used(self):
        return {c.src for c in self.clips}

    def remove_source(self, sid):
        if sid in self.sources_used():
            raise EditError(f"source {sid} is still used by clips on the timeline")
        with self.edit("remove source"):
            self.sources.pop(sid)

    # ------------------------------------------------------------ video clips
    def add_clip(self, src, sin, sout, index=None, audio=None, label=""):
        s = self.sources.get(src)
        if not s:
            raise EditError(f"no source {src!r}")
        sin, sout = max(0.0, parse_t(sin)), min(s.duration, parse_t(sout))
        if sout - sin < MIN_LEN:
            raise EditError(f"clip too short ({sout - sin:.3f}s)")
        with self.edit("add clip"):
            aud = audio if audio is not None else {k: v for k, v in self.settings.default_audio.items()
                                                    if int(k) < max(1, len(s.audio))}
            c = Clip(id=self.new_id("c"), src=src, sin=sin, sout=sout, audio={str(k): float(v) for k, v in aud.items()},
                     label=label)
            self.clips.insert(len(self.clips) if index is None else max(0, min(index, len(self.clips))), c)
        return c

    def insert_at_time(self, src, sin, sout, t, audio=None, label=""):
        """Insert at timeline time t, splitting the clip under t if needed (ripple insert)."""
        with self.edit("insert clip"):
            i, c, off = self.clip_at(t)
            if c is None:
                idx = len(self.clips)
            elif off <= EPS:
                idx = i
            else:
                self.split(t)
                idx = i + 1
            return self.add_clip(src, sin, sout, index=idx, audio=audio, label=label)

    def split(self, t, lanes=("video",)):
        """Cut at timeline time t. lanes: any of video, overlays, music. Returns the new right-hand ids."""
        t = parse_t(t)
        made = []
        with self.edit("split"):
            if "video" in lanes:
                i, c, off = self.clip_at(t)
                if c is not None and MIN_LEN / 2 < off < c.length - MIN_LEN / 2:
                    right = copy.deepcopy(c)
                    right.id = self.new_id("c")
                    right.sin = c.sin + off
                    c.sout = right.sin
                    right.fade_in, c.fade_out = 0.0, 0.0
                    self.clips.insert(i + 1, right)
                    made.append(right.id)
            if "overlays" in lanes:
                for o in list(self.overlays):
                    if o.start + MIN_LEN / 2 < t < o.end - MIN_LEN / 2:
                        right = copy.deepcopy(o)
                        right.id = self.new_id("o")
                        right.start, right.dur = t, o.end - t
                        o.dur = t - o.start
                        self.overlays.insert(self.overlays.index(o) + 1, right)
                        made.append(right.id)
            if "music" in lanes:
                for a in list(self.music):
                    if a.start + MIN_LEN / 2 < t < a.end - MIN_LEN / 2:
                        right = copy.deepcopy(a)
                        right.id = self.new_id("a")
                        cut = a.sin + (t - a.start)
                        right.start, right.sin = t, cut
                        a.sout = cut
                        right.fade_in, a.fade_out = 0.0, 0.0
                        self.music.insert(self.music.index(a) + 1, right)
                        made.append(right.id)
        return made

    def trim(self, id_, sin=None, sout=None):
        """Set a video clip's source in/out. Extending is limited by the source file's length."""
        c = self.find(id_)
        if not isinstance(c, Clip):
            raise EditError(f"{id_} is not a video clip (use set_times for overlays/music)")
        s = self.sources[c.src]
        nin = c.sin if sin is None else max(0.0, parse_t(sin))
        nout = c.sout if sout is None else min(s.duration, parse_t(sout))
        if nout - nin < MIN_LEN - EPS:
            raise EditError("clip would be shorter than the minimum length")
        with self.edit("trim"):
            c.sin, c.sout = nin, nout

    def trim_edge(self, id_, edge, delta):
        """Drag an edge by `delta` seconds of timeline. edge 'in' or 'out'. Clamped, never raises for range."""
        c = self.find(id_)
        if isinstance(c, Clip):
            s = self.sources[c.src]
            if edge == "in":
                nin = min(max(0.0, c.sin + delta), c.sout - MIN_LEN)
                self.trim(id_, sin=nin)
            else:
                nout = max(min(s.duration, c.sout + delta), c.sin + MIN_LEN)
                self.trim(id_, sout=nout)
        elif isinstance(c, Overlay):
            with self.edit("trim overlay"):
                if edge == "in":
                    d = min(max(-c.start, delta), c.dur - MIN_LEN)
                    c.start += d
                    c.dur -= d
                else:
                    c.dur = max(MIN_LEN, c.dur + delta)
        elif isinstance(c, AudioClip):
            with self.edit("trim music"):
                if edge == "in":
                    d = min(max(-c.sin, -c.start, delta), c.length - MIN_LEN)
                    c.sin += d
                    c.start += d
                else:
                    dur = _media_duration(c.path)
                    c.sout = max(c.sin + MIN_LEN, min(c.sout + delta, dur if dur else c.sout + delta))

    def move_clip(self, id_, index):
        i = self.clip_index(id_)
        with self.edit("move clip"):
            c = self.clips.pop(i)
            self.clips.insert(max(0, min(index, len(self.clips))), c)

    def move_to_time(self, id_, t):
        """Move a video clip so it lands at the clip boundary nearest to timeline time t (in the remaining order)."""
        i = self.clip_index(id_)
        c = self.clips[i]
        rest = [x for x in self.clips if x.id != id_]
        acc, best, bestd = 0.0, 0, abs(t)
        for j, x in enumerate(rest):
            acc += x.length
            if abs(t - acc) < bestd:
                best, bestd = j + 1, abs(t - acc)
        if best != i:
            self.move_clip(c.id, best)
        return best

    def delete(self, ids):
        ids = [ids] if isinstance(ids, str) else list(ids)
        with self.edit("delete"):
            for id_ in ids:
                x = self.find(id_)
                for coll in (self.clips, self.overlays, self.music, self.markers):
                    if x in coll:
                        coll.remove(x)

    def duplicate(self, id_):
        x = self.find(id_)
        with self.edit("duplicate"):
            y = copy.deepcopy(x)
            y.id = self.new_id(x.id[0])
            if isinstance(x, Clip):
                self.clips.insert(self.clip_index(x.id) + 1, y)
            elif isinstance(x, Overlay):
                y.start = x.end
                self.overlays.append(y)
            elif isinstance(x, AudioClip):
                y.start = x.end
                self.music.append(y)
            else:
                y.t += 1.0
                self.markers.append(y)
        return y

    def set_audio(self, id_, tracks: dict):
        """tracks: {"0": gain_db, "2": -3} -> exactly these source tracks are heard in the clip."""
        c = self.find(id_)
        if not isinstance(c, Clip):
            raise EditError(f"{id_} is not a video clip")
        n = len(self.sources[c.src].audio)
        bad = [k for k in tracks if not (0 <= int(k) < max(n, 1))]
        if bad:
            raise EditError(f"source {c.src} has no audio track(s) {bad} (it has {n})")
        with self.edit("clip audio"):
            c.audio = {str(int(k)): float(v) for k, v in tracks.items()}

    def toggle_track(self, id_, track, on=None):
        c = self.find(id_)
        k = str(int(track))
        new = dict(c.audio)
        if on is None:
            on = k not in new
        if on:
            new[k] = new.get(k, 0.0)
        else:
            new.pop(k, None)
        self.set_audio(id_, new)

    def update(self, id_, **fields):
        """Set plain fields on any item (label, volume_db, fades, overlay text/position/style, marker label...)."""
        x = self.find(id_)
        allowed = set(x.__dataclass_fields__) - {"id", "src"}
        if isinstance(x, Clip):
            allowed -= {"sin", "sout", "audio"}   # use trim / set_audio, which validate
        bad = set(fields) - allowed
        if bad:
            raise EditError(f"cannot set {sorted(bad)} on {id_}")
        with self.edit("update " + id_):
            for k, v in fields.items():
                cur = getattr(x, k)
                if isinstance(cur, bool):
                    v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
                elif isinstance(cur, float):
                    v = parse_t(v) if k in ("start", "dur", "t") else float(v)
                elif isinstance(cur, int):
                    v = int(v)
                setattr(x, k, v)
            if isinstance(x, Overlay) and x.dur < MIN_LEN:
                raise EditError("overlay duration too short")
            if isinstance(x, (Overlay, AudioClip)) and x.start < 0:
                raise EditError("start before 0")

    # ------------------------------------------------------------ overlays / music / markers
    def add_text(self, start, dur, text, **style):
        with self.edit("add text"):
            o = Overlay(id=self.new_id("o"), kind="text", start=parse_t(start), dur=parse_t(dur), text=text)
            self.overlays.append(o)
            if style:
                self.update(o.id, **style)
        return o

    def add_image(self, start, dur, path, **style):
        if not Path(path).exists():
            raise EditError(f"no such image {path}")
        with self.edit("add image"):
            o = Overlay(id=self.new_id("o"), kind="image", start=parse_t(start), dur=parse_t(dur), path=str(path),
                        x=0.75, y=0.05, size=0.2, box=False)
            self.overlays.append(o)
            if style:
                self.update(o.id, **style)
        return o

    def add_music(self, path, start, sin=0.0, sout=None, gain_db=0.0, duration=None):
        dur = duration if duration is not None else _media_duration(path)
        if not dur:
            raise EditError(f"cannot read audio {path}")
        sout = dur if sout is None else min(dur, parse_t(sout))
        with self.edit("add music"):
            a = AudioClip(id=self.new_id("a"), path=str(path), start=parse_t(start), sin=parse_t(sin), sout=sout,
                          gain_db=float(gain_db), label=Path(path).stem)
            self.music.append(a)
        return a

    def set_times(self, id_, start=None, dur=None):
        """Move / resize an overlay, music clip or marker on the timeline."""
        x = self.find(id_)
        with self.edit("move " + id_):
            if isinstance(x, Marker):
                x.t = max(0.0, parse_t(start))
            elif isinstance(x, Overlay):
                if start is not None:
                    x.start = max(0.0, parse_t(start))
                if dur is not None:
                    x.dur = max(MIN_LEN, parse_t(dur))
            elif isinstance(x, AudioClip):
                if start is not None:
                    x.start = max(0.0, parse_t(start))
                if dur is not None:
                    x.sout = x.sin + max(MIN_LEN, parse_t(dur))
            else:
                raise EditError("video clips are positioned by order: use move_clip")

    def add_marker(self, t, label="", chapter=True):
        with self.edit("add marker"):
            m = Marker(id=self.new_id("m"), t=max(0.0, parse_t(t)), label=label, chapter=chapter)
            self.markers.append(m)
            self.markers.sort(key=lambda m: m.t)
        return m

    def chapters(self):
        ms = sorted((m for m in self.markers if m.chapter), key=lambda m: m.t)
        out = []
        for m in ms:
            if out and m.t - out[-1][0] < 10:   # YouTube needs >= 10 s per chapter
                continue
            out.append((m.t, m.label or "Chapter"))
        if out:
            out[0] = (0.0, out[0][1])
        return out

    # ------------------------------------------------------------ subtitles
    # Lines are referred to by a "ref": "s1@1192.750" = the .srt line of source s1 that starts at 1192.750 s
    # (its original start, even after you move it), or a SubEdit id like "t4" for a line added in the editor.

    def source_cues(self, sid, load_srt, include_deleted=False):
        """The recording's subtitle lines with this project's edits applied, sorted by start:
        [(start, end, text, ref, state)], state "" | "edited" | "added" | "deleted" (deleted only if asked)."""
        src = self.sources.get(sid)
        if src is None:
            return []
        base = load_srt(src.srt) if src.srt else []
        key = (sid, id(base), include_deleted)
        hit = self._cue_cache.get(key)
        if hit is not None:
            return hit
        edits = {round(e.orig, 3): e for e in self.sub_edits if e.src == sid and e.orig is not None}
        out = []
        for a, b, text in base:
            ref = f"{sid}@{a:.3f}"
            e = edits.get(round(a, 3))
            if e is None:
                out.append((a, b, text, ref, ""))
            elif e.deleted:
                if include_deleted:
                    out.append((a, b, text, ref, "deleted"))
            else:
                out.append((e.start, e.end, e.text, ref, "edited"))
        for e in self.sub_edits:
            if e.src == sid and e.orig is None:
                out.append((e.start, e.end, e.text, e.id, "added"))
        out.sort(key=lambda c: (c[0], c[1]))
        self._cue_cache[key] = out
        return out

    def timeline_cues(self, load_srt, include_deleted=False):
        """Subtitle lines as they fall on the timeline: [(t_start, t_end, text, src, ref, state, offset)],
        where offset = timeline time - source time inside that clip."""
        out = []
        for c, s in zip(self.clips, self.starts()):
            for a, b, text, ref, state in self.source_cues(c.src, load_srt, include_deleted):
                if b <= c.sin + 0.05 or a >= c.sout - 0.05:
                    continue
                off = s - c.sin
                out.append((max(a, c.sin) + off, min(b, c.sout) + off, text, c.src, ref, state, off))
        return out

    def timeline_subs(self, load_srt):
        """Subtitles mapped through the timeline, edits applied: [(start, end, text)] (what gets exported)."""
        return [(a, b, text) for a, b, text, *_ in self.timeline_cues(load_srt)]

    def _sub_target(self, ref, load_srt):
        """ref -> (source id, the SubEdit or None, the current cue tuple)."""
        if "@" in ref:
            sid, _, t = ref.partition("@")
            if sid not in self.sources:
                raise EditError(f"no source {sid!r}")
            orig = round(parse_t(t), 3)
            for a, b, text in (load_srt(self.sources[sid].srt) if self.sources[sid].srt else []):
                if round(a, 3) == orig:
                    break
            else:
                raise EditError(f"{sid} has no subtitle line starting at {orig:.3f}")
            e = next((e for e in self.sub_edits if e.src == sid and e.orig is not None and round(e.orig, 3) == orig), None)
            cur = (e.start, e.end, e.text) if e else (a, b, text)
            return sid, e, cur, (a, b, text)
        e = next((e for e in self.sub_edits if e.id == ref and e.orig is None), None)
        if e is None:
            raise EditError(f"no subtitle line {ref!r} (refs look like s1@1192.750 or t3)")
        return e.src, e, (e.start, e.end, e.text), None

    def edit_sub(self, ref, load_srt, text=None, start=None, end=None):
        """Change a line's text and/or source start/end. Returns the line's ref."""
        sid, e, cur, orig = self._sub_target(ref, load_srt)
        a = cur[0] if start is None else parse_t(start)
        b = cur[1] if end is None else parse_t(end)
        t = cur[2] if text is None else str(text).strip()
        if b - a < 0.05:
            raise EditError("a subtitle line must end after it starts")
        if not t:
            raise EditError("empty text: use sub-delete to remove a line")
        with self.edit("edit subtitle"):
            if e is None:
                e = SubEdit(id=self.new_id("t"), src=sid, orig=orig[0], start=a, end=b, text=t)
                self.sub_edits.append(e)
            else:
                e.start, e.end, e.text, e.deleted = a, b, t, False
            if orig is not None and (round(a, 3), round(b, 3), t) == (round(orig[0], 3), round(orig[1], 3), orig[2]):
                self.sub_edits.remove(e)       # back to the original: no edit needed
        return ref

    def delete_sub(self, ref, load_srt):
        sid, e, cur, orig = self._sub_target(ref, load_srt)
        with self.edit("delete subtitle"):
            if orig is None:
                self.sub_edits.remove(e)
            elif e is None:
                self.sub_edits.append(SubEdit(id=self.new_id("t"), src=sid, orig=orig[0], start=orig[0], end=orig[1],
                                              text=orig[2], deleted=True))
            else:
                e.deleted = True

    def restore_sub(self, ref, load_srt):
        """Undo all project edits to an original .srt line (it comes back as the .srt has it)."""
        sid, e, cur, orig = self._sub_target(ref, load_srt)
        if orig is None:
            raise EditError(f"{ref} was added in the editor; delete it instead")
        if e is not None:
            with self.edit("restore subtitle"):
                self.sub_edits.remove(e)

    def add_sub(self, sid, start, end, text):
        if sid not in self.sources:
            raise EditError(f"no source {sid!r}")
        a, b = parse_t(start), parse_t(end)
        if b - a < 0.05 or not str(text).strip():
            raise EditError("a subtitle line needs text and must end after it starts")
        with self.edit("add subtitle"):
            e = SubEdit(id=self.new_id("t"), src=sid, orig=None, start=a, end=b, text=str(text).strip())
            self.sub_edits.append(e)
        return e

    def add_sub_at(self, t, dur, text, load_srt):
        """Add a line at timeline time t (lands in the recording under the playhead)."""
        hit = self.to_source(parse_t(t))
        if not hit:
            raise EditError("no clip at that time")
        sid, st = hit
        return self.add_sub(sid, st, st + parse_t(dur), text)

    def replace_in_subs(self, find, repl, load_srt, sid=None, regex=False, case=False):
        """Fix a word everywhere (e.g. Whisper's 'Cubamaki' -> 'Kuwemaki'). Returns how many lines changed."""
        import re as _re
        flags = 0 if case else _re.I
        pat = _re.compile(find if regex else _re.escape(find), flags)
        n = 0
        with self.edit("replace in subtitles"):
            for s in ([sid] if sid else list(self.sources)):
                for a, b, text, ref, state in self.source_cues(s, load_srt):
                    new = pat.sub(repl, text)
                    if new != text:
                        self.edit_sub(ref, load_srt, text=new)
                        n += 1
                self._cue_cache.clear()
        return n

    # ------------------------------------------------------------ summary (for the CLI / Claude)
    def summary(self):
        st = self.starts()
        return {
            "path": self.path,
            "duration": round(self.duration, 3),
            "settings": asdict(self.settings),
            "sources": [{"id": s.id, "path": s.path, "duration": round(s.duration, 3),
                         "audio_tracks": [f"{a['index']}: {a.get('title') or 'track ' + str(a['index'])}" for a in s.audio],
                         "srt": s.srt} for s in self.sources.values()],
            "clips": [{"id": c.id, "index": i, "start": round(st[i], 3), "end": round(st[i] + c.length, 3),
                       "src": c.src, "in": round(c.sin, 3), "out": round(c.sout, 3), "audio": c.audio,
                       **({"label": c.label} if c.label else {}),
                       **({"volume_db": c.volume_db} if c.volume_db else {}),
                       **({"fade_in": c.fade_in} if c.fade_in else {}),
                       **({"fade_out": c.fade_out} if c.fade_out else {})}
                      for i, c in enumerate(self.clips)],
            "overlays": [{k: v for k, v in asdict(o).items() if k not in ("box_color",)} for o in self.overlays],
            "music": [asdict(a) for a in self.music],
            "markers": [asdict(m) for m in self.markers],
            "subtitle_edits": len(self.sub_edits),
        }


_DUR_CACHE: dict[str, float] = {}


def _media_duration(path):
    if path in _DUR_CACHE:
        return _DUR_CACHE[path]
    import subprocess
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True, timeout=30)
        d = float(r.stdout.strip())
    except Exception:
        d = 0.0
    _DUR_CACHE[path] = d
    return d
