from __future__ import annotations

import pytest

from beehook.diagnostics import DiagnosticCode, DiagnosticSink, failure_diagnostic


EXPECTED_CODES = {
    DiagnosticCode.CONFIGURATION: "configuration.failed",
    DiagnosticCode.IDENTITY: "identity.failed",
    DiagnosticCode.BOUNDS: "bounds.failed",
    DiagnosticCode.DECODE: "decode.failed",
    DiagnosticCode.ASSEMBLY: "assembly.failed",
    DiagnosticCode.PLATFORM_CAPABILITY: "platform_capability.failed",
}


def test_failure_diagnostic_codes_and_messages_are_stable():
    assert {code: code.value for code in DiagnosticCode} == EXPECTED_CODES

    diagnostic = failure_diagnostic(
        DiagnosticCode.BOUNDS,
        hook_id="dialogue",
        call_site="Game.exe+0x120",
    )

    assert diagnostic.level == "error"
    assert diagnostic.code == "bounds.failed"
    assert diagnostic.message == "target data exceeded a validated bound"
    assert diagnostic.hook_id == "dialogue"
    assert diagnostic.call_site == "Game.exe+0x120"


def test_failure_diagnostic_refuses_absolute_call_site():
    with pytest.raises(ValueError, match=r"module\+0xRVA"):
        failure_diagnostic(DiagnosticCode.IDENTITY, call_site="0x7ff612341200")


@pytest.mark.parametrize(
    "hook_id",
    ["0x7ff612341200", "dialogue_0x7ff612341200", "/tmp/Game.exe", "SECRET_BYTES"],
)
def test_failure_diagnostic_refuses_address_or_path_like_hook_id(hook_id):
    with pytest.raises(ValueError, match="hook_id"):
        failure_diagnostic(DiagnosticCode.IDENTITY, hook_id=hook_id)


def test_failure_diagnostic_has_no_target_bytes_or_absolute_addresses():
    for code in DiagnosticCode:
        diagnostic = failure_diagnostic(code)
        rendered = repr(diagnostic)
        assert "payload" not in rendered
        assert "0x7ff" not in rendered


def test_sink_reports_structured_failure_once_with_count():
    sink = DiagnosticSink()

    assert sink.report_failure(DiagnosticCode.DECODE, hook_id="dialogue")
    assert not sink.report_failure(DiagnosticCode.DECODE, hook_id="dialogue")

    assert sink.count("decode.failed", hook_id="dialogue") == 2
    assert sink.emitted() == (failure_diagnostic(DiagnosticCode.DECODE, hook_id="dialogue"),)


def test_generic_report_cannot_spoof_or_poison_structured_failures():
    sink = DiagnosticSink()

    with pytest.raises(ValueError, match="report_failure"):
        sink.report(
            "error",
            "decode.failed",
            "target bytes: secret",
            call_site="Game.exe+0x120",
        )

    assert sink.report_failure(
        DiagnosticCode.DECODE,
        hook_id="dialogue",
        call_site="Game.exe+0x120",
    )


def test_generic_report_refuses_absolute_call_site():
    sink = DiagnosticSink()

    with pytest.raises(ValueError, match=r"module\+0xRVA"):
        sink.report("warn", "custom", "safe message", call_site="0x7ff612341200")


@pytest.mark.parametrize("value", [None, 0, False, [], {}])
def test_diagnostics_refuse_falsey_non_string_identifiers(value):
    with pytest.raises(ValueError, match="hook_id"):
        failure_diagnostic(DiagnosticCode.BOUNDS, hook_id=value)
    with pytest.raises(ValueError, match="call_site"):
        failure_diagnostic(DiagnosticCode.BOUNDS, call_site=value)

    sink = DiagnosticSink()
    with pytest.raises(ValueError, match="hook_id"):
        sink.report("warn", "custom", "safe message", hook_id=value)
