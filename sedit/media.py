"""Media helpers: probing, subtitles, waveform + filmstrip caches, ed-longform EDL import."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

CACHE = Path(os.environ.get("SEDIT_CACHE", Path.home() / ".cache/stream-editor"))
PEAKS_PER_SEC = 50
THUMB_EVERY = 10.0       # seconds between filmstrip thumbnails
THUMB_H = 72


def probe(path):
    """-> dict for Project.add_source: path, duration, width, height, fps, audio[], srt."""
    path = str(Path(path).expanduser().resolve())
    r = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
                       capture_output=True, text=True)
    if r.returncode:
        raise ValueError(f"ffprobe failed for {path}: {r.stderr.strip()[:200]}")
    info = json.loads(r.stdout)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    if v is None:
        raise ValueError(f"{path} has no video stream")
    num, _, den = (v.get("avg_frame_rate") or v.get("r_frame_rate") or "60/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 60.0
    audio = []
    for i, s in enumerate(x for x in info["streams"] if x["codec_type"] == "audio"):
        tags = s.get("tags", {})
        audio.append({"index": i, "title": tags.get("title") or tags.get("handler_name") or f"track {i + 1}",
                      "channels": s.get("channels", 2)})
    return {"path": path, "duration": float(info["format"]["duration"]), "width": int(v["width"]),
            "height": int(v["height"]), "fps": round(fps, 3), "audio": audio, "srt": find_srt(path)}


def find_srt(path):
    """The subtitle sidecar stream_subs.py writes next to a recording (speech + copilot)."""
    p = Path(path)
    for cand in (p.with_suffix(".srt"), p.with_suffix(".speech.srt")):
        if cand.exists():
            return str(cand)
    return None


_SRT: dict[str, tuple[float, list]] = {}


def _ts(s):
    h, m, rest = s.strip().replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(rest)


def load_srt(path):
    """[(start, end, text)] with tags stripped and lines joined. Cached by mtime."""
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return []
    hit = _SRT.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    out = []
    for blk in re.split(r"\n\s*\n", Path(path).read_text(errors="replace").strip()):
        lines = blk.strip().split("\n")
        if len(lines) >= 2 and "-->" in lines[1]:
            a, b = lines[1].split("-->")
            text = re.sub(r"<[^>]+>", "", " ".join(l.strip() for l in lines[2:])).strip()
            if text:
                out.append((_ts(a), _ts(b.split()[0]), text))
    out.sort()
    _SRT[path] = (mt, out)
    return out


def last_started(cues, t):
    """Index of the last cue that started at or before t (the playhead's place in the transcript), or None."""
    import bisect
    i = bisect.bisect_right([c[0] for c in cues], t) - 1
    return i if i >= 0 else None


def cue_index(cues, t, hold=0.5):
    """Index of the cue being spoken at time t in cues [(start, end, ...)] sorted by start, or None.
    A cue stays current for `hold` seconds after it ends, so the highlight doesn't flicker between lines."""
    import bisect
    i = bisect.bisect_right([c[0] for c in cues], t) - 1
    if i >= 0 and t < cues[i][1] + hold:
        return i
    return None


def cache_dir(path):
    st = os.stat(path)
    key = hashlib.sha1(f"{path}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:16]
    d = CACHE / key
    d.mkdir(parents=True, exist_ok=True)
    return d


def peaks_paths(path, ntracks):
    d = cache_dir(path)
    return [d / f"peaks_a{i}.npy" for i in range(ntracks)]


def build_peaks(path, ntracks, cancel=lambda: False):
    """One ffmpeg pass over every audio track -> per-track peak arrays (PEAKS_PER_SEC values, 0..1)."""
    import numpy as np
    outs = peaks_paths(path, ntracks)
    if all(p.exists() for p in outs) or ntracks == 0:
        return outs
    d = outs[0].parent
    rate = 4000
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(path)]
    raws = []
    for i in range(ntracks):
        raw = d / f"a{i}.raw"
        raws.append(raw)
        cmd += ["-map", f"0:a:{i}", "-ac", "1", "-ar", str(rate), "-f", "s16le", str(raw)]
    proc = subprocess.Popen(cmd)
    while proc.poll() is None:
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            if cancel():
                proc.kill()
                return []
    if proc.returncode:
        return []
    per = rate // PEAKS_PER_SEC
    for raw, out in zip(raws, outs):
        a = np.fromfile(raw, dtype=np.int16)
        n = len(a) // per
        pk = np.abs(a[: n * per].reshape(n, per).astype(np.int32)).max(axis=1) / 32768.0 if n else np.zeros(0)
        np.save(out, pk.astype(np.float32))
        raw.unlink()
    return outs


def load_peaks(path, ntracks):
    """Per-track peak arrays (None where not built). A missing recording (e.g. deleted after upload) gives
    all None instead of an error, so a project whose files are gone still opens."""
    import numpy as np
    if not os.path.exists(path):
        return [None] * ntracks
    res = []
    for p in peaks_paths(path, ntracks):
        res.append(np.load(p) if p.exists() else None)
    return res


def thumbs_dir(path):
    return cache_dir(path) / "thumbs"


def build_thumbs(path, cancel=lambda: False):
    """Keyframe-only decode (fast) of one frame every THUMB_EVERY s -> thumbs/<ms>.jpg."""
    d = thumbs_dir(path)
    done = d / ".done"
    if done.exists():
        return d
    d.mkdir(exist_ok=True)
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-skip_frame", "nokey", "-i", str(path), "-an",
           "-vf", f"select='isnan(prev_selected_t)+gte(t-prev_selected_t\\,{THUMB_EVERY})',scale=-2:{THUMB_H}",
           "-fps_mode", "vfr", "-frame_pts", "1", "-enc_time_base", "1/1000", "-q:v", "6", str(d / "%d.jpg")]
    proc = subprocess.Popen(cmd)
    while proc.poll() is None:
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            if cancel():
                proc.kill()
                return None
    if proc.returncode == 0:
        done.touch()
    return d


