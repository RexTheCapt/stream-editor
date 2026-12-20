"""Project-level subtitle edits: the recording's .srt is never touched."""
import pytest

from sedit.model import EditError, Project

SRT = {"/x/a.srt": [(1.0, 2.0, "hello Cubamaki"), (5.0, 6.0, "second line"), (20.0, 22.0, "far away")]}


def load(path):
    return SRT[path]


def proj():
    p = Project()
    p.add_source({"path": "/x/a.mkv", "duration": 60.0, "width": 1920, "height": 1080, "fps": 60.0,
                  "audio": [{"index": 0, "title": "Everything", "channels": 2}], "srt": "/x/a.srt"})
    p.add_clip("s1", 0, 10)      # timeline 0-10 = source 0-10
    p.add_clip("s1", 18, 25)     # timeline 10-17 = source 18-25
    p._undo.clear()
    return p


def test_unedited_lines_come_from_srt():
    p = proj()
    assert p.timeline_subs(load) == [(1.0, 2.0, "hello Cubamaki"), (5.0, 6.0, "second line"), (12.0, 14.0, "far away")]
    assert [c[3] for c in p.source_cues("s1", load)] == ["s1@1.000", "s1@5.000", "s1@20.000"]


def test_edit_text_and_times_undo():
    p = proj()
    p.edit_sub("s1@5.000", load, text="2nd line", start=4.5)
    cues = p.timeline_cues(load)
    assert cues[1][:3] == (4.5, 6.0, "2nd line") and cues[1][5] == "edited"
    assert SRT["/x/a.srt"][1] == (5.0, 6.0, "second line")      # .srt untouched
    p.edit_sub("s1@5.000", load, text="2nd line again")           # same ref after the start moved
    assert p.timeline_subs(load)[1] == (4.5, 6.0, "2nd line again")
    p.undo(); p.undo()
    assert p.timeline_subs(load)[1] == (5.0, 6.0, "second line")
    assert p.sub_edits == []


def test_editing_back_to_original_drops_the_edit():
    p = proj()
    p.edit_sub("s1@1.000", load, text="x")
    p.edit_sub("s1@1.000", load, text="hello Cubamaki")
    assert p.sub_edits == []


def test_delete_and_restore():
    p = proj()
    p.delete_sub("s1@20.000", load)
    assert [c[2] for c in p.timeline_subs(load)] == ["hello Cubamaki", "second line"]
    assert p.timeline_cues(load, include_deleted=True)[-1][5] == "deleted"
    p.restore_sub("s1@20.000", load)
    assert len(p.timeline_subs(load)) == 3


def test_add_at_playhead_follows_the_clip():
    p = proj()
    e = p.add_sub_at(11, 1.5, "added here", load)                 # timeline 11 = source 19 in clip 2
    assert (e.src, e.start, e.end) == ("s1", 19.0, 20.5)
    assert (11.0, 12.5, "added here") in p.timeline_subs(load)
    p.trim(p.clips[0].id, 0, 8)                                   # first clip 2 s shorter: line moves with it
    assert (9.0, 10.5, "added here") in p.timeline_subs(load)
    p.delete_sub(e.id, load)
    assert all(t != "added here" for *_, t in p.timeline_subs(load))


def test_replace_everywhere_and_one_undo():
    p = proj()
    assert p.replace_in_subs("cubamaki", "Kuwemaki", load) == 1
    assert p.timeline_subs(load)[0][2] == "hello Kuwemaki"
    p.undo()
    assert p.timeline_subs(load)[0][2] == "hello Cubamaki"


def test_saved_with_project(tmp_path):
    p = proj()
    p.edit_sub("s1@1.000", load, text="fixed")
    f = tmp_path / "p.sedit.json"
    p.save(str(f))
    q = Project.load(str(f))
    assert q.timeline_subs(load)[0][2] == "fixed"
    assert q.add_sub("s1", 30, 31, "new").id != q.sub_edits[0].id   # ids not reused


def test_bad_refs_and_values():
    p = proj()
    for bad in ("s1@3.000", "s9@1.000", "t99"):
        with pytest.raises(EditError):
            p.edit_sub(bad, load, text="x")
    with pytest.raises(EditError):
        p.edit_sub("s1@1.000", load, start=3)                     # would end before it starts
    with pytest.raises(EditError):
        p.edit_sub("s1@1.000", load, text="  ")


def test_srt_made_after_the_recording_was_added(tmp_path):
    from sedit import media
    rec = tmp_path / "r.mkv"
    p = Project()
    p.add_source({"path": str(rec), "duration": 10.0, "width": 1920, "height": 1080, "fps": 60.0,
                  "audio": [], "srt": None})
    p.add_clip("s1", 0, 10)
    assert p.refresh_subtitle_files(media.find_srt) == []
    assert p.timeline_subs(media.load_srt) == []
    seen = []
    p.listeners.append(seen.append)
    rec.with_suffix(".srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nlater\n\n")   # stream_subs.py ran
    assert p.refresh_subtitle_files(media.find_srt) == ["s1"]
    assert p.timeline_subs(media.load_srt) == [(1.0, 2.0, "later")]
    assert seen == ["subtitle files changed"] and p.dirty
    rec.with_suffix(".srt").unlink()                                                    # and removed again
    assert p.refresh_subtitle_files(media.find_srt) == ["s1"]
    assert p.timeline_subs(media.load_srt) == []
