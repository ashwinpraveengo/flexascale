"""
FlexaScale Kubernetes Operator & Autonomous Controller.
"""

from importlib import import_module

_LAZY = {
    "FlexaScaleOperator": "flexascale.operator.operator",
}
"""Imported on first use: most of these need PyTorch, which a rule-based operator and the recovery service do not."""

__all__ = list(_LAZY)


def __getattr__(name: str):
    if name in _LAZY:
        return getattr(import_module(_LAZY[name]), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
