"""GET /clip/{seq} route tests (plan Part 8 HTTP surface).

Wires a :class:`beehook.audio.clip.ClipStore` into the loopback egress server
and exercises the frozen 200/202/404 contract over the real socket, plus the
"no path joined from request input" guard and the audio-disabled default.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from beehook.audio.clip import ClipStore
from beehook.audio.encode import EncodedClip
from beehook.audio.trim import WindowBounds
from beehook.egress import CoordinateTier, EgressConfig, EgressServer, StatusInfo

from .fakes.consumer import http_get_raw


def _status() -> StatusInfo:
    return StatusInfo(profile_id="p", session_id="s", coordinate_tier=CoordinateTier.TEXT_ONLY)


def _server(clip_store: ClipStore | None = None) -> EgressServer:
    return EgressServer(EgressConfig(port=0), status=_status(), clip_store=clip_store)


def _ready(tmp_path: Path, seq: int, fmt: str = "opus") -> EncodedClip:
    path = tmp_path / f"{seq:06d}.{fmt}"
    path.write_bytes(b"OggS-real-body")
    return EncodedClip(seq=seq, path=path, format=fmt)


class TestClipRoute:
    def test_ready_clip_returns_200_with_body_and_type(self, tmp_path: Path):
        store = ClipStore()
        store.mark_ready(_ready(tmp_path, 5), window=WindowBounds(0.0, 100.0), duration_ms=90.0, trimmed=True)
        server = _server(store)
        server.start()
        try:
            resp = http_get_raw(server.host, server.port, "/clip/5")
            assert resp["status"] == 200
            assert resp["body"] == b"OggS-real-body"
            assert resp["content_type"] == "audio/ogg"
        finally:
            server.close()

    def test_pending_clip_returns_202_empty(self, tmp_path: Path):
        store = ClipStore()
        store.mark_pending(9)
        server = _server(store)
        server.start()
        try:
            resp = http_get_raw(server.host, server.port, "/clip/9")
            assert resp["status"] == 202
            assert resp["body"] == b""
        finally:
            server.close()

    def test_unknown_clip_returns_404(self):
        server = _server(ClipStore())
        server.start()
        try:
            assert http_get_raw(server.host, server.port, "/clip/123")["status"] == 404
        finally:
            server.close()

    def test_non_integer_seq_returns_404_and_joins_no_path(self):
        server = _server(ClipStore())
        server.start()
        try:
            resp = http_get_raw(server.host, server.port, "/clip/../etc/passwd")
            assert resp["status"] == 404
        finally:
            server.close()

    def test_clip_route_404_when_audio_disabled(self):
        server = _server(clip_store=None)  # audio disabled: no store
        server.start()
        try:
            assert http_get_raw(server.host, server.port, "/clip/1")["status"] == 404
        finally:
            server.close()

    def test_status_route_still_works_with_a_store(self):
        from .fakes.consumer import http_get

        server = _server(ClipStore())
        server.start()
        try:
            assert http_get(server.host, server.port, "/status")["status"] == 200
        finally:
            server.close()
