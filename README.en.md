# Player — the media player of Bobi.Studio

*[Version française](README.md)*

Plays files and playlists to air on the MXL bus. Submodule of [bobi.studio](https://github.com/bob-integration/bobistudio), mounted at `plugins/player/`.

## What it does

A playout player: video, audio and timecode, locked to the PTP grid (genlock). Full transport: play, pause, cue, speed from 0.25× to 4×, frame stepping, In/Out marks, range loop.

Containers read: mp4, mkv, mov, mxf, avi, ts, m2ts and http(s) URLs. Video formats decoded: H.264, H.265, MPEG-2 (including XDCAM HD422), ProRes (including 4444 with alpha), DNxHD and DNxHR, QuickTime Animation, AV1, and more broadly whatever libav decodes. A clip that does not match the output format is flagged; the Transcoder makes a version in the right format, which the player picks up on its own.

![Player console: transport, playlist, preview and meters](docs/console.png)

## Playlist

An entry points to a **media asset**, not a path: the playlist survives a file being moved and the project being imported on another installation. An asset missing from the node is fetched before it plays, with its progress shown on the row.

Each entry has its own marks, loop and end pause. Clips chain automatically by default; the playlist can loop.

Dropping a clip while playing cuts nothing: it becomes the next one.

## Play while recording

A file a Recorder is still writing (MOV or MXF) plays with a delay. **LIVE** jumps back to 3 s behind the edge; when the file is closed, its end becomes a normal clip end.

## Several players together

- **A/B/C playback**: several players share one playlist, each cued on the next item while another one is on air.
- **Synchronous playback**: several players play together, frame-accurate, one clip each.

## Outputs

| Flow | Content |
| --- | --- |
| `<host>` | video |
| `<host>_audio` | 8 channels, freely routed from the clip's tracks |
| `<host>_anc_1`, `_anc_2` | clip TC, on-air TC (count up or down) |
| `<host>_monitor` | stereo monitoring, solo as on a console |
| `<host>_osd` | option: video with name, remaining time, playlist and levels burnt in |
| `<host>_key` | option: alpha of a transparent clip, for a linear keyer |

The video output can be published band by band (slice mode) and in native interlace.

![OSD output: clip, elapsed and remaining time, playlist position, next clip, levels](docs/osd.png)

## Macros and external control

Twenty-seven actions are exposed to macros and triggers — play, cue, playlist, loop, speed, audio routing, OSD — and the player state can be read in conditions.

## Requirements

Media image `bobi-media` 0.28.2 or later on the node.

## Resources

Three pinned cores, 2 GiB declared. Measured on 2026-10-30 at 1080p50 with no playlist loaded: 98 to 149 MiB.

## License

GNU GPL v3 or later — see `LICENSE`.
