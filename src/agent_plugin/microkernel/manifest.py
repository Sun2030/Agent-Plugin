"""声明式插件清单模型 (`PluginManifest`)，借鉴 `QwenPaw` 插件清单规范并针对 AgentScope 2.0 六层架构扩展."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator
from packaging.version import Version
from pydantic import BaseModel, ConfigDict, Field, model_validator

PluginLayer = Literal[
    "L1_capability",
    "L2_middleware",
    "L3_subagent",
    "L4_app_route",
    "L5_protocol",
    "hybrid",
]

PluginCapability = Literal[
    "providers",
    "tools",
    "tool_groups",
    "skills",
    "mcps",
    "middlewares",
    "subagents",
    "sop_steps",
    "http_routes",
]


class CapabilitySpec(BaseModel):
    """Portable JSON request/response contract. Versions are independent of plugin releases."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9_.]{0,62}$")
    version: str
    description: str = Field(min_length=1)
    factory: str | None = Field(pattern=r"^[a-zA-Z_]\w*:[a-zA-Z_]\w*$")
    permission: str = Field(min_length=1)
    effect: Literal["read", "write"]
    timeout_seconds: float = Field(default=15, gt=0, allow_inf_nan=False)
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]

    @model_validator(mode="after")
    def validate_contract(self):
        Version(self.version)
        for schema in (self.input_schema, self.output_schema):
            Draft202012Validator.check_schema(schema)
            if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
                raise ValueError("能力输入输出需为封闭的 JSON 对象")
        return self


class PluginManifest(BaseModel):
    """`plugin.json` 强类型校验清单."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(
        ..., pattern=r"^[a-z][a-z0-9_]*$", description="全局唯一插件标识（同时作为默认命名空间前缀）"
    )
    name: str = Field(..., min_length=1, description="插件人类可读名称")
    version: str = Field(default="1.0.0", min_length=1, description="语义化版本号")
    layer: PluginLayer = Field(default="hybrid", description="主归属合并层次")
    description: str = Field(default="", description="插件职责说明")
    source_repo: str = Field(default="local", description="能力来源仓库（现成仓库路径/URL 或 self-built）")
    provides: tuple[CapabilitySpec, ...] = ()
    entry: str | None = Field(
        default="entry:register",
        pattern=r"^[a-zA-Z_]\w*(:[a-zA-Z_]\w*)?$",
        description="入口函数路径 `module_name:callable_name`",
    )
    capabilities: tuple[PluginCapability, ...] = Field(
        default_factory=tuple,
        description="最小权限白名单：插件仅允许调用已声明能力的注册接口",
    )
    requires: tuple[str, ...] = Field(
        default_factory=tuple,
        description="前置依赖插件 ID 列表（宿主加载时自动执行拓扑排序）",
    )

    @classmethod
    def from_json_file(cls, path: str | Path) -> PluginManifest:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(raw)
