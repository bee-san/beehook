from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

import beehook.cli as cli
from beehook.cli import main
from tests.contract import validate_native_geometry
from tests.fakes.consumer import FakeGsmConsumer


def _json_output(capsys) -> dict[str, Any]:
    captured = capsys.readouterr()
    assert captured.err == ""
    return json.loads(captured.out)


def test_help_exposes_doctor_and_synthetic(capsys):
    with pytest.raises(SystemExit) as raised:
        main(["--help"])

    assert raised.value.code == 0
    output = capsys.readouterr().out
    assert "doctor" in output
    assert "synthetic" in output


_STUB_COMMANDS = (
    ("attach", ["attach"]),
    ("hook", ["hook", "--hcode", "/HQN@0x401000"]),
    ("profiles", ["profiles"]),
)


@pytest.mark.parametrize(("command", "_invocation"), _STUB_COMMANDS)
def test_top_level_help_labels_stub_commands_truthfully(
    command,
    _invocation,
    capsys,
):
    with pytest.raises(SystemExit) as raised:
        main(["--help"])

    assert raised.value.code == 0
    output = capsys.readouterr().out
    summary = next(
        line.strip()
        for line in output.splitlines()
        if line.strip().startswith(f"{command} ")
    )
    assert "stub" in summary.lower()
    assert "not implemented" in summary.lower()


@pytest.mark.parametrize(("command", "_invocation"), _STUB_COMMANDS)
def test_stub_subcommand_help_says_it_is_not_implemented(
    command,
    _invocation,
    capsys,
):
    with pytest.raises(SystemExit) as raised:
        main([command, "--help"])

    assert raised.value.code == 0
    output = capsys.readouterr().out.lower()
    assert "stub" in output
    assert "not implemented" in output


@pytest.mark.parametrize(("command", "invocation"), _STUB_COMMANDS)
def test_stub_commands_exit_3_at_runtime(command, invocation, capsys):
    with pytest.raises(SystemExit) as raised:
        main(invocation)

    assert raised.value.code == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"beehook: '{command}' is not implemented in this build yet\n"


def test_doctor_reports_core_and_platform_capabilities(capsys):
    assert main(["doctor"]) == 0

    report = _json_output(capsys)
    assert report["command"] == "doctor"
    assert report["status"] == "ok"
    assert report["schema_max"] == 1
    capabilities = report["capabilities"]
    assert isinstance(capabilities, dict)
    assert capabilities["platform_neutral_core"] is True
    assert isinstance(capabilities["windows_acquisition"], bool)
    diagnostics = report["diagnostics"]
    assert isinstance(diagnostics, list)
    assert all("action" in item for item in diagnostics)


def test_doctor_does_not_claim_stubbed_acquisition_is_ready(monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.importlib.util, "find_spec", lambda name: object())

    assert main(["doctor"]) == 0

    report = _json_output(capsys)
    assert report["capabilities"]["windows_platform"] is True
    assert report["capabilities"]["windows_acquisition"] is False
    assert "not implemented" in report["diagnostics"][0]["message"]
    assert "synthetic" in report["diagnostics"][0]["action"]


def test_synthetic_runs_identity_profile_decode_assembly_and_event_output(capsys):
    assert main(["synthetic"]) == 0

    report = _json_output(capsys)
    assert {
        key: report[key]
        for key in ("command", "scenario", "status", "event")
    } == {
        "command": "synthetic",
        "scenario": "successful_read",
        "status": "ok",
        "event": {
            "seq": 1,
            "stream": "dialogue@Game.exe+0x20",
            "text": "hello",
                "encoding": "decoder:decoder.py",
            "t_first_ms": 0.0,
            "t_commit_ms": 0.0,
            "warnings": [],
        },
    }
    frame = report["frame"]
    measurements = [
        (1, "h", 101, 200, 17, 24),
        (2, "e", 121, 201, 13, 24),
        (4, "l", 139, 199, 19, 24),
        (5, "l", 161, 200, 11, 24),
        (6, "o", 176, 202, 23, 24),
    ]
    assert frame == {
        "process_path": "synthetic://Game.exe",
        "id": "Game.exe",
        "sentence": "hello",
        "type": "copyText",
        "dict_from_ocr": {
            "schema": "gsm_overlay_coords_v1",
            "coordinate_space": {
                "source_width": 1280,
                "source_height": 720,
                "mode": "source_content",
            },
            "lines": [
                {
                    "text": "hello",
                    "bounding_rect": {
                        "x1": 101,
                        "y1": 199,
                        "x2": 199,
                        "y2": 199,
                        "x3": 199,
                        "y3": 226,
                        "x4": 101,
                        "y4": 226,
                    },
                    "words": [
                        {
                            "text": character,
                            "bounding_rect": {
                                "x1": x,
                                "y1": y,
                                "x2": x + width,
                                "y2": y,
                                "x3": x + width,
                                "y3": y + height,
                                "x4": x,
                                "y4": y + height,
                            },
                        }
                        for _engine_index, character, x, y, width, height in measurements
                    ],
                }
            ],
            "producer": {
                "kind": "engine-hook",
                "version": 1,
                "integrationId": "synthetic-cli",
            },
            "bypass_ocr": True,
        },
        "beehook": {
            "v": 1,
            "seq": 1,
            "geometry": {
                "schema": "gsm_text_geometry_v1",
                "coordinateSpace": {
                    "kind": "engine-logical",
                    "width": 1280,
                    "height": 720,
                },
                "bounds": {"x": 101, "y": 199, "width": 98, "height": 27},
                "lines": [
                    {
                        "bounds": {
                            "x": 101,
                            "y": 199,
                            "width": 98,
                            "height": 27,
                        },
                        "glyphStart": 0,
                        "glyphEnd": 5,
                    }
                ],
                "glyphs": [
                    {
                        "engineIndex": engine_index,
                        "text": character,
                        "x": x,
                        "y": y,
                        "width": width,
                        "height": height,
                    }
                    for engine_index, character, x, y, width, height in measurements
                ],
                "producer": {
                    "kind": "engine-hook",
                    "version": 1,
                    "integrationId": "synthetic-cli",
                },
            },
        },
    }

    class ProducedFrame:
        def recv_json(self):
            return frame

    gsm_line = FakeGsmConsumer.recv_line(ProducedFrame())  # type: ignore[arg-type]
    assert gsm_line.sentence == "hello"
    assert gsm_line.has_trusted_coordinates is True
    validate_native_geometry(frame["beehook"]["geometry"])


