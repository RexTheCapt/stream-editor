import json

import pytest

from sedit import media
from sedit.model import Project


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "CACHE", tmp_path / "cache")


def test_probe(rec):
    info = media.probe(rec)
    assert info["width"] == 320 and info["fps"] == 30
    assert [a["title"] for a in info["audio"]] == ["Everything", "Discord", "Mic"]
    assert abs(info["duration"] - 6) < 0.2
    assert info["srt"].endswith("rec.srt")


def test_load_srt(rec):
    cues = media.load_srt(str(rec.with_suffix(".srt")))
    assert cues == [(1.0, 2.0, "hello there"), (3.0, 4.5, "COPILOT: two lines")]


def test_peaks(rec):
    outs = media.build_peaks(str(rec), 3)
    pk = media.load_peaks(str(rec), 3)
    assert all(o.exists() for o in outs)
    assert len(pk[0]) == pytest.approx(6 * media.PEAKS_PER_SEC, abs=media.PEAKS_PER_SEC)
    assert pk[0].max() > 0.1 and pk[1].max() < 0.01


def test_thumbs(rec):
    media.build_thumbs(str(rec))
    th = media.list_thumbs(str(rec))
    assert th and th[0][0] == 0.0


def test_import_longform_edl(rec, tmp_path):
    edl = {"output": str(tmp_path / "o.mp4"), "sources": {"s1": str(rec)}, "audio_track": 0,
           "clips": [{"id": "W", "card": {"title": "WARN"}},
                     {"id": "A01", "src": "s1", "in": "0:00:01", "out": "0:00:03", "chapter": "Intro"},
                     {"id": "A02", "src": "s1", "in": 4, "out": 5.5, "note": "bit"}]}
    f = tmp_path / "edl.json"
    f.write_text(json.dumps(edl))
    p = Project()
    notes = media.import_longform_edl(p, f)
    assert len(notes) == 1
    assert [(c.sin, c.sout, c.label) for c in p.clips] == [(1, 3, "A01"), (4, 5.5, "bit")]
    assert [(m.t, m.label) for m in p.markers] == [(0, "Intro")]
    assert p.overlays[0].text == "Intro" and p.overlays[0].dur == 4.6
    assert len(p._undo) == 1


def test_cue_index():
    cues = [(1.0, 2.0, "a"), (3.0, 4.0, "b"), (10.0, 12.0, "c")]
    assert media.cue_index(cues, 0.5) is None
    assert media.cue_index(cues, 1.0) == 0
    assert media.cue_index(cues, 2.3) == 0          # held 0.5 s after it ends
    assert media.cue_index(cues, 2.6) is None
    assert media.cue_index(cues, 3.5) == 1
    assert media.cue_index(cues, 11) == 2
    assert media.cue_index([], 5) is None


def test_missing_recording_has_no_media(tmp_path):
    gone = str(tmp_path / "deleted_after_upload.mkv")
    assert media.load_peaks(gone, 3) == [None, None, None]
    assert media.list_thumbs(gone) == []


def test_last_started():
    cues = [(1.0, 2.0, "a"), (3.0, 4.0, "b")]
    assert media.last_started(cues, 0.5) is None
    assert media.last_started(cues, 2.8) == 0      # in the pause after "a"
    assert media.last_started(cues, 50) == 1
