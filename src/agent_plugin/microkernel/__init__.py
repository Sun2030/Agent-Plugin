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
from .manifest import CapabilitySpec, PluginCapability, PluginLayer, PluginManifest
from .providers import Binding, Principal, RemoteEndpoint

__all__ = [
    "AgentPluginHost",
    "Binding",
    "CapabilityDeniedError",
    "CapabilitySpec",
    "ConflictPolicy",
    "DependencyResolutionError",
    "LoadedPluginRecord",
    "PluginCapability",
    "PluginConflictError",
    "PluginContext",
    "PluginError",
    "PluginLayer",
    "PluginManifest",
    "Principal",
    "RegisteredMiddleware",
    "RegisteredSOPStep",
    "Registration",
    "RemoteEndpoint",
    "StalePluginContextError",
    "TeardownLedger",
]
