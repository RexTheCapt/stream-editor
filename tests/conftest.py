import subprocess

import pytest


@pytest.fixture(scope="session")
def rec(tmp_path_factory):
    """A 6 s 320x180 'OBS recording': video + 3 named audio tracks (tone, silence, tone) + an .srt sidecar."""
    d = tmp_path_factory.mktemp("media")
    p = d / "rec.mkv"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=6",
        "-f", "lavfi", "-i", "sine=f=440:d=6:sample_rate=48000",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=6",
        "-f", "lavfi", "-i", "sine=f=880:d=6:sample_rate=48000",
        "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-shortest",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac",
        "-metadata:s:a:0", "title=Everything", "-metadata:s:a:1", "title=Discord",
        "-metadata:s:a:2", "title=Mic", str(p)], check=True)
    (d / "rec.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nhello <b>there</b>\n\n"
        "2\n00:00:03,000 --> 00:00:04,500\nCOPILOT: two\nlines\n\n")
    return p
