"""现成仓库 #1 零侵入桥接：`Sun2030/ESPAgent`（商务卡企业服务平台智能客服一期 MVP）.

直接复用 `ESPAgent` 仓库中的核心生产组件，验证「不修改原仓库一行源码」即可在多层次进行合并与组合：
1. L1 工具层：复用 `esp_agent.agents.tools.build_knowledge_toolkit`（`search_standard_qa` + `search_user_manual`）
2. L2 切面层：复用 `ThinkTagCleanMiddleware`（剥离 `<think>` 与计时）与 `BufferedDraftPrecheckMiddleware`（流式缓冲同步预检）
3. L3 编排层：将 `ESPAgent` 政策检索与规则核验能力封装为专职 `esp_policy_expert` 智能体参与 `TeamPipeline` / `SOPEngine`
4. L4 应用层：复用 `esp_agent.main.create_esp_app` 挂载完整 HTTP / SSE 路由（`/agent/chat`、`/agent/chat/stream`、`/health/ready`）
5. L5 协议层：将 `ESPAgent` 核心编排器包装为标准 A2A 1.0 远端服务节点
"""

from __future__ import annotations

import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agentscope.agent import Agent, ContextConfig, InjectionConfig, ReActConfig
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatModelBase
from agentscope.tool import Toolkit
from pydantic import SecretStr

# 自动发现同级工作区中的现成仓库 `Sun2030/ESPAgent/src`
_ESP_REPO_SRC = Path(__file__).resolve().parents[4] / "ESPAgent" / "src"
if _ESP_REPO_SRC.is_dir() and str(_ESP_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_ESP_REPO_SRC))

from esp_agent.agents.middlewares import (
    BufferedDraftPrecheckMiddleware,
    ThinkTagCleanMiddleware,
)
from esp_agent.agents.orchestrator import CustomerServiceOrchestrator
from esp_agent.agents.prompts import ANSWER_DRAFT_SYSTEM_PROMPT
from esp_agent.agents.tools import build_knowledge_toolkit
from esp_agent.api.deps import ServiceContainer
from esp_agent.config import Settings
from esp_agent.domain.enums import (
    ImpressionSurface,
    KnowledgeDomainRoute,
    KnowledgeSourceKind,
    ReplyKind,
    SearchStatus,
    TurnSource,
    TurnState,
    UserRole,
)
from esp_agent.domain.exceptions import (
    OptimisticLockConflictError,
    RequestIdempotencyConflictError,
    SessionPermissionError,
    StaleWorkerTokenError,
)
from esp_agent.domain.schemas import (
    BusinessConditions,
    EvidenceRef,
    PartExtraction,
    RecommendedItem,
    SingleTrackSearchResult,
    TurnIntakeOutcome,
)
from esp_agent.main import create_esp_app
from esp_agent.rag.dual_retriever import DualTrackRetriever
from esp_agent.utils.snowflake import SnowflakeGenerator

from agent_plugin.models.deterministic_react_model import (
    PlannedStep,
    ReplayableReActChatModel,
    ToolCallSpec,
    collect_tool_results,
    extract_all_text,
)


