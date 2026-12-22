"""Learned policies."""

from importlib import import_module

_LAZY = {
    "GNNDependencyEncoder": "flexascale.rl.gnn_encoder",
    "GNNExtractor": "flexascale.rl.gnn_encoder",
    "ServiceDependencyGraph": "flexascale.rl.gnn_encoder",
    "MockExtractor": "flexascale.rl.mock_extractor",
    "PPOAgentManager": "flexascale.rl.ppo_agent",
}
"""Imported on first use: most of these need PyTorch, which a rule-based operator and the recovery service do not."""

__all__ = list(_LAZY)


def __getattr__(name: str):
    if name in _LAZY:
        return getattr(import_module(_LAZY[name]), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
