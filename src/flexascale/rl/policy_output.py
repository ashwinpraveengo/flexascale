"""What a controller proposes for all services in one step. No PyTorch here: rules use it too."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class PolicyOutput:
    actions: List[int]
    confidences: List[float]
    mode: str
    """'ppo_direct' or 'ppo_neighborhood'."""
    windows: List[List[str]] = field(default_factory=list)
    """Per-service list of services fed to the policy (slot order)."""
    clipped: List[List[str]] = field(default_factory=list)
    """Per-service features clipped to the trained observation bounds."""
    probabilities: List[List[float]] = field(default_factory=list)
    deltas: Optional[List[int]] = None
    """Replica change per service when the output comes from a rule rather than action indices."""
