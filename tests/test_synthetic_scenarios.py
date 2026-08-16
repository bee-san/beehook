from __future__ import annotations

from dataclasses import replace

import pytest

from beehook.synthetic import (
    SyntheticScenarioResult,
    invalid_range_scenario,
    partial_read_scenario,
    run_synthetic_scenario,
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
