"""Export: project -> mp4 (+ .srt/.ass/.ttml sidecars and a chapters .txt).

Each video clip renders to its own cached part (<out>_parts/<clip>_<hash>.mp4) with its overlays, fades and
audio mix, so editing one clip re-encodes only that clip. The parts are joined with the concat demuxer
(video stream-copied), the music lane is mixed in, and the audio is normalised to the project loudness
(default -14 LUFS) with one linear gain + limiter. Subtitles stay soft: a selectable mov_text track plus
sidecar files; they are never burned in.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

from .model import Overlay, Project, fmt_t

FONT_DIR = Path.home() / ".local/share/fonts"
ORANGE, BLUE, GREEN = "#FF8000", "#90CAF9", "#7CE08A"
RENDER_VERSION = 1
STREAM_SUBS = Path.home() / "storage/apps/stream-subs"


class Cancelled(Exception):
    pass


def font_file(weight):
    f = FONT_DIR / f"Montserrat-{weight}.ttf"
    return str(f if f.exists() else FONT_DIR / "Montserrat-ExtraBold.ttf")


def esc_expr(s):
    return str(s).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace(",", "\\,")


def hex_rgb(c):
    c = c.lstrip("#")
    return "0x" + (c * 2 if len(c) == 3 else c)[:6]


def alpha_expr(os_, oe, fade, opacity):
    """Opacity over clip-local time t for an overlay showing from os_ to oe (may lie outside the clip)."""
    if fade <= 0:
        return f"{opacity:.3f}"
    return f"{opacity:.3f}*max(0,min(1,min((t-({os_:.3f}))/{fade:.3f},({oe:.3f}-t)/{fade:.3f})))"


def encoder_args(project, encoder):
    s = project.settings
    if encoder == "libx264":
        v = ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(s.cq)]
    else:
        v = ["-c:v", "h264_nvenc", "-preset", "p6", "-rc", "vbr", "-cq", str(s.cq), "-b:v", "0"]
    return v + ["-pix_fmt", "yuv420p", "-r", f"{s.fps:g}", "-g", str(int(round(s.fps * 2))),
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]


def part_overlays(project, start, length):
    return [o for o in project.overlays if o.start < start + length - 1e-3 and o.end > start + 1e-3]


def part_plan(project, idx, workdir, encoder="h264_nvenc"):
    """(output file, ffmpeg argv, cache key) for video clip idx."""
    s = project.settings
    W, H = s.width, s.height
    c = project.clips[idx]
    start = project.starts()[idx]
    L = c.length
    src = project.sources[c.src]
    ovs = part_overlays(project, start, L)
    key = json.dumps({"v": RENDER_VERSION, "enc": encoder, "s": [W, H, s.fps, s.cq], "src": src.path,
                      "clip": {k: getattr(c, k) for k in ("sin", "sout", "audio", "volume_db", "fade_in", "fade_out")},
                      "mute": s.lane_mute,
                      "ov": [[o.kind, o.start - start, o.dur, o.text, o.path, o.x, o.y, o.size, o.color, o.font, o.box,
                              o.box_color, o.box_opacity, o.opacity, o.fade] for o in ovs]}, sort_keys=True)
    h = hashlib.sha1(key.encode()).hexdigest()[:10]
    out = Path(workdir) / f"{c.id}_{h}.mp4"

    inputs = ["-ss", f"{c.sin:.3f}", "-t", f"{L:.3f}", "-i", src.path]
    nin = 1
    fc = [f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,"
          f"setsar=1,fps={s.fps:g}[v0]"]
    cur = "v0"
    for k, o in enumerate(ovs):
        os_, oe = o.start - start, o.end - start
        a, b = max(0.0, os_), min(L, oe)
        en = f"enable='between(t,{a:.3f},{b:.3f})'"
        nxt = f"v{k + 1}"
        if o.kind == "text":
            tf = Path(workdir) / f"{c.id}_{o.id}_{h}.txt"
            tf.write_text(o.text)
            px = max(8, int(round(o.size * H)))
            pad = max(4, int(round(px * 0.34)))
            box = (f":box=1:boxcolor={hex_rgb(o.box_color)}@{o.box_opacity:.3f}:boxborderw={pad}"
                   if o.box else ":shadowcolor=black@0.6:shadowx=2:shadowy=2")
            fc.append(f"[{cur}]drawtext=fontfile={font_file(o.font)}:textfile={tf}:x={o.x * W:.1f}:y={o.y * H:.1f}:"
                      f"y_align=font:fontsize={px}:fontcolor={hex_rgb(o.color)}:"
                      f"alpha='{alpha_expr(os_, oe, o.fade, o.opacity)}'{box}:{en}[{nxt}]")
        elif o.kind == "image" and o.path and Path(o.path).exists():
            inputs += ["-loop", "1", "-framerate", f"{s.fps:g}", "-t", f"{L:.3f}", "-i", o.path]
            iw = max(2, int(round(o.size * W / 2)) * 2)
            chain = f"[{nin}:v]scale={iw}:-2,format=rgba,colorchannelmixer=aa={o.opacity:.3f}"
            if o.fade > 0:
                chain += (f",fade=t=in:st={max(0, os_):.3f}:d={o.fade:.3f}:alpha=1"
                          f",fade=t=out:st={max(0, oe - o.fade):.3f}:d={o.fade:.3f}:alpha=1")
            fc.append(chain + f"[img{k}]")
            fc.append(f"[{cur}][img{k}]overlay=x={o.x * W:.1f}:y={o.y * H:.1f}:{en}:eof_action=pass[{nxt}]")
            nin += 1
        else:
            continue
        cur = nxt
    vpost = [f"trim=duration={L:.3f}"]
    if c.fade_in > 0:
        vpost.append(f"fade=t=in:st=0:d={c.fade_in:.3f}")
    if c.fade_out > 0:
        vpost.append(f"fade=t=out:st={max(0, L - c.fade_out):.3f}:d={c.fade_out:.3f}")
    fc.append(f"[{cur}]" + ",".join(vpost + ["format=yuv420p"]) + "[vout]")

    tracks = [(int(k), g) for k, g in sorted(c.audio.items(), key=lambda kv: int(kv[0]))
              if not s.lane_mute.get(str(k)) and int(k) < len(src.audio)]
    fi, fo = max(c.fade_in, 0.01), max(c.fade_out, 0.01)
    apost = (f"volume={c.volume_db:.2f}dB,afade=t=in:st=0:d={fi:.3f},afade=t=out:st={max(0, L - fo):.3f}:d={fo:.3f},"
             f"apad,atrim=duration={L:.3f}")
    if tracks:
        for j, (k, g) in enumerate(tracks):
            fc.append(f"[0:a:{k}]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,volume={g:.2f}dB[a{j}]")
        mix = "".join(f"[a{j}]" for j in range(len(tracks)))
        fc.append(f"{mix}amix=inputs={len(tracks)}:normalize=0,{apost}[aout]" if len(tracks) > 1
                  else f"[a0]{apost}[aout]")
    else:
        inputs += ["-f", "lavfi", "-t", f"{L:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        fc.append(f"[{nin}:a]atrim=duration={L:.3f}[aout]")
    hw = ["-hwaccel", "cuda"] if encoder == "h264_nvenc" else []
    cmd = (["ffmpeg", "-nostdin", "-v", "error", "-y", *hw, *inputs, "-filter_complex", ";".join(fc),
            "-map", "[vout]", "-map", "[aout]", *encoder_args(project, encoder),
            "-progress", "pipe:1", "-nostats", str(out.with_suffix(".tmp.mp4"))])
    return out, cmd, key


def run_ffmpeg(cmd, on_time=None, cancel=lambda: False):
    """Run ffmpeg with -progress pipe:1; on_time(seconds) as it goes. Raises on failure / Cancelled.

    stderr is drained by a thread the whole time. Reading it only at the end deadlocks as soon as ffmpeg
    writes more than the pipe buffer (64 KB): ebur128 at -v info logs a line per 0.1 s of audio, about
    1.2 MB for a 16 min cut, so ffmpeg blocked on stderr while we waited on stdout. The returned text is
    the tail of stderr, which is where ebur128's summary is."""
    import collections
    import threading
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    tail = collections.deque(maxlen=400)
    drain = threading.Thread(target=lambda: tail.extend(p.stderr), daemon=True)
    drain.start()
    try:
        for line in p.stdout:
            if cancel():
                p.kill()
                raise Cancelled()
            if on_time and line.startswith("out_time_us="):
                try:
                    on_time(int(line.split("=")[1]) / 1e6)
                except ValueError:
                    pass
        p.wait()
    finally:
        if p.poll() is None:
            p.kill()
        drain.join(timeout=5)
    err = "".join(tail)
    if p.returncode:
        raise RuntimeError(f"ffmpeg failed ({p.returncode}): {err.strip()[-800:]}")
    return err


