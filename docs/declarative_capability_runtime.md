# 让 Agent 按需使用插件能力：以同一笔试算替换三个执行后端

本分支从 [main 的重写稿](agentscope2_multi_layer_composition_and_plugin_architecture_gpt_rewritten.md)继续。原稿关于 L6 的观察对应旧实现。本轮直接改造 [AgentPluginHost](../src/agent_plugin/microkernel/host.py)，保留原有五个插件并新增三种接入样例。

## 先看结果

一次试算的输入固定为原额度 20,000 元、目标 50,000 元、可用授信池 190,000 元、期限 30 天。调用方只需要 `finance.review`，不必获得工单工具、全部制度知识或另一套框架的记忆对象。

| 路径 | 如何确认真正执行了目标实现 | 结果 |
| --- | --- | --- |
| [Python 规则](../examples/providers/python_rules/review.py) | 直接调用异步处理器，100 个请求使用不同期限 | 1–90 天内的 90 笔符合样例条件 |
| [LangChain Agent](../examples/providers/langchain_review/review.py) | AgentScope 发起工具调用，LangChain 的 create_agent 在 LangGraph 上执行，校验存在 check_limit 的 ToolMessage | 正常、91 天、额度不足和目标低于原额度四例均与 Python 结果一致 |
| [独立进程 HTTP](../tests/test_remote_provider.py) | 启动另一个 Python 进程，核对服务 PID 与父进程不同，经回环 TCP 请求同一个 LangChain 实现 | 余额恰为 30,000 时准入，少 1 元即拒绝。宿主禁用本地插件代码，卸载后原绑定失效 |

[可重复的运行记录](evidence/capability_runtime.json)显示，前两种实现都返回新增敞口 30,000、符合试算条件、仍需复核。各自并发 4 次，工厂各启动 1 次。只列目录和绑定时启动次数为 0，同插件未使用的 `finance.explain` 始终是 0。这个计数衡量处理器初始化，未测冷启动延迟、Token 或模型选型质量。

这是两个实现、三条路径。LangChain 和 AgentScope 都用离线脚本决定何时调用工具，无需模型密钥。独立进程实验验证的是普通 HTTP 请求响应，L5 原有 A2A 测试仍是进程内 ASGI 测试。这里的准入规则为教学样例，不执行授信变更。

## 运行

从仓库根目录开始。最小实验只需要当前仓库和安装依赖的网络，运行时不调用外部模型。回环实验要能启动子进程并监听本地临时端口。

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e '.[dev,foreign]' 'agentscope==2.0.12'
python experiments/run_capability_runtime.py
python -m unittest discover -s tests -p 'test_capability_runtime.py' -v
python -m unittest discover -s tests -p 'test_remote_provider.py' -v
```

完整回归还要安装同级的 [ESPAgent](https://github.com/Sun2030/ESPAgent/tree/67e49093fd98c8894951050b881c7cf91727e279) 及其依赖。仓库准备方法见重写稿末节。

```bash
uv pip install -e ../ESPAgent 'agentscope==2.0.12'
export OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false
python -m unittest discover -s tests -v
```

本轮使用 Python 3.12.14、AgentScope 2.0.12、LangChain 1.6.0、LangGraph 1.3.3、jsonschema 4.26.0。完整回归共 23 项，其中 7 项为原套件。仅使用本地 Python 规则的项目可以省略 foreign 扩展。没有安装它时，涉及 LangChain 的两个测试跳过，双实现对照脚本需要该扩展。

## 从请求到能力的四次选择

```mermaid
sequenceDiagram
    participant App as 应用
    participant Host as 宿主
    participant Agent as AgentScope
    participant P as Python 或外部 Agent
    App->>Host: resolve(能力 ID、版本、调用身份、可选指定实现)
    Host->>Host: 读清单，选唯一实现，激活其依赖
    Host-->>App: 固定调用身份与插件世代的 Binding
    App->>Agent: 仅提供选定的工具描述
    Agent->>Host: finance_review(业务参数)
    Host->>Host: 检查世代、参数与执行权限
    Host->>P: 首次调用启动处理器，传入业务参数与可信身份
    P-->>Host: JSON 结果
    Host-->>Agent: 校验结果后返回