class InMemoryKPlusKnowledgeAdapter:
    """实现 `ESPAgent` 的 `RAGSearchProtocol` 契约，内置真实商务卡双路审核知识切片."""

    def __init__(self) -> None:
        self._std_qa_entries: list[EvidenceRef] = [
            EvidenceRef(
                entry_id="STD-QA-TEMP-LIMIT-001",
                source_kind=KnowledgeSourceKind.STANDARD_QA,
                route_key=KnowledgeDomainRoute.PLATFORM_MANUAL,
                title="员工商务卡临时额度如何申请及何时生效？",
                snippet=(
                    "企业管理员登录商务卡企服平台后，依次进入【卡片管理】->【额度管理】->【临时额度调整】，"
                    "选择对应持卡员工并填写目标临时额度与有效期。提交后须经企业授权复核员审批通过方可实时生效；"
                    "单笔临时调额上限以企业授信可用敞口为准。"
                ),
                standard_answer=(
                    "企业管理员可在商务卡企服平台【卡片管理】->【额度管理】->【临时额度调整】菜单下，"
                    "选择目标员工发起临时额度调整申请。注意：提交申请后须经企业授权复核员审批通过方可实时生效，"
                    "实际可调上限受企业总授信剩余可用敞口约束。"
                ),
                topic="limit_management",
                applicable_conditions=BusinessConditions(
                    user_role=UserRole.AUTHORIZER,
                ),
                score=0.96,
                is_verified=True,
            ),
            EvidenceRef(
                entry_id="STD-QA-BILL-EXPORT-002",
                source_kind=KnowledgeSourceKind.STANDARD_QA,
                route_key=KnowledgeDomainRoute.DATA_SERVICE,
                title="如何导出企业月度商务卡对账单明细？",
                snippet=(
                    "企业管理员或财务经办可在【数据服务】->【对账单中心】选择账期导出月度汇总及持卡人交易明细报表。"
                    "出于数据合规要求，单次导出仅限本企业（cornum）名下脱敏卡号流水。"
                ),
                standard_answer=(
                    "请由企业管理员或财务角色进入【数据服务】->【对账单中心】，按账期下载本企业脱敏交易明细报表。"
                ),
                topic="statement_reconciliation",
                applicable_conditions=BusinessConditions(
                    user_role=UserRole.AUTHORIZER,
                ),
                score=0.94,
                is_verified=True,
            ),
        ]
        self._manual_entries: list[EvidenceRef] = [
            EvidenceRef(
                entry_id="MAN-LIMIT-CH4-01",
                source_kind=KnowledgeSourceKind.USER_MANUAL,
                route_key=KnowledgeDomainRoute.PLATFORM_MANUAL,
                title="企服平台操作手册-额度管理规则",
                snippet=(
                    "1. 临时额度有效期最长不超过 90 天，到期后自动恢复为固定额度。\n"
                    "2. 当持卡人存在逾期未还账单或风险冻结状态时，系统禁止发起临时提额。\n"
                    "3. 临时调额提交后须经复核员审批通过后实时生效。"
                ),
                topic="limit_management",
                applicable_conditions=BusinessConditions(
                    user_role=UserRole.AUTHORIZER,
                ),
                score=0.91,
                is_verified=True,
            ),
            EvidenceRef(
                entry_id="MAN-CARD-FREEZE-02",
                source_kind=KnowledgeSourceKind.USER_MANUAL,
                route_key=KnowledgeDomainRoute.PLATFORM_MANUAL,
                title="企服平台操作手册-异常交易管控与紧急止付",
                snippet=(
                    "发现疑似盗刷或离职员工违规消费时，企业管理员可在【卡片管理】->【状态管控】执行暂停用卡，"
                    "高风险操作需人工二次确认并留存审计工单号。"
                ),
                topic="card_lifecycle",
                applicable_conditions=BusinessConditions(
                    user_role=UserRole.AUTHORIZER,
                ),
                score=0.89,
                is_verified=True,
            ),
        ]

    async def search_single_track(
        self,
        *,
        query: str,
        source_kind: KnowledgeSourceKind,
        route_key: KnowledgeDomainRoute,
        top_k: int | None = None,
    ) -> SingleTrackSearchResult:
        pool = (
            self._std_qa_entries
            if source_kind == KnowledgeSourceKind.STANDARD_QA
            else self._manual_entries
        )
        keywords = ("临额", "临时额度", "额度", "提额", "调额", "账单", "对账", "导出", "止付", "冻结", "审批")
        matched = [
            ev
            for ev in pool
            if any(k in query and (k in ev.title or k in ev.snippet) for k in keywords)
        ]
        if not matched and any(k in query for k in keywords):
            matched = pool[:1]
        limit = top_k or 5
        candidates = matched[:limit]
        return SingleTrackSearchResult(
            source_kind=source_kind,
            route_key=route_key,
            query_used=query,
            status=SearchStatus.HIT if candidates else SearchStatus.NO_HIT,
            candidates=candidates,
        )

    async def close(self) -> None:
        return None