# ------------------------------------------------------------------ subtitles

def srt_ts(t):
    ms = int(round(max(0, t) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(path, cues):
    Path(path).write_text("".join(f"{i}\n{srt_ts(a)} --> {srt_ts(b)}\n{t}\n\n" for i, (a, b, t) in enumerate(cues, 1)))


def ass_colour(hexc):
    c = hexc.lstrip("#")
    return f"&H00{c[4:6]}{c[2:4]}{c[0:2]}".upper()


def write_ass(path, cues, W, H):
    fs = int(H * 0.034)
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\nWrapStyle: 0\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
            "MarginL, MarginR, MarginV, Encoding\n") % (W, H)
    styles = [("Default", "#FFFFFF"), ("Copilot", ORANGE), ("ATC", GREEN)]
    for name, col in styles:
        head += (f"Style: {name},Montserrat SemiBold,{fs},{ass_colour(col)},&H000000FF,&H00000000,&H80000000,"
                 f"0,0,0,0,100,100,0,0,1,{max(2, fs // 14)},1,2,60,60,{int(H * 0.05)},1\n")
    head += "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"

    def t(x):
        cs = int(round(max(0, x) * 100))
        h, cs = divmod(cs, 360000)
        m, cs = divmod(cs, 6000)
        s, cs = divmod(cs, 100)
        return f"{h}:{m:02}:{s:02}.{cs:02}"
    lines = []
    for a, b, text in cues:
        st = "Copilot" if text.startswith("COPILOT:") else "ATC" if text.startswith("ATC:") else "Default"
        lines.append(f"Dialogue: 0,{t(a)},{t(b)},{st},,0,0,0,,{text.replace(chr(10), chr(92) + 'N')}")
    Path(path).write_text(head + "\n".join(lines) + "\n")


def write_ttml(path, cues):
    """Use stream_subs.write_ttml (the YouTube-tested one) when it is there."""
    try:
        sys.path.insert(0, str(STREAM_SUBS))
        import stream_subs  # noqa: E402
        return stream_subs.write_ttml(str(path), list(cues))
    except Exception:
        return None
    finally:
        if sys.path and sys.path[0] == str(STREAM_SUBS):
            sys.path.pop(0)


def write_chapters(project, out):
    ch = project.chapters()
    txt = out.with_name(out.stem + "_chapters.txt")
    if ch:
        txt.write_text("".join(f"{fmt_t(t, ms=False)[2:] if t < 3600 else fmt_t(t, ms=False)} {label}\n"
                               for t, label in ch))
    else:
        txt.unlink(missing_ok=True)    # no chapters: no file (and none left over from an earlier export)
    meta = out.with_name(out.stem + ".ffmeta")
    end = project.video_duration
    body = ";FFMETADATA1\n"
    for i, (t, label) in enumerate(ch):
        nxt = ch[i + 1][0] if i + 1 < len(ch) else end
        body += f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={int(t * 1000)}\nEND={int(nxt * 1000)}\ntitle={label}\n"
    meta.write_text(body)
    return txt, meta, bool(ch)


# ------------------------------------------------------------------ export

def music_graph(project, first_input):
    """Extra inputs + filter lines for the music lane, mixed onto [base]. Returns (inputs, filters, label)."""
    ins, fl, labels = [], [], []
    for j, a in enumerate(project.music):
        if a.start >= project.video_duration:
            continue
        n = first_input + len(labels)
        ins += ["-ss", f"{a.sin:.3f}", "-t", f"{a.length:.3f}", "-i", a.path]
        f = f"[{n}:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,volume={a.gain_db:.2f}dB"
        if a.fade_in > 0:
            f += f",afade=t=in:st=0:d={a.fade_in:.3f}"
        if a.fade_out > 0:
            f += f",afade=t=out:st={max(0, a.length - a.fade_out):.3f}:d={a.fade_out:.3f}"
        f += f",adelay={int(a.start * 1000)}:all=1[m{j}]"
        fl.append(f)
        labels.append(f"[m{j}]")
    if not labels:
        return [], ["[0:a]anull[mix]"], "mix"
    fl.append(f"[0:a]{''.join(labels)}amix=inputs={len(labels) + 1}:normalize=0:duration=first[mix]")
    return ins, fl, "mix"


def export(project: Project, out, load_srt, progress=lambda frac, msg: None, cancel=lambda: False,
           encoder="h264_nvenc"):
    out = Path(out)
    if not project.clips:
        raise ValueError("nothing on the timeline")
    work = out.with_name(out.stem + "_parts")
    work.mkdir(parents=True, exist_ok=True)
    total = project.video_duration
    done = 0.0
    parts = []
    keep = set()
    for i, c in enumerate(project.clips):
        dest, cmd, _ = part_plan(project, i, work, encoder)
        keep.add(dest.name)
        if not dest.exists():
            progress(done / total * 0.85, f"rendering clip {i + 1}/{len(project.clips)}")
            run_ffmpeg(cmd, lambda t, d=done: progress(min(1, (d + t) / total) * 0.85,
                                                       f"rendering clip {i + 1}/{len(project.clips)}"), cancel)
            dest.with_suffix(".tmp.mp4").rename(dest)
        done += c.length
        parts.append(dest)
    for f in work.glob("*"):
        if f.name not in keep and f.suffix in (".mp4", ".txt") and not f.name.startswith("concat"):
            f.unlink()

    lst = work / "concat.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts))

    # subtitles + chapters
    cues = project.timeline_subs(load_srt)
    srt = out.with_suffix(".srt")
    if cues:
        write_srt(srt, cues)
        write_ass(out.with_suffix(".ass"), cues, project.settings.width, project.settings.height)
        write_ttml(out.with_suffix(".ttml"), cues)
    else:
        # nothing to subtitle (e.g. the recording has no .srt): write no sidecars, and remove ones an earlier
        # export to the same name left, so they can't be uploaded next to a video they don't match
        for ext in (".srt", ".ass", ".ttml"):
            out.with_suffix(ext).unlink(missing_ok=True)
    _, meta, has_ch = write_chapters(project, out)

    # loudness: measure the final mix, then one gain + limiter
    progress(0.86, "measuring loudness")
    mins, mfl, mlab = music_graph(project, 1)
    base = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), *mins]
    meas = run_ffmpeg(base[:2] + ["-v", "info"] + base[4:] + [
        "-filter_complex", ";".join(mfl) + f";[{mlab}]ebur128[e]", "-map", "[e]", "-f", "null", "-",
        "-progress", "pipe:1", "-nostats"], lambda t: progress(0.86 + 0.06 * min(1, t / total), "measuring loudness"),
        cancel)
    found = re.findall(r"I:\s+(-?[\d.]+) LUFS", meas)
    gain = project.settings.loudness_lufs - float(found[-1]) if found and float(found[-1]) > -70 else 0.0

    progress(0.92, "writing final file")
    nmus = len(mins) // 6
    sub_in = ["-i", str(srt)] if cues else []
    meta_in = ["-i", str(meta)] if has_ch else []
    si, mi = 1 + nmus, 1 + nmus + (1 if cues else 0)
    cmd = base + sub_in + meta_in + [
        "-filter_complex", ";".join(mfl) + f";[{mlab}]volume={gain:.2f}dB,alimiter=limit=0.89:level=false[aout]",
        "-map", "0:v", "-map", "[aout]"]
    if cues:
        cmd += ["-map", f"{si}:s", "-c:s", "mov_text", "-metadata:s:s:0", "language=eng", "-disposition:s:0", "default"]
    if has_ch:
        cmd += ["-map_chapters", str(mi)]
    tmp = out.with_suffix(".tmp.mp4")
    cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart",
            "-progress", "pipe:1", "-nostats", str(tmp)]
    run_ffmpeg(cmd, lambda t: progress(0.92 + 0.08 * min(1, t / total), "writing final file"), cancel)
    tmp.replace(out)
    meta.unlink(missing_ok=True)
    progress(1.0, f"done: {out.name} ({fmt_t(total, ms=False)}, gain {gain:+.1f} dB"
                  + ("" if cues else ", no subtitles") + ")")
    return {"output": str(out), "duration": total, "gain_db": round(gain, 2), "subtitles": len(cues),
            "chapters": len(project.chapters())}
