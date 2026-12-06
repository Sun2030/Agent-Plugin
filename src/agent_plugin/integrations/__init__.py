"""现成开源/内部 AgentScope 2.0 仓库桥接层 (`Sun2030/ESPAgent` + `acgs-ai/agentscope-acgs`)."""

from .acgs_repo_bridge import (
    build_enterprise_acgs_constitution,
    build_enterprise_acgs_middleware,
)
from .esp_repo_bridge import (
    InMemoryKPlusKnowledgeAdapter,
    build_esp_knowledge_toolkit_from_repo,
    build_esp_middlewares_from_repo,
    build_esp_policy_specialist_agent,
    build_standalone_esp_fastapi_app,
)

__all__ = [
    "InMemoryKPlusKnowledgeAdapter",
    "build_enterprise_acgs_constitution",
    "build_enterprise_acgs_middleware",
    "build_esp_knowledge_toolkit_from_repo",
    "build_esp_middlewares_from_repo",
    "build_esp_policy_specialist_agent",
    "build_standalone_esp_fastapi_app",
]