def build_esp_knowledge_toolkit_from_repo(
    rag_adapter: InMemoryKPlusKnowledgeAdapter | None = None,
) -> Toolkit:
    """直接调用 `ESPAgent` 仓库的 `build_knowledge_toolkit` 产出标准 AgentScope 2.0 `Toolkit`."""
    adapter = rag_adapter or InMemoryKPlusKnowledgeAdapter()
    return build_knowledge_toolkit(adapter)  # type: ignore[arg-type]


def build_esp_middlewares_from_repo(
    *,
    user_raw_query: str = "",
    target_object: str = "临时额度",
    evidence_corpus: str = "",
) -> list[MiddlewareBase]:
    """直接复用 `ESPAgent` 仓库中的两个核心 AgentScope 2.0 中间件."""
    return [
        ThinkTagCleanMiddleware(),
        BufferedDraftPrecheckMiddleware(
            user_raw_query=user_raw_query,
            target_object=target_object,
            evidence_corpus=evidence_corpus,
        ),
    ]


def _default_esp_specialist_model() -> ChatModelBase:
    """为 `esp_policy_expert` 提供默认可回放双路检索推理策略."""

    def _planner(messages: list[ Any ], tools: list[dict] | None, tool_choice: Any, idx: int) -> PlannedStep:
        tool_results = collect_tool_results(messages)
        full_text = extract_all_text(messages)
        available = {
            t["function"]["name"]
            for t in (tools or [])
            if isinstance(t, dict) and "function" in t
        }
        # 若上层（如 SOPStep）要求结构化交接输出 GenerateStructuredOutput
        if "GenerateStructuredOutput" in available and tool_results:
            summary = (
                "【政策核验结论】依据标准问答 STD-QA-TEMP-LIMIT-001 与操作手册 MAN-LIMIT-CH4-01："
                "企业管理员可在【卡片管理->额度管理->临时额度调整】发起申请；"
                "审批前提：提交后须经企业授权复核员审批通过方可实时生效；"
                "准入限制：临时额度有效期最长 90 天，且持卡人无逾期或风险冻结状态，单笔上限不超过企业可用授信敞口。"
            )
            return PlannedStep(
                tool_calls=[
                    ToolCallSpec(
                        name="GenerateStructuredOutput",
                        arguments={"handover": summary},
                    )
                ]
            )

        if not tool_results and "search_standard_qa" in available:
            q = "员工商务卡临时额度申请审批与限制条件" if "额度" in full_text or "临额" in full_text else "商务卡对账单导出"
            calls = [ToolCallSpec(name="search_standard_qa", arguments={"query": q})]
            if "search_user_manual" in available:
                calls.append(ToolCallSpec(name="search_user_manual", arguments={"query": q}))
            return PlannedStep(
                thinking="先并行检索 ESPAgent 标准问答库与用户操作手册获取权威依据。",
                tool_calls=calls,
            )

        return PlannedStep(
            text=(
                "<think>已取得双路权威证据，须严格遵循75字紧邻规则输出审批前提</think>"
                "根据商务卡企服平台制度（STD-QA-TEMP-LIMIT-001 / MAN-LIMIT-CH4-01）：\n"
                "1. **操作路径**：企业管理员进入【卡片管理】->【额度管理】->【临时额度调整】提交申请；\n"
                "2. **生效前提**：提交申请后须经企业授权复核员审批通过方可实时生效；\n"
                "3. **风控硬约束**：有效期最长不超过 90 天，持卡员工须无逾期欠款或冻结状态，且不超过企业剩余授信敞口。"
            )
        )

    return ReplayableReActChatModel(model_name="esp-policy-qwen3", planner=_planner, stream=True)


