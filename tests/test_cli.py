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
    assert report == {
        "command": "synthetic",
        "scenario": "successful_read",
        "status": "ok",
        "event": {
            "seq": 1,
            "stream": "dialogue@Game.exe+0x20",
            "text": "hello",
            "encoding": "cp932",
            "t_first_ms": 0.0,
            "t_commit_ms": 0.0,
            "warnings": [],
        },
    }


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
