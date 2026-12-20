import pytest

from sedit.model import Clip, EditError, Project, parse_t


def proj(n=2, dur=100.0):
    p = Project()
    for i in range(n):
        p.add_source({"path": f"/x/rec{i}.mkv", "duration": dur, "width": 1920, "height": 1080, "fps": 60.0,
                      "audio": [{"index": k, "title": f"t{k}", "channels": 2} for k in range(3)], "srt": None})
    p._undo.clear()
    return p


def test_parse_t():
    assert parse_t("1:02:03.5") == 3723.5
    assert parse_t("2:03") == 123
    assert parse_t(7) == 7.0
    with pytest.raises(EditError):
        parse_t("nope")


def test_add_and_layout():
    p = proj()
    a = p.add_clip("s1", 10, 20)
    b = p.add_clip("s2", 0, 5)
    assert p.starts() == [0, 10]
    assert p.video_duration == 15
    assert p.clip_at(12)[1] is b
    assert p.to_source(12) == ("s2", 2)
    assert p.from_source("s1", 15) == [5]
    assert a.audio == {"0": 0.0}


def test_add_clamps_to_source():
    p = proj()
    c = p.add_clip("s1", -5, 500)
    assert (c.sin, c.sout) == (0, 100)
    with pytest.raises(EditError):
        p.add_clip("s1", 10, 10.01)


def test_split_and_undo():
    p = proj()
    p.add_clip("s1", 10, 20)
    (rid,) = p.split(4)
    assert [(c.sin, c.sout) for c in p.clips] == [(10, 14), (14, 20)]
    assert p.clips[1].id == rid
    p.undo()
    assert [(c.sin, c.sout) for c in p.clips] == [(10, 20)]
    p.redo()
    assert len(p.clips) == 2


def test_split_at_edge_does_nothing():
    p = proj()
    p.add_clip("s1", 10, 20)
    assert p.split(0) == []
    assert p.split(10) == []


def test_split_overlays_and_music():
    p = proj()
    p.add_clip("s1", 0, 30)
    o = p.add_text(5, 10, "hi")
    a = p.add_music("/x/m.ogg", 0, duration=60)
    made = p.split(8, lanes=("video", "overlays", "music"))
    assert len(made) == 3
    assert o.dur == 3 and p.overlays[1].start == 8 and p.overlays[1].dur == 7
    assert a.sout == 8 and p.music[1].sin == 8 and p.music[1].start == 8


def test_trim_extend_limited_by_source():
    p = proj()
    c = p.add_clip("s1", 10, 20)
    p.trim_edge(c.id, "out", 500)
    assert c.sout == 100
    p.trim_edge(c.id, "in", -50)
    assert c.sin == 0
    p.trim_edge(c.id, "in", 1000)
    assert c.length == pytest.approx(0.1)
    with pytest.raises(EditError):
        p.trim(c.id, sin=50, sout=50.05)


def test_move_clip_and_move_to_time():
    p = proj()
    a = p.add_clip("s1", 0, 10)
    b = p.add_clip("s1", 20, 25)
    c = p.add_clip("s2", 0, 3)
    p.move_clip(c.id, 0)
    assert [x.id for x in p.clips] == [c.id, a.id, b.id]
    p.move_to_time(c.id, 100)
    assert [x.id for x in p.clips] == [a.id, b.id, c.id]
    p.move_to_time(c.id, 9)       # nearest boundary in [a, b] order is after a (10)
    assert [x.id for x in p.clips] == [a.id, c.id, b.id]


def test_insert_at_time_splits():
    p = proj()
    p.add_clip("s1", 0, 10)
    before = len(p._undo)
    n = p.insert_at_time("s2", 50, 52, 4)
    assert [x.length for x in p.clips] == [4, 2, 6]
    assert p.clips[1] is n
    assert len(p._undo) == before + 1   # one undo step for the whole insert


def test_failed_edit_rolls_back():
    p = proj()
    c = p.add_clip("s1", 0, 10)
    with pytest.raises(EditError):
        with p.edit("multi"):
            p.split(5)
            p.set_audio(c.id, {"7": 0})
    assert len(p.clips) == 1


def test_audio_tracks():
    p = proj()
    c = p.add_clip("s1", 0, 10)
    p.toggle_track(c.id, 2)
    assert c.audio == {"0": 0.0, "2": 0.0}
    p.toggle_track(c.id, 0)
    assert c.audio == {"2": 0.0}
    with pytest.raises(EditError):
        p.set_audio(c.id, {"9": 0})


def test_update_types_and_guard():
    p = proj()
    c = p.add_clip("s1", 0, 10)
    p.update(c.id, volume_db="-3", label="x", fade_in=0.5)
    assert c.volume_db == -3.0 and c.label == "x"
    with pytest.raises(EditError):
        p.update(c.id, sin=3)
    o = p.add_text("0:05", 3, "hello", color="#ff0000", box="false", size=0.06)
    assert o.start == 5 and o.box is False and o.color == "#ff0000"


def test_delete_and_duplicate():
    p = proj()
    a = p.add_clip("s1", 0, 10)
    d = p.duplicate(a.id)
    assert p.clips[1] is d and d.id != a.id
    p.delete([a.id])
    assert p.clips == [d]


def test_chapters_rules():
    p = proj()
    p.add_clip("s1", 0, 100)
    p.add_marker(3, "Intro")
    p.add_marker(8, "too close")
    p.add_marker(40, "Fight")
    p.add_marker(50, "note", chapter=False)
    assert p.chapters() == [(0.0, "Intro"), (40, "Fight")]


def test_timeline_subs():
    p = proj()
    p.sources["s1"].srt = "/x/a.srt"
    p.add_clip("s1", 10, 20)
    p.add_clip("s1", 50, 60)
    cues = [(9, 11, "a"), (15, 16, "b"), (55, 70, "c"), (30, 31, "gone")]
    subs = p.timeline_subs(lambda _: cues)
    assert subs == [(0, 1, "a"), (5, 6, "b"), (15, 20, "c")]


def test_save_load_roundtrip(tmp_path):
    p = proj()
    p.add_clip("s1", 1, 2)
    p.add_text(0, 1, "t")
    f = tmp_path / "p.sedit.json"
    p.save(f)
    q = Project.load(f)
    assert q.snapshot() == p.snapshot()
    assert q.add_clip("s1", 3, 4).id == "c2"


def test_listeners_called_once_per_edit():
    p = proj()
    seen = []
    p.listeners.append(seen.append)
    p.insert_at_time("s1", 0, 5, 0)
    assert seen == ["insert clip"]


def test_playhead_saved_with_project_but_not_undone(tmp_path):
    p = proj()
    p.add_clip("s1", 0, 50)
    p.playhead = 12.345
    p.add_clip("s2", 0, 5)
    p.undo()
    assert p.playhead == 12.345                # undo never moves the playhead
    f = tmp_path / "x.sedit.json"
    p.save(str(f))
    q = Project.load(str(f))
    assert q.playhead == 12.345
    assert "playhead" not in q.snapshot()      # not part of the undo state


def test_old_project_without_playhead_starts_at_zero(tmp_path):
    import json
    p = proj()
    f = tmp_path / "old.sedit.json"
    f.write_text(json.dumps(p.snapshot()))
    assert Project.load(str(f)).playhead == 0.0
