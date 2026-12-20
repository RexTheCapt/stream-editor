# Stream Editor

Native video editor for OBS stream recordings (PySide6 + libmpv + ffmpeg/NVENC), with Claude built in.

```
stream-editor [project.sedit.json | recording.mkv | ed-longform edl.json]
```

## Editing
- **Recordings** (left): double-click to open in the source viewer. Mark **I**/**O**, then **E** to
  append or **Shift+E** to insert at the timeline playhead. *Transcript* follows whichever view is showing:
  on the timeline it lists the subtitles as they fall on the edit (timeline times, updated after every
  edit); in the source viewer, the recording's own `.srt` (from `stream_subs.py`). Copilot lines are orange.
  The line at the playhead is highlighted and kept in view (untick *Follow* to scroll freely). *Moments* shows
  clipper "clip that" markers (★) and Elite Dangerous journal events. Double-click any line to jump there.
- **Closing during an export**: the export keeps going. The editor closes and a small window shows the
  progress (with time left, *Open folder* and *Cancel export*). It closes by itself when the video is done
  and a desktop notification says so; if the export fails it stays open with the error. Closing that window
  asks whether to cancel the export.
- **Editing the transcript**: in the Transcript tab press **F2** (or right-click → *Edit line…*) to change a
  line's text and start/end (**Ctrl+Enter** saves), **Del** to remove lines, **+** to add a line at the playhead, and **A→B** to
  replace a word in every line (e.g. a system name Whisper misheard). Right-click also has *Start/End at
  playhead* and *Restore original*. Edits are stored in the project and undo with Ctrl+Z; the recording's
  `.srt` is never changed, so re-running `stream_subs.py` adds new lines without losing your fixes.
  Edited lines show ✎, added lines +, removed lines are struck through. The preview and the export both
  use the edited lines. `sedit sub-edit/sub-delete/sub-restore/sub-add/sub-replace` do the same from a
  terminal or the Claude panel.
- **Timeline**: click or drag on the ruler (the time scale along the top) to move the playhead. Clicks in the
  lanes only select clips, overlays and audio, so selecting never moves the current time.
  The video lane is magnetic (clips sit end to end). Drag a clip to reorder it, drag an edge to
  trim or extend it (up to the length of the recording), **S** splits at the playhead, **Del** deletes and closes the gap.
  Overlays (text/images) and the Music/SFX lane are free-positioned. Edits snap to clip edges, markers
  and the playhead.
- **Audio**: one lane per OBS track (A1 Everything … A6 SpotifySink) with waveforms. Double-click a clip's
  segment in a lane to switch that track on or off for the clip, or use the Inspector checkboxes + gain.
  **M** on a lane header mutes that track for the whole timeline.
- **Overlays**: Edit ▸ Add text (**T**), File ▸ Add image overlay. Position, size, font (Montserrat), colours,
  box and fade are in the Inspector. The preview uses the same fonts and coordinates as the export.
- **Markers**: **M** adds a chapter marker. Double-click the ruler to add one, double-click a marker to rename it.
  Chapters closer than 10 s together are dropped (YouTube's rule).
- **Export** (Ctrl+E): every clip renders once to a cached NVENC part (`<out>_parts/`), so re-exporting after
  a small change only re-encodes the clips that changed. Audio is normalised to -14 LUFS. Subtitles stay soft:
  a selectable track plus `.srt` / `.ass` / `.ttml` next to the video. Chapters are embedded and also written
  to `<out>_chapters.txt`.
- Keys: Space play/pause, J/K/L, ←/→ frame, Shift+←/→ 1 s, Tab switches timeline/source viewer,
  `\` fits the timeline, Ctrl+wheel zooms, Ctrl+Z / Ctrl+Shift+Z undo/redo, Ctrl+K opens Claude.

## Claude
The Claude panel runs `claude -p` (stream-json, `--resume` to keep the conversation) from `claude/`
(see `claude/CLAUDE.md`), like the ED copilot does. Its only tools are `sedit` and Read. It can read
transcripts, journal events, clipper markers and frames, and edits the timeline live. Every edit it makes
can be undone with Ctrl+Z.

## sedit
`sedit help` lists the commands. It talks to the running editor over `$XDG_RUNTIME_DIR/stream-editor.sock`;
`sedit --project FILE …` edits a saved project without the editor running.

## Development
```
.venv/bin/python -m pytest      # model, media, export (libx264 + NVENC), commands
```
The venv is a stock `python -m venv` with PySide6-Essentials, mpv (python-mpv over the system libmpv),
numpy and pytest.