def build_esp_policy_specialist_agent(
    *,
    model: ChatModelBase | None = None,
    middlewares: list[MiddlewareBase] | None = None,
    rag_adapter: InMemoryKPlusKnowledgeAdapter | None = None,
    name: str = "esp_policy_expert",
) -> Agent:
    """将 `ESPAgent` 的知识工具集、系统提示词与双中间件组装为标准专职 Agent."""
    adapter = rag_adapter or InMemoryKPlusKnowledgeAdapter()
    toolkit = build_esp_knowledge_toolkit_from_repo(adapter)
    return Agent(
        name=name,
        system_prompt=ANSWER_DRAFT_SYSTEM_PROMPT,
        model=model or _default_esp_specialist_model(),
        toolkit=toolkit,
        middlewares=list(middlewares or []) + list(build_esp_middlewares_from_repo(
            user_raw_query="员工临时额度申请规则",
            target_object="临时额度",
            evidence_corpus="提交申请后须经企业授权复核员审批通过方可实时生效；最长不超过90天。",
        )),
        context_config=ContextConfig(trigger_ratio=0.8, reserve_ratio=0.15, context_buffer_ratio=0.2),
        react_config=ReActConfig(max_iters=4),
        injection_config=InjectionConfig(inject_runtime_state=False),
    )


# ==============================================================================
# 供 L4 应用网关合并与 L5 A2A 远端化复用的轻量内存契约仓储（对齐 ESPAgent 事务接口）
# ==============================================================================
@dataclass
class _Row:
    def __init__(self, **kw: Any) -> None:
        for k, v in kw.items():
            setattr(self, k, v)


class _InMemESPStore:
    def __init__(self) -> None:
        self.id_gen = SnowflakeGenerator(datacenter_id=2, worker_id=2)
        self.sessions: dict[str, _Row] = {}
        self.messages: dict[int, _Row] = {}
        self.issues: dict[int, _Row] = {}
        self.turns: dict[int, _Row] = {}
        self.parts: dict[int, _Row] = {}
        self.searches: list[_Row] = []
        self.impressions: list[_Row] = []

    @staticmethod
    def now() -> datetime:
        return datetime.now(UTC).replace(tzinfo=None)


class _LiteDB:
    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None


