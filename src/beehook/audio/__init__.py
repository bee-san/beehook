"""Optional per-line voice capture (plan Part 7, D15).

This subsystem is strictly additive and never load-bearing: every failure path
resolves a line to ``status: "none"`` or a ``404`` clip poll and the decoded
text is always already on the wire (D12). Nothing here can delay, duplicate,
mutate, or suppress a text/coordinate frame.

Modules:

* :mod:`beehook.audio.ring` — the monotonic frame-clock ring buffer.
* :mod:`beehook.audio.trim` — window computation + silence trimming.
* :mod:`beehook.audio.encode` — ffmpeg Opus with a stdlib WAV fallback + retention.
* :mod:`beehook.audio.clip` — the pending/ready/none clip store behind ``GET /clip/{seq}``.
* :mod:`beehook.audio.capture` — the helper process supervisor feeding the ring.
"""
