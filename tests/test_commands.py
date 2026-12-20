import datetime as dt
import json
import shutil

import pytest

from sedit import commands, media
from sedit.commands import dispatch
from sedit.model import EditError, Project


class Ctx:
    def __init__(self, p):
        self.project = p


@pytest.fixture
def ctx(rec, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "CACHE", tmp_path / "cache")
    named = tmp_path / "2026-12-18_19-16-34.mkv"
    shutil.copy(rec, named)
    shutil.copy(rec.with_suffix(".srt"), named.with_suffix(".srt"))
    p = Project()
    c = Ctx(p)
    dispatch(c, ["add-source", str(named)])
    return c


def run(ctx, line, stdin=""):
    import shlex
    return dispatch(ctx, shlex.split(line), stdin)


def test_help_lists_commands(ctx):
    h = run(ctx, "help")
    for name in ("add-clip", "split", "audio", "text", "events", "batch"):
        assert name in h


def test_edit_flow(ctx):
    p = ctx.project
    assert "added c1" in run(ctx, "add-clip s1 0:00:01 4 --tracks 0,2:-3 --label intro")
    assert p.clips[0].audio == {"0": 0.0, "2": -3.0}
    assert "split -> new c2" in run(ctx, "split 1.5")
    run(ctx, "move c2 0")
    assert [c.id for c in p.clips] == ["c2", "c1"]
    run(ctx, "audio c1 c2 --tracks none")
    assert p.clips[0].audio == {} and p.clips[1].audio == {}
    run(ctx, "set c1 volume_db=-4 fade_out=0.5")
    assert p.clips[1].volume_db == -4
    run(ctx, "text 0 2 'Hello\\nthere' color=#ff8000 size=0.05")
    assert p.overlays[0].text == "Hello\nthere"
    run(ctx, "move o1 --start 1 --dur 3")
    assert (p.overlays[0].start, p.overlays[0].dur) == (1, 3)
    run(ctx, "marker 0 Intro")
    run(ctx, "nudge c1 out 0.5")
    assert p.clips[1].sout == 3.0        # split left c1 at 1-2.5
    st = run(ctx, "state")
    assert "c1" in st and "o1" in st and "Intro" in st and "2=Mic" in st
    js = run(ctx, "state --json")
    assert js["clips"][0]["id"] == "c2"
    run(ctx, "undo")
    assert p.clips[1].sout == 2.5


def test_errors_are_edit_errors(ctx):
    with pytest.raises(EditError):
        run(ctx, "split")
    with pytest.raises(EditError):
        run(ctx, "audio c9 --tracks 0")
    with pytest.raises(EditError):
        run(ctx, "seek 3")               # needs the running editor


def test_batch_is_one_undo_step(ctx):
    p = ctx.project
    n = len(p._undo)
    out = run(ctx, "batch", "add-clip s1 0 2\nsedit add-clip s1 3 5\n# comment\nmarker 2 B")
    assert out.count("added") == 3
    assert len(p._undo) == n + 1
    run(ctx, "undo")
    assert p.clips == [] and p.markers == []


def test_batch_rolls_back_on_error(ctx):
    with pytest.raises(EditError):
        run(ctx, "batch", "add-clip s1 0 2\nsplit nope")
    assert ctx.project.clips == []


def test_transcript_and_subs(ctx):
    t = run(ctx, "transcript s1 --grep copilot")
    assert "COPILOT: two lines" in t and "hello" not in t
    run(ctx, "add-clip s1 2.5 5")
    assert "0:00:00.500 - 0:00:02.000  [s1@3.000] COPILOT: two lines" in run(ctx, "subs")


def test_sub_commands(ctx):
    run(ctx, "add-clip s1 0 6")
    first = run(ctx, "subs").splitlines()[0]
    ref = first.split("[")[1].split("]")[0]
    run(ctx, f"sub-edit {ref} --text 'fixed line'")
    assert f"[{ref}*] fixed line" in run(ctx, "subs")
    assert f"[{ref}*] fixed line" in run(ctx, "transcript s1")
    run(ctx, "sub-add 4.5 1 'added by hand'")
    assert "+] added by hand" in run(ctx, "subs")
    assert "changed" in run(ctx, "sub-replace 'by hand' 'in the editor'")
    run(ctx, f"sub-delete {ref}")
    assert "fixed line" not in run(ctx, "subs")
    assert "DELETED" in run(ctx, "subs --deleted")
    run(ctx, f"sub-restore {ref}")
    assert "fixed line" not in run(ctx, "subs") and f"[{ref}] " in run(ctx, "subs")
    run(ctx, "undo")
    assert f"[{ref}]" not in run(ctx, "subs")          # undo brings the delete back
    with pytest.raises(EditError):
        run(ctx, "sub-edit s1@0.123 --text x")


def test_events_and_clipper(ctx, tmp_path, monkeypatch):
    jd = tmp_path / "journal"
    jd.mkdir()
    start = dt.datetime(2026, 12, 18, 19, 16, 34).astimezone().astimezone(dt.timezone.utc)

    def ev(sec, name, **kw):
        t = (start + dt.timedelta(seconds=sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return json.dumps({"timestamp": t, "event": name, **kw})
    (jd / "Journal.2026-12-18T191012.01.log").write_text("\n".join([
        ev(-30, "Bounty", Reward=1), ev(2, "Interdiction", Success=True), ev(3, "Music", MusicTrack="x"),
        ev(4, "Bounty", TotalReward=5)]) + "\n")
    monkeypatch.setattr(commands, "JOURNAL_DIR", str(jd))
    out = run(ctx, "events s1")
    assert out.splitlines()[0].startswith("0:00:02.000 Interdiction")
    assert "Music" not in out and len(out.splitlines()) == 2
    assert "Music" in run(ctx, "events s1 --all")
    mk = tmp_path / "markers.jsonl"
    mk.write_text(json.dumps({"utc": (start + dt.timedelta(seconds=5)).isoformat(), "label": "Clip that",
                              "source": "voice", "pre": 5, "post": 8}) + "\n")
    monkeypatch.setattr(commands, "CLIPPER_MARKERS", mk)
    assert run(ctx, "markers-clipper s1").startswith("0:00:05.000  Clip that")


def test_frame(ctx, tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "FRAME_DIR", tmp_path / "frames")
    run(ctx, "add-clip s1 1 3")
    out = run(ctx, "frame 0.5 --height 90")
    path = out.split()[0]
    assert path.endswith(".jpg") and (tmp_path / "frames").exists()
    assert "source time 0:00:01.500" in out


def test_batch_e_args(ctx):
    out = run(ctx, "batch -e 'add-clip s1 0 2' -e 'marker 1 X'")
    assert out.count("added") == 2


def test_save_through_editor_never_opens_a_dialog(ctx):
    calls = []
    ctx.save = lambda **kw: calls.append(kw) or "saved"
    run(ctx, "save /tmp/x.sedit.json")
    run(ctx, "save")
    assert calls == [{"path": "/tmp/x.sedit.json", "interactive": False}, {"path": None, "interactive": False}]