class _LiteTurnRepo:
    def __init__(self, st: _InMemESPStore) -> None:
        self._st = st

    async def accept_turn(
        self,
        *,
        user_id: str,
        cornum: str,
        session_key: str | None,
        client_request_id: str,
        request_hash: str,
        query: str,
        source: TurnSource,
        impression_id: int | None,
        user_role: UserRole,
        strategy_id: str = "v1_default",
    ) -> TurnIntakeOutcome:
        now = self._st.now()
        key = session_key or f"esp_sess_{uuid.uuid4().hex[:10]}"
        sess = self._st.sessions.get(key)
        if sess is None:
            sess = _Row(
                id=self._st.id_gen.next_id(),
                session_key=key,
                user_id=user_id,
                cornum=cornum,
                user_role=user_role.value,
                status="active",
                created_at=now,
                updated_at=now,
            )
            self._st.sessions[key] = sess
        elif sess.user_id != user_id:
            raise SessionPermissionError("当前账号无权访问目标会话")

        existing = next(
            (
                t
                for t in self._st.turns.values()
                if t.session_id == sess.id and t.client_request_id == client_request_id
            ),
            None,
        )
        if existing is not None:
            if existing.request_hash != request_hash:
                raise RequestIdempotencyConflictError("client_request_id 幂等摘要冲突")
            ans = (
                self._st.messages[existing.reply_message_id].content
                if existing.reply_message_id in self._st.messages
                else None
            )
            return TurnIntakeOutcome(
                session_pk=sess.id,
                session_key=sess.session_key,
                turn=existing,  # type: ignore[arg-type]
                worker_token=None,
                is_replayed=True,
                replayed_answer=ans,
                replayed_issue_ids=[],
                replayed_recommendations=[],
            )

        umsg_id = self._st.id_gen.next_id()
        self._st.messages[umsg_id] = _Row(
            id=umsg_id, session_id=sess.id, role="user", content=query, created_at=now
        )
        token = uuid.uuid4().hex
        turn = _Row(
            id=self._st.id_gen.next_id(),
            session_id=sess.id,
            client_request_id=client_request_id,
            request_hash=request_hash,
            user_message_id=umsg_id,
            reply_message_id=None,
            source=source.value,
            impression_id=impression_id,
            state=TurnState.ACCEPTED.value,
            reply_kind=None,
            strategy_id=strategy_id,
            worker_token=token,
            lease_until=now + timedelta(seconds=90),
            error_code=None,
            created_at=now,
            updated_at=now,
        )
        self._st.turns[turn.id] = turn
        return TurnIntakeOutcome(
            session_pk=sess.id,
            session_key=sess.session_key,
            turn=turn,  # type: ignore[arg-type]
            worker_token=token,
            is_replayed=False,
        )

    @asynccontextmanager
    async def worker_transaction(self, turn_id: int, worker_token: str, published: bool = False):
        turn = self._st.turns.get(turn_id)
        if turn is None or turn.worker_token != worker_token:
            raise StaleWorkerTokenError("worker_token 已失效")
        yield

    async def advance_state(self, *, turn_id: int, worker_token: str, new_state: TurnState) -> None:
        turn = self._st.turns[turn_id]
        if turn.worker_token != worker_token:
            raise StaleWorkerTokenError("worker_token 已失效")
        turn.state = new_state.value

    async def get_recent_dialogue_window(
        self, *, session_pk: int, exclude_message_id: int, max_messages: int = 6
    ) -> list[dict[str, str]]:
        msgs = [
            m
            for m in self._st.messages.values()
            if m.session_id == session_pk and m.id != exclude_message_id
        ]
        return [{"role": m.role, "content": m.content} for m in msgs[-max_messages:]]

    async def publish_turn_atomically(
        self,
        *,
        session_pk: int,
        turn_id: int,
        worker_token: str,
        answer_content: str,
        reply_kind: ReplyKind,
        strategy_id: str,
    ) -> int:
        turn = self._st.turns[turn_id]
        if turn.worker_token != worker_token:
            raise StaleWorkerTokenError("worker_token 已失效")
        rmsg_id = self._st.id_gen.next_id()
        self._st.messages[rmsg_id] = _Row(
            id=rmsg_id,
            session_id=session_pk,
            role="assistant",
            content=answer_content,
            created_at=self._st.now(),
        )
        turn.reply_message_id = rmsg_id
        turn.reply_kind = reply_kind.value
        turn.strategy_id = strategy_id
        turn.state = TurnState.PUBLISHED.value
        return rmsg_id

    async def mark_turn_failed(self, *, turn_id: int, worker_token: str, error_code: str) -> None:
        turn = self._st.turns[turn_id]
        turn.state = TurnState.FAILED.value
        turn.error_code = error_code


class _LiteIssueRepo:
    def __init__(self, st: _InMemESPStore) -> None:
        self._st = st

    async def list_recent_issues(self, *, session_pk: int, limit: int = 5) -> list[_Row]:
        items = [i for i in self._st.issues.values() if i.session_id == session_pk]
        return items[-limit:]

    async def create_issue(
        self,
        *,
        session_pk: int,
        topic: str,
        lifecycle: Any,
        confirmed_context: dict[str, Any] | None = None,
    ) -> _Row:
        row = _Row(
            id=self._st.id_gen.next_id(),
            session_id=session_pk,
            topic=topic,
            lifecycle=lifecycle.value if hasattr(lifecycle, "value") else str(lifecycle),
            context_json=confirmed_context or {},
            rev=1,
            created_at=self._st.now(),
            updated_at=self._st.now(),
        )
        self._st.issues[row.id] = row
        return row

    async def update_issue_with_optimistic_lock(
        self,
        *,
        issue_id: int,
        expected_rev: int,
        lifecycle: Any,
        confirmed_context: dict[str, Any],
        topic: str | None = None,
    ) -> int:
        iss = self._st.issues[issue_id]
        if iss.rev != expected_rev:
            raise OptimisticLockConflictError("乐观锁版本冲突")
        iss.rev += 1
        iss.lifecycle = lifecycle.value if hasattr(lifecycle, "value") else str(lifecycle)
        iss.context_json = confirmed_context
        if topic is not None:
            iss.topic = topic
        iss.updated_at = self._st.now()
        return iss.rev


