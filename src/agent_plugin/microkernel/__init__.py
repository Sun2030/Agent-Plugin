"""声明式 AgentScope 2.0 插件微内核 (`agent_plugin.microkernel`)."""

from .context import PluginContext, RegisteredMiddleware, RegisteredSOPStep
from .errors import (
    CapabilityDeniedError,
    DependencyResolutionError,
    PluginConflictError,
    PluginError,
    StalePluginContextError,
)
from .host import AgentPluginHost, ConflictPolicy, LoadedPluginRecord
from .ledger import Registration, TeardownLedger
from .manifest import PluginCapability, PluginLayer, PluginManifest

__all__ = [
    "AgentPluginHost",
    "CapabilityDeniedError",
    "ConflictPolicy",
    "DependencyResolutionError",
    "LoadedPluginRecord",
    "PluginCapability",
    "PluginConflictError",
    "PluginContext",
    "PluginError",
    "PluginLayer",
    "PluginManifest",
    "RegisteredMiddleware",
    "RegisteredSOPStep",
    "Registration",
    "StalePluginContextError",
    "TeardownLedger",
]