```

以下代码与仓库样例配套。即使没有安装 LangChain，也可以选择 Python 实现。

```python
import asyncio
from agent_plugin.microkernel import AgentPluginHost, Principal

async def example():
    host = AgentPluginHost(allowed_plugins=frozenset({"python_rules"}))
    caller = Principal("demo", frozenset({"finance.read"}))
    review = await host.resolve(
        "examples/providers", "finance.review", caller, version=">=1,<2"
    )
    try:
        print(await review.invoke({"fixed": 20000, "target": 50000, "pool": 190000, "days": 30}))
        toolkit = host.build_toolkit(bindings=(review,), include_registered=False)
        print([t.name for t in toolkit.tool_groups[0].tools])  # ['finance_review']
    finally:
        await host.unload_plugin("python_rules")

asyncio.run(example())
```

1. **选择插件**。应用提供可信身份和权限。resolve 只读清单筛选实现，找不到可用项时拒绝，多个匹配时要求显式指定 plugin_id。选择同一清单与目录会复用活跃世代。若已经主动装载插件，使用 catalog 和 bind 即可。
2. **选择暴露范围**。将 bindings 与 include_registered=False 一起传入 build_toolkit 或 build_monolithic_agent，可只暴露所选业务工具。原有的 ToolGroup、Skill 仍可用于同一个会话中改变可见工具。示例由应用确定候选项，真实模型自主选择的准确率尚未评测。
3. **选择初始化时机**。首次装载会读取并编译所选插件的工厂源文件，不执行工厂模块。第一次通过授权的调用才执行模块、进入异步上下文、获取处理器。每个插件世代内，每种能力有独立初始化锁。升级时主动预热候选版本的全部工厂，以便尽早暴露初始化错误。旧式 entry:register 注册入口仍在插件装载时执行。
4. **决定能否执行**。工具参数不能覆盖调用身份。输入和输出按 JSON Schema 校验，顶层对象拒绝额外字段。写能力需要显式配置宿主 authorize 回调并逐次返回 True。读能力也会经过已配置的回调。业务服务仍需独立核验租户、权限、审批凭证与幂等键。超时表示调用方停止等待，不能据此判定远端没有写入。

## 接入自己的 Agent

参考[清单](../examples/providers/langchain_review/plugin.json)和[适配器](../examples/providers/langchain_review/review.py)。创建一个目录，放置 plugin.json 与工厂文件。纯按需插件将 entry 设为 null，在 capabilities 声明 providers。provides 中每个元素定义稳定 ID、能力版本、输入输出、权限、读写性质和工厂，超时默认 15 秒。版本约束采用 Python packaging 的规则。

```python
from contextlib import asynccontextmanager

@asynccontextmanager
async def open_review():
    agent = await create_your_agent()  # 替换为目标框架的初始化函数
    try:
        async def invoke(payload, *, subject):
            answer = await agent.ainvoke(to_framework_request(payload, subject))
            return to_contract_result(answer)
        yield invoke
    finally:
        await agent.aclose()
