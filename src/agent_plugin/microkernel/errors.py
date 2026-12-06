"""插件微内核异常体系（对齐能力最小权限、世代防悬空与依赖拓扑安全检查）."""

from __future__ import annotations


class PluginError(RuntimeError):
    """插件系统基础异常."""


class CapabilityDeniedError(PluginError):
    """插件尝试调用未在 `plugin.json` 的 `capabilities` 中声明的宿主扩展点时抛出."""


class StalePluginContextError(PluginError):
    """已被热卸载或世代替换的旧 `PluginContext` 句柄尝试继续向宿主注册资源时抛出."""


class PluginConflictError(PluginError):
    """两个插件在严格冲突策略（`conflict_policy='error'`）下注册同名工具、专职 Agent 或路由前缀时抛出."""


class DependencyResolutionError(PluginError):
    """插件依赖缺失、存在环路或被下游插件依赖时强行卸载抛出."""
