import json
import subprocess

import pytest

from sedit import media, render
from sedit.model import Project


def streams(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-show_format", "-of", "json",
                        str(path)], capture_output=True, text=True, check=True)
    return json.loads(r.stdout)


def mean_volume(path, start=0, dur=None):
    cmd = ["ffmpeg", "-nostdin", "-ss", str(start)] + (["-t", str(dur)] if dur else []) + [
        "-i", str(path), "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"]
    err = subprocess.run(cmd, capture_output=True, text=True).stderr
    return float(err.split("mean_volume:")[1].split()[0])


@pytest.fixture
def project(rec, tmp_path):
    p = Project()
    s = p.add_source(media.probe(rec))
    p.add_clip(s.id, 0.5, 2.5)                       # track 0 (tone)
    c2 = p.add_clip(s.id, 3.0, 5.0)
    p.set_audio(c2.id, {"1": 0.0})                   # silent track only
    p.add_text(0.2, 3.0, "Hello: world's 100%", fade=0.3)
    img = tmp_path / "logo.png"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red@0.5:s=64x64,format=rgba",
                    "-frames:v", "1", str(img)], check=True)
    p.add_image(1.0, 2.0, str(img))
    p.add_marker(0, "Start")
    p.add_marker(2.0, "too close for youtube")
    return p


def test_export(project, tmp_path):
    out = tmp_path / "out.mp4"
    seen = []
    res = render.export(project, out, media.load_srt, progress=lambda f, m: seen.append(f), encoder="libx264")
    info = streams(out)
    kinds = [s["codec_type"] for s in info["streams"] if s["codec_type"] != "data"]  # data = mp4 chapter track
    assert kinds == ["video", "audio", "subtitle"]
    assert abs(float(info["format"]["duration"]) - 4.0) < 0.15
    assert info["streams"][0]["width"] == 320
    assert len(info["chapters"]) == 1
    assert res["subtitles"] == 2
    assert out.with_suffix(".srt").read_text().count("-->") == 2
    assert "Copilot" in out.with_suffix(".ass").read_text()
    assert out.with_name("out_chapters.txt").read_text() == "00:00 Start\n"
    assert seen[-1] == 1.0
    # first clip has the tone, the second only the silent track
    assert mean_volume(out, 0.2, 1.5) > -40
    assert mean_volume(out, 2.3, 1.5) < -60


def test_parts_are_cached(project, tmp_path):
    out = tmp_path / "out.mp4"
    render.export(project, out, media.load_srt, encoder="libx264")
    parts = sorted((tmp_path / "out_parts").glob("*.mp4"))
    mt = {p.name: p.stat().st_mtime_ns for p in parts}
    project.update(project.clips[1].id, volume_db=-6)
    render.export(project, out, media.load_srt, encoder="libx264")
    parts2 = sorted((tmp_path / "out_parts").glob("*.mp4"))
    assert len(parts2) == 2
    same = [p for p in parts2 if mt.get(p.name) == p.stat().st_mtime_ns]
    assert len(same) == 1          # only the edited clip was re-rendered; the stale part was removed


def test_music_and_lane_mute(project, tmp_path, rec):
    project.settings.lane_mute = {"0": True}
    project.add_music(str(rec), 0.0, sin=0, sout=4, gain_db=-6)
    out = tmp_path / "m.mp4"
    render.export(project, out, media.load_srt, encoder="libx264")
    # track 0 muted on the timeline, but the music lane brings the source's first track back
    assert mean_volume(out, 2.3, 1.5) > -40


def test_part_plan_escapes_text(project, tmp_path):
    _, cmd, _ = render.part_plan(project, 0, tmp_path, encoder="libx264")
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "textfile=" in fc and "Hello" not in fc   # text goes through a file, never inline
    assert "overlay=" in fc and "drawtext=" in fc


def test_cancel(project, tmp_path):
    with pytest.raises(render.Cancelled):
        render.export(project, tmp_path / "c.mp4", media.load_srt, cancel=lambda: True, encoder="libx264")


def test_export_nvenc(project, tmp_path):
    probe = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=0.1",
                            "-c:v", "h264_nvenc", "-f", "null", "-"], capture_output=True)
    if probe.returncode:
        pytest.skip("no NVENC here")
    out = tmp_path / "nv.mp4"
    render.export(project, out, media.load_srt)
    assert abs(float(streams(out)["format"]["duration"]) - 4.0) < 0.15


def test_run_ffmpeg_survives_chatty_stderr():
    """Regression: ebur128 at -v info writes far more than the 64 KB pipe buffer to stderr; the loudness
    step used to deadlock on it (16 min cut: ~1.2 MB of stderr, export stuck at 'measuring loudness')."""
    import time
    cmd = ["ffmpeg", "-nostdin", "-v", "info", "-f", "lavfi", "-i", "sine=f=440:d=600:sample_rate=48000",
           "-filter_complex", "[0:a]ebur128[e]", "-map", "[e]", "-f", "null", "-", "-progress", "pipe:1", "-nostats"]
    t = time.time()
    err = render.run_ffmpeg(cmd, lambda _t: None)
    assert time.time() - t < 30
    assert "Integrated loudness" in err      # the summary at the end of stderr is kept


def test_export_without_subtitles_or_chapters(rec, tmp_path):
    """A recording with no .srt and no chapter markers: a plain video, and no empty or stale sidecars."""
    p = Project()
    info = media.probe(rec)
    info["srt"] = None                                # as if stream_subs.py was never run
    s = p.add_source(info)
    p.add_clip(s.id, 0.5, 2.5)
    out = tmp_path / "plain.mp4"
    for ext in (".srt", ".ass", ".ttml"):              # left by an earlier export with subtitles
        out.with_suffix(ext).write_text("stale")
    out.with_name("plain_chapters.txt").write_text("00:00 stale\n")
    msgs = []
    res = render.export(p, out, media.load_srt, progress=lambda f, m: msgs.append(m), encoder="libx264")
    assert res["subtitles"] == 0 and res["chapters"] == 0
    kinds = [x["codec_type"] for x in streams(out)["streams"] if x["codec_type"] != "data"]
    assert kinds == ["video", "audio"]
    assert not streams(out).get("chapters")
    for ext in (".srt", ".ass", ".ttml"):
        assert not out.with_suffix(ext).exists()
    assert not out.with_name("plain_chapters.txt").exists()
    assert "no subtitles" in msgs[-1]
