"""Executable GSM-style consumer contract over the real loopback WebSocket."""

from __future__ import annotations

from beehook.egress import EgressConfig, EgressServer, StatusInfo, line_frame
from beehook.geometry import SourceSpace, native_geometry
from beehook.model import DecodedLine, GlyphMeasurement, StreamId
from beehook.synthetic import run_synthetic_workflow

from tests.fakes.consumer import FakeConsumer, FakeGsmConsumer


def _line(text: str, seq: int = 1) -> DecodedLine:
    return DecodedLine(
        seq=seq,
        stream=StreamId("dialogue", "Game.exe+0x20"),
        text=text,
        encoding="cp932",
        t_first_ms=0.0,
        t_commit_ms=0.0,
    )


def _geometry():
    return native_geometry(
        sentence="Ａ",
        glyphs=(
            GlyphMeasurement(engine_index=2, x=100, y=200, width=20, height=30, text="Ａ"),
        ),
        space=SourceSpace(width=1280, height=720),
        integration_id="mages-steins-gate-steam",
    )


def _server() -> EgressServer:
    return EgressServer(
        EgressConfig(port=0),
        status=StatusInfo(
            profile_id="mages-steins-gate-steam",
            session_id="contract-session",
        ),
    )


def test_fake_gsm_extracts_and_validates_forced_bypass_coordinates() -> None:
    server = _server()
    server.start()
    try:
        with FakeGsmConsumer(server.host, server.port) as consumer:
            server.wait_for_clients(1, timeout=5.0)
            server.broadcast(
                line_frame(
                    process_path="D:\\games\\Game.exe",
                    line=_line("Ａ"),
                    geometry=_geometry(),
                )
            )
            received = consumer.recv_line()
            assert received.sentence == "Ａ"
            assert received.has_trusted_coordinates is True
            assert received.coordinates["producer"]["integrationId"] == "mages-steins-gate-steam"
    finally:
        server.close()


def test_fake_gsm_accepts_text_only_when_geometry_is_absent_or_broken() -> None:
    server = _server()
    server.start()
    try:
        with FakeGsmConsumer(server.host, server.port) as consumer:
            server.wait_for_clients(1, timeout=5.0)
            server.broadcast(line_frame(process_path="D:\\games\\Game.exe", line=_line("plain", 1)))
            absent = consumer.recv_line()
            assert absent.sentence == "plain"
            assert absent.has_trusted_coordinates is False

            server.broadcast(
                line_frame(
                    process_path="D:\\games\\Game.exe",
                    line=_line("broken", 2),
                    geometry=object(),  # type: ignore[arg-type]
                )
            )
            broken = consumer.recv_line()
            assert broken.sentence == "broken"
            assert broken.has_trusted_coordinates is False
    finally:
        server.close()


def test_synthetic_committed_line_reaches_two_agent_compatible_consumers() -> None:
    workflow = run_synthetic_workflow("successful_read")
    assert workflow.success is True
    assert workflow.line is not None
    assert workflow.geometry is not None
    server = _server()
    server.start()
    try:
        with FakeConsumer(server.host, server.port) as first, FakeConsumer(
            server.host, server.port
        ) as second:
            server.wait_for_clients(2, timeout=5.0)
            server.broadcast(
                line_frame(
                    process_path="synthetic://Game.exe",
                    line=workflow.line,
                    geometry=workflow.geometry,
                )
            )
            first_frame = first.recv_json()
            second_frame = second.recv_json()
            assert first_frame == second_frame
            assert {
                key: first_frame[key]
                for key in ("process_path", "id", "sentence", "type")
            } == {
                "process_path": "synthetic://Game.exe",
                "id": "Game.exe",
                "sentence": "hello",
                "type": "copyText",
            }
            assert first_frame["dict_from_ocr"]["producer"] == {
                "kind": "engine-hook",
                "version": 1,
                "integrationId": "synthetic-cli",
            }
    finally:
        server.close()
