"""Vendored MaixCAM2 hardware modules from the colleague's `maixcam2_o5_voice_py` repo.

Copied verbatim (do not edit in place; re-copy from upstream and update the
hashes below when upgrading). Only `protocol.py` is a local shim that supplies
`resample_pcm16`, which upstream keeps inside its o5 protocol module.

Upstream snapshot: maixcam2_o5_voice_py-master.zip (2026-11-10), o5/ directory.
SHA-256 of the copied files:
  audio_io.py     8F8E8F9BE9F23558A700B32C0204265081CA2EFF48A8BB20A82F4171C2F8659D
  aec.py          846D72FA383CBC0B370E7F21FE725443E829716BBE7DF2C18433970511ECEA3C
  subband_aec.py  0CC75726808EF4BB521A1F2D4DD02C66166FA734264B59C822B656183DF5BCE1
  camera_feed.py  2196145587E215AAB274FEB28779095B3636C20D557DB871F3ACECAB2F7AC4D4

What we use and why (all verified on the colleague's three MaixCAM2 units):
- audio_io.Speaker: playback through an `aplay -D plughw:0,1` pipe instead of
  maix Player.play(), whose C binding holds the GIL for the whole block and
  freezes the process (choppy audio, dropped mic data). Also merges blocks
  to ~300-600 ms, pre-buffers 120 ms at burst start and fades block edges.
- audio_io.AudioIO: non-blocking mic loop emitting exact 1 s units, with the
  sub-band echo suppressor + ducking that stops the speaker from being
  transcribed as the user (linear AEC was measured as useless on this
  hardware: LS ERLE upper bound 0 dB).
- camera_feed.CameraFeed: non-blocking camera reads, `set_fps` followed by
  restoring auto exposure (otherwise the frame is blown-out white), preview
  copies capped at 8 Hz so the mic thread is not starved.

Not vendored on purpose: o5 protocol/session, background delegation, search
and map tools, ASR client, built-in voices.
"""
