"""Tests for the unified model-selection guard registry."""

from unittest.mock import patch

from hermes_cli.model_selection_guards import (
    SelectionWarning,
    combined_message,
    combined_selection_warning,
    selection_warnings,
)


def test_no_guard_fires_on_ordinary_model():
    # No pricing data (no provider), no data-policy rule match.
    assert selection_warnings("some/ordinary-model") == []
    assert combined_selection_warning("some/ordinary-model") is None


def test_data_policy_guard_fires_through_registry():
    warnings = selection_warnings("muse-spark-1.2-contributor", provider="custom")
    kinds = [w.kind for w in warnings]
    assert "data_policy" in kinds
    w = next(w for w in warnings if w.kind == "data_policy")
    assert "train" in w.message.lower()
    assert w.title == "Data-Training Tier Warning"


def test_include_kinds_filters_guards():
    warnings = selection_warnings(
        "muse-spark-1.2-contributor",
        provider="custom",
        include_kinds=["cost"],
    )
    assert all(w.kind == "cost" for w in warnings)
    assert not any(w.kind == "data_policy" for w in warnings)


def test_combined_selection_warning_single():
    w = combined_selection_warning("muse-spark-1.2-contributor")
    assert w is not None
    assert w.kind == "data_policy"


def test_combined_selection_warning_merges_multiple():
    cost = SelectionWarning(
        kind="cost",
        title="Expensive Model Warning",
        model="m",
        provider="p",
        message="COST BLOCK",
    )
    policy = SelectionWarning(
        kind="data_policy",
        title="Data-Training Tier Warning",
        model="m",
        provider="p",
        message="POLICY BLOCK",
    )
    with patch(
        "hermes_cli.model_selection_guards._GUARDS",
        (lambda *a: cost, lambda *a: policy),
    ):
        merged = combined_selection_warning("m")
    assert merged is not None
    assert merged.kind == "multiple"
    assert "COST BLOCK" in merged.message
    assert "POLICY BLOCK" in merged.message


def test_misbehaving_guard_never_breaks_selection():
    def _boom(*args):
        raise RuntimeError("bad guard")

    with patch(
        "hermes_cli.model_selection_guards._GUARDS",
        (_boom,),
    ):
        assert selection_warnings("anything") == []


def test_combined_message_joins_blocks():
    a = SelectionWarning("cost", "t1", "m", "p", "AAA")
    b = SelectionWarning("data_policy", "t2", "m", "p", "BBB")
    assert combined_message([a, b]) == "AAA\n\nBBB"


def test_cost_guard_still_fires_through_registry():
    # The registry must preserve the existing cost-guard behavior; feed it
    # explicit model_info so no network lookup is needed.
    from agent.models_dev import ModelInfo

    info = ModelInfo(
        id="pricey/model",
        name="pricey/model",
        family="",
        provider_id="anthropic",
        cost_input=50.0,
        cost_output=200.0,
    )
    warnings = selection_warnings(
        "pricey/model", provider="anthropic", model_info=info
    )
    assert any(w.kind == "cost" for w in warnings)


def test_offline_switch_surfaces_still_run_the_cost_guard():
    """CN P-028: switch surfaces pass allow_network=False.

    The keyword used to raise TypeError, which every surface swallowed, so the
    expensive-model confirm never fired on Desktop, CLI, dashboard or /model.
    """
    from agent.models_dev import ModelInfo

    info = ModelInfo(
        id="pricey", name="pricey", family="", provider_id="openrouter",
        cost_input=150.0, cost_output=600.0,
    )
    from hermes_cli import model_cost_guard

    with patch.object(
        model_cost_guard,
        "expensive_model_warning",
        wraps=model_cost_guard.expensive_model_warning,
    ) as spy:
        warning = combined_selection_warning(
            "pricey", provider="openrouter", model_info=info, allow_network=False,
        )
    assert warning is not None and warning.kind == "cost"
    assert spy.call_args.kwargs["allow_network"] is False
