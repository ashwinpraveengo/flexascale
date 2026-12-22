"""
FlexaScale simulator package.

Exports:
    FlexaScaleEnv   – Gymnasium environment for trace-driven RL training.
    MockClusterEnv  – Synthetic mock environment (backward compatibility).
"""

from importlib import import_module

_LAZY = {
    "FlexaScaleEnv": "flexascale.simulator.flexascale_env",
    "MockClusterEnv": "flexascale.simulator.mock_env",
}
"""Imported on first use: most of these need PyTorch, which a rule-based operator and the recovery service do not."""

__all__ = list(_LAZY)


def __getattr__(name: str):
    if name in _LAZY:
        return getattr(import_module(_LAZY[name]), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