class _LiteTraceRepo:
    def __init__(self, st: _InMemESPStore) -> None:
        self._st = st

    async def save_parts(
        self,
        *,
        session_pk: int,
        turn_id: int,
        part_issue_pairs: list[tuple[PartExtraction, int]],
        part_count: int,
    ) -> list[_Row]:
        rows: list[_Row] = []
        for part, issue_id in part_issue_pairs:
            r = _Row(
                id=self._st.id_gen.next_id(),
                session_id=session_pk,
                turn_id=turn_id,
                issue_id=issue_id,
                seq=part.seq,
                intent_code=part.intent_code,
                question_text=part.question_text,
                rewrite_text=part.rewrite_text,
                conditions_json={"part_count": part_count},
                result_code="clarify" if part.needs_clarification else "pending",
            )
            self._st.parts[r.id] = r
            rows.append(r)
        return rows

    async def update_part_result_codes(self, part_results: dict[int, str]) -> None:
        for pid, code in part_results.items():
            self._st.parts[pid].result_code = code

    async def save_search_checkpoint(self, part_id: int, decision: Any, first_round: int) -> None:
        self._st.parts[part_id].conditions_json["search_checkpoint"] = decision.model_dump(mode="json")

    async def record_search(self, **kwargs: Any) -> _Row:
        row = _Row(id=self._st.id_gen.next_id(), **kwargs)
        self._st.searches.append(row)
        return row


class _LiteOpsRepo:
    def __init__(self, st: _InMemESPStore) -> None:
        self._st = st

    async def fetch_published_followup_cards(self, *, topics: list[str], limit: int = 10) -> list[_Row]:
        return []

    async def record_impressions(
        self,
        *,
        session_pk: int,
        turn_id: int | None,
        surface: ImpressionSurface,
        request_token: str,
        items: list[tuple[int | None, str, str]],
    ) -> list[RecommendedItem]:
        out: list[RecommendedItem] = []
        for idx, (cid, text, _basis) in enumerate(items, start=1):
            imp_id = self._st.id_gen.next_id()
            out.append(
                RecommendedItem(
                    impression_id=imp_id,
                    card_id=cid,
                    position_no=idx,
                    display_text=text,
                )
            )
        return out


def build_standalone_esp_fastapi_app() -> tuple[Any, CustomerServiceOrchestrator]:
    """构建可直接挂载或独立运行的 `ESPAgent` FastAPI 应用实例与主链路编排器."""
    settings = Settings(
        db_dsn=SecretStr("mysql+asyncmy://esp_user:secret@127.0.0.1:3306/esp_db"),
        llm_base_url="http://127.0.0.1:8001/v1",
        llm_api_key=SecretStr("local-replay-key"),
        rag_host="http://127.0.0.1:8002",
        rag_open_id=SecretStr("local-rag-openid"),
        rag_service_id="esp_mvp",
    )
    store = _InMemESPStore()
    rag_adapter = InMemoryKPlusKnowledgeAdapter()
    dual_retriever = DualTrackRetriever(rag_adapter)  # type: ignore[arg-type]
    turn_repo = _LiteTurnRepo(store)
    issue_repo = _LiteIssueRepo(store)
    trace_repo = _LiteTraceRepo(store)
    ops_repo = _LiteOpsRepo(store)

    orchestrator = CustomerServiceOrchestrator(
        settings=settings,
        agent_factory=None,  # 离线走确定性拆题与直出快通道/规则合成闭环
        dual_retriever=dual_retriever,
        turn_repo=turn_repo,
        issue_repo=issue_repo,
        trace_repo=trace_repo,
        ops_repo=ops_repo,
    )
    app = create_esp_app(settings=settings, init_container_on_startup=False)
    app.state.container = ServiceContainer(
        settings=settings,
        id_gen=store.id_gen,
        db=_LiteDB(),
        rag_client=rag_adapter,
        dual_retriever=dual_retriever,
        model_factory=None,
        agent_factory=None,
        turn_repo=turn_repo,
        issue_repo=issue_repo,
        trace_repo=trace_repo,
        ops_repo=ops_repo,
        orchestrator=orchestrator,
    )
    return app, orchestrator
