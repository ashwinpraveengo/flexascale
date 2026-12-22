"""
FlexaScale Live State Aggregator & Graph Inference.

Provides online telemetry aggregation, schema vector transformation,
and dynamic caller-callee dependency graph inference with EMA decay.
"""

from importlib import import_module

_LAZY = {
    "LiveGraphInference": "flexascale.state.graph_inference",
    "LiveClusterState": "flexascale.state.live_builder",
    "LiveStateBuilder": "flexascale.state.live_builder",
}
"""Imported on first use: most of these need PyTorch, which a rule-based operator and the recovery service do not."""

__all__ = list(_LAZY)


def __getattr__(name: str):
    if name in _LAZY:
        return getattr(import_module(_LAZY[name]), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