```

此段是接口模板。把目标框架的消息、工具轨迹和错误转换留在适配器里。工厂可以共享无状态、可重入的执行图。若目标对象持有对话状态，应在每次调用创建会话，或以可信的租户和会话标识分区，不能把用户历史保存在共享处理器中。当前接口只传 subject 与一次性请求，暂不提供跨框架记忆迁移、流式中间事件或暂停任务恢复。

**何时选进程外接入？** 如果依赖无法共存、插件来自其他团队或需要独立运维，可以保留远端服务。参考[仅清单插件](../examples/remote/remote_review/plugin.json)与[独立服务](../examples/providers/langchain_review/server.py)。宿主设置 allow_local_code=False，同时将预先批准的契约和固定 URL 通过 remote_endpoints 绑定到插件 ID 与能力 ID。清单不能指定请求地址。宿主拒绝 Python 入口、显式注册回调、工厂路径以及未获批准的契约。测试用另一个可信清单生成参考契约，避免拿待验证的文件给自己授权。

本地模式只面向受信代码。allowed_plugins 限定可装载的 ID，不校验发行者签名。进程外模式阻止在宿主执行插件的 Python 入口，但没有创建操作系统沙箱。回环样例中的 subject 是普通 JSON 字段。正式服务需要认证、加密传输、资源配额、身份委派与独立的访问控制。

## 升级与撤销时究竟发生什么

| 操作 | 本分支的语义 |
| --- | --- |
| 单插件注册 | 在独立贡献表中准备候选版本。失败则逆序清理候选资源，原版本保留。注册窗口结束后不能用旧上下文追加资源 |
| 同版本契约 | 同能力 ID 与等价版本必须保持输入输出结构、权限和读写性质一致。检查是结构相等，无法判断业务口径是否相同 |
| 存在反向依赖 | 拒绝卸载和替换，force=True 也不绕过。先按依赖逆序停用使用方 |
| 成功切换 | 一个事件循环内，发布新版本并同时停止旧版本接单。旧请求占用期间不会释放资源，新请求可以使用新版本 |
| 处理旧引用 | 已停用的 Binding、注册工具及组合运行时在新的受管入口拒绝调用。HTTP 网关逐次查当前路由，同名重装后可见新实现 |
| 人工确认 | L6 的工单 SOP 保留确认门槛，测试显式回放一次确认。暂停后的恢复属于新调用，旧世代被撤销后须重新核验 |
| 清理失败 | 每项逆序尝试一次，异常合并为 ExceptionGroup，snapshot 显示失败数。成功发布后旧版清理失败不会撤销已发布的新版本 |
| 管理请求取消 | 已启动的清理任务继续等待请求结束。流消费者应关闭迭代器，否则资源可能一直处于 draining |

[生命周期测试](../tests/test_plugin_lifecycle.py)包含故意失败的升级、在途调用、取消卸载等待、三重同名、路由重装、子成员拒绝写入以及失败后继续释放资源。[能力测试](../tests/test_capability_runtime.py)另测参数污染、超时、输出错误、版本歧义和预热失败。

## 迁移与仍需注意的边界

- 主动装载时 only_ids 会补全目录内的依赖。批量装载按单插件发布，不是一笔跨插件事务。新增或替换同 ID 的实现时请显式调用 load_plugin。resolve 不会因源文件变化自动升级。
- 工具冲突支持 error、namespace，取消静默 override。组名、成员名、路由前缀重复会失败。路由前缀使用单段标识符，保留 /plugins。管理 API 默认关闭，enable_admin=True 仅用于隔离实验，未自带认证。
- 成员工厂和 SOP 工厂按组合创建新实例，并接收需要传播的策略链。ACGS 参与成员和步骤的工具检查，ESP 的输出预检留在对应场景。工厂必须显式把策略交给创建的 Agent。已构造实例在需要传播策略时会被拒绝。工具组中的技能与 MCP 客户端改用各自注册接口。
- 宿主构建的组合对象保守地引用构建时所有活跃世代。任一被替换都应重建组合。单独的 Binding 只关联提供方。已经进入实际处理器的调用可结束，长链路后续才发起的旧工具调用会被拒绝。绕过宿主直接保存的原始 Python 函数、第三方对象和外部系统副作用无法强制撤销。
- 运行边界为单进程单事件循环。初始化与注销不能递归请求同一宿主变更，处理中也不能同步等待自己被卸载。异步超时依赖协作式取消，不能抢占同步阻塞。多副本发布、分布式任务持久化、账户级审计和真实模型评测仍待独立实验。