def list_thumbs(path):
    """[(seconds, file)] sorted, for whatever thumbnails exist so far ([] if the recording is gone)."""
    if not os.path.exists(path):
        return []
    d = thumbs_dir(path)
    if not d.exists():
        return []
    out = []
    for f in d.glob("*.jpg"):
        try:
            out.append((int(f.stem) / 1000.0, f))
        except ValueError:
            pass
    return sorted(out)


def grab_frame(path, t, out, height=720):
    """Accurate single frame from a source at time t -> jpg."""
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{max(0, t):.3f}", "-i", str(path),
                    "-frames:v", "1", "-vf", f"scale=-2:{height}", "-q:v", "3", str(out)], check=True)
    return out


def import_longform_edl(project, edl_path):
    """Load an ed-longform edl.json (build.py format) into an empty project: clips, chapter markers and
    the same lower-third titles build.py draws for chapters. Text cards are skipped (returned as notes)."""
    edl = json.loads(Path(edl_path).read_text())
    notes = []
    srcmap = {}
    with project.edit("import EDL"):
        for key, path in edl["sources"].items():
            srcmap[key] = project.add_source(probe(path)).id
        tracks = edl.get("audio_tracks") or [edl.get("audio_track", 0)]
        H = project.settings.height or 1440
        W = project.settings.width or 2560
        for c in edl["clips"]:
            if c.get("skip"):
                continue
            if "card" in c:
                notes.append(f"skipped text card {c['id']} ({c['card'].get('title', '')})")
                continue
            t0 = project.video_duration
            project.add_clip(srcmap[c["src"]], c["in"], c["out"], audio={str(t): 0.0 for t in tracks},
                             label=c.get("note") or c["id"])
            title = c.get("caption") or c.get("chapter")
            if c.get("chapter"):
                project.add_marker(t0, c["chapter"])
            if title:
                project.add_text(t0, 4.6, title, x=80 / W, y=(H - 200) / H, size=64 / H, fade=0.5)
    return notes
