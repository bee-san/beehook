from __future__ import annotations

from dataclasses import replace

import pytest

import beehook.synthetic as synthetic_module
from beehook.model import GlyphMeasurement
from beehook.reader import CoordinateSpace, ReaderEvent
from beehook.synthetic import (
    SyntheticScenarioResult,
    invalid_range_scenario,
    partial_read_scenario,
    run_synthetic_scenario,
    run_synthetic_workflow,
    standard_scenarios,
    successful_read_scenario,
    target_change_scenario,
)


def test_successful_synthetic_scenario_reports_only_observed_size():
    result = run_synthetic_scenario(successful_read_scenario())

    assert result == SyntheticScenarioResult(
        name="successful_read",
        success=True,
        observed_size=5,
        diagnostics=(),
    )
    assert not hasattr(result, "payload")
    assert not hasattr(result, "address")


def test_failing_synthetic_scenarios_return_stable_sanitized_diagnostics():
    cases = [
        (partial_read_scenario(), "platform_capability.failed"),
        (invalid_range_scenario(), "bounds.failed"),
        (target_change_scenario(), "identity.failed"),
    ]

    for scenario, expected_code in cases:
        result = run_synthetic_scenario(scenario)
        assert not result.success
        assert result.observed_size == 0
        assert [diagnostic.code for diagnostic in result.diagnostics] == [expected_code]
        rendered = repr(result)
        assert "synthetic executable" not in rendered
        assert "0x10000000" not in rendered


def test_standard_scenarios_have_deterministic_order_and_results():
    scenarios = standard_scenarios()

    assert tuple(scenario.name for scenario in scenarios) == (
        "successful_read",
        "partial_read",
        "invalid_range",
        "target_change",
    )
    assert tuple(run_synthetic_scenario(scenario).success for scenario in scenarios) == (
        True,
        False,
        False,
        False,
    )


def test_malformed_scenario_becomes_configuration_diagnostic():
    scenario = replace(successful_read_scenario(), expected_sha256=True)

    result = run_synthetic_scenario(scenario)

    assert not result.success
    assert result.diagnostics[0].code == "configuration.failed"


@pytest.mark.parametrize(
    "name",
    ["0x10000000", "leak_0x10000000", "address_7ff612341200", "secretpayload"],
)
def test_scenario_name_cannot_persist_an_address_or_target_bytes(name):
    scenario = replace(successful_read_scenario(), name=name)

    result = run_synthetic_scenario(scenario)

    assert result.name == "invalid_scenario"
    assert result.diagnostics[0].code == "configuration.failed"


def test_workflow_geometry_preserves_synthetic_engine_array_measurements_exactly():
    result = run_synthetic_workflow()

    assert result.success is True
    assert result.line is not None
    assert result.line.text == "hello"
    assert result.geometry is not None
    observed = [
        (
            glyph.engine_index,
            glyph.text,
            glyph.x,
            glyph.y,
            glyph.width,
            glyph.height,
        )
        for glyph in result.geometry.glyphs
    ]
    assert observed == [
        (1, "h", 101, 200, 17, 24),
        (2, "e", 121, 201, 13, 24),
        (4, "l", 139, 199, 19, 24),
        (5, "l", 161, 200, 11, 24),
        (6, "o", 176, 202, 23, 24),
    ]
    assert [item[0] for item in observed] != list(range(len("hello")))
    assert [(item[2], item[4]) for item in observed] != [
        (100 + index * 12, 12) for index in range(len("hello"))
    ]
    assert result.geometry.producer_kind == "engine-hook"


def test_workflow_geometry_uses_the_reader_event_measurement_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = GlyphMeasurement(
        engine_index=7,
        x=321,
        y=123,
        width=45,
        height=21,
        text="observed",
    )
    reader_event = ReaderEvent(
        sentence="observed",
        glyphs=(observed,),
        coordinate_space=CoordinateSpace(
            kind="scaled-window-client",
            client_width=800,
            client_height=600,
            scale_x=1.0,
            scale_y=1.0,
        ),
        captured_at_ms=5.0,
        hook_id="dialogue",
        encoding="decoder:decoder.py",
    )
    monkeypatch.setattr(
        synthetic_module.PollingReader,
        "snapshot",
        lambda self: reader_event,
    )

    result = run_synthetic_workflow()

    assert result.line is not None and result.line.text == "observed"
    assert result.geometry is not None
    glyph = result.geometry.glyphs[0]
    assert (
        glyph.engine_index,
        glyph.x,
        glyph.y,
        glyph.width,
        glyph.height,
        glyph.text,
    ) == (7, 321, 123, 45, 21, "observed")


def test_workflow_without_reader_measurements_never_claims_engine_hook_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader_event = ReaderEvent(
        sentence="text only",
        glyphs=(),
        coordinate_space=None,
        captured_at_ms=5.0,
        hook_id="dialogue",
        encoding="decoder:decoder.py",
    )
    monkeypatch.setattr(
        synthetic_module.PollingReader,
        "snapshot",
        lambda self: reader_event,
    )

    result = run_synthetic_workflow()

    assert result.success is True
    assert result.line is not None and result.line.text == "text only"
    assert result.geometry is None
