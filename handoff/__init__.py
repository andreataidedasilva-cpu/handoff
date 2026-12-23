"""Handoff: agents that remember, coordinate, and never solve it twice."""

from .agents import AuditorAgent, ResolverAgent, TriageAgent
from .context import ContextBudget
from .coordination import CoordinationManager
from .store import LocalMemoryStore
from .trust import TrustManager

__all__ = [
    "AuditorAgent",
    "ContextBudget",
    "CoordinationManager",
    "LocalMemoryStore",
    "ResolverAgent",
    "TriageAgent",
    "TrustManager",
]

__version__ = "0.7.0"