def test_synthetic_cli_degrades_to_text_only_without_observed_measurements(
    monkeypatch,
    capsys,
):
    from dataclasses import replace
    from beehook.synthetic import run_synthetic_workflow

    workflow = run_synthetic_workflow()
    assert workflow.success and workflow.line is not None
    monkeypatch.setattr(
        cli,
        "run_synthetic_workflow",
        lambda scenario: replace(workflow, geometry=None),
    )

    assert main(["synthetic"]) == 0
    report = _json_output(capsys)
    frame = report["frame"]

    assert frame["sentence"] == "hello"
    assert "dict_from_ocr" not in frame
    assert "geometry" not in frame["beehook"]


def test_synthetic_success_prints_one_finite_json_document(capsys):
    assert main(["synthetic"]) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("\n") == 1
    report = json.loads(captured.out)
    json.dumps(report, allow_nan=False)


def test_synthetic_failure_has_stable_exit_and_actionable_diagnostic(capsys):
    assert main(["synthetic", "--scenario", "target_change"]) == 4

    report = _json_output(capsys)
    assert report == {
        "command": "synthetic",
        "scenario": "target_change",
        "status": "error",
        "diagnostics": [
            {
                "code": "identity.failed",
                "message": "target identity could not be verified",
                "action": "Verify the target executable and select a matching hash-pinned profile.",
            }
        ],
    }


@pytest.mark.parametrize(
    ("scenario", "diagnostic"),
    [
        (
            "partial_read",
            {
                "code": "platform_capability.failed",
                "message": "required platform capability is unavailable",
                "action": "Inspect the synthetic read fault; Windows APIs are not required.",
            },
        ),
        (
            "invalid_range",
            {
                "code": "bounds.failed",
                "message": "target data exceeded a validated bound",
                "action": "Correct the hook range so it remains inside the target module.",
            },
        ),
    ],
)
def test_other_synthetic_failures_remain_stable(capsys, scenario, diagnostic):
    assert main(["synthetic", "--scenario", scenario]) == 4

    assert _json_output(capsys) == {
        "command": "synthetic",
        "scenario": scenario,
        "status": "error",
        "diagnostics": [diagnostic],
    }


def test_synthetic_partial_read_does_not_recommend_windows_acquisition(capsys):
    assert main(["synthetic", "--scenario", "partial_read"]) == 4

    report = _json_output(capsys)
    diagnostic = report["diagnostics"][0]
    assert diagnostic["code"] == "platform_capability.failed"
    assert diagnostic["action"] == (
        "Inspect the synthetic read fault; Windows APIs are not required."
    )


def test_module_invocation_works_outside_repository(tmp_path: Path):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    completed = subprocess.run(
        [sys.executable, "-m", "beehook", "--help"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert "doctor" in completed.stdout
    assert "synthetic" in completed.stdout
    assert completed.stderr == ""


def test_installed_entrypoint_works_outside_repository(tmp_path: Path):
    executable = shutil.which("beehook")
    assert executable is not None
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    completed = subprocess.run(
        [executable, "synthetic"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    report = json.loads(completed.stdout)
    assert report["status"] == "ok"
    assert report["event"]["text"] == "hello"
    assert completed.stderr == ""
