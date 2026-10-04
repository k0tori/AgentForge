# AgentForge 结构性缺陷清单

> 审查日期：2026-06-28
> 审查范围：全链路代码逐条追踪（API → Plan → Generate → Evaluate → 路由 → 结果返回）+ 设计文档对照
> 缺陷分级：
> - **设计-实现缺口**：设计文档承诺的能力当前不存在
> - **结构性问题**：不影响当前运行但会在特定场景下暴露

---

## 缺陷 1（设计-实现缺口）：多 Sprint 推进机制未实现

**涉及链路：** 链路 3 — Plan 节点（`src/agents/planner.py`）+ 链路 6 — 条件路由（`src/workflow/graph.py:55-92` + `src/workflow/edges.py`）

**设计文档依据：**

设计文档 5.1 节明确允许 Planner 产出多个 Sprint：

> 最大 Sprint 数：5（防止过度拆解）

Planner 实现中也确实限制了 `max_sprints = 5`（`src/agents/planner.py:18`），会截断 LLM 返回的 plan 列表。4.1 节定义的 state 中 `plan: list[Step]` 也是列表结构，暗示多个 Sprint 是预期用途。

**产生原因：**

Graph 的结构是 `plan → generate → evaluate → 条件边`，条件边的三条出路全部是终止或重试当前 Sprint：

- `"end"` → `END`（全部 PASS，任务完成）
- `"generate"` → 回到 `generate`（同一 Sprint 重试）
- `"escalate"` → `escalate` → `END`（超限终止）

不存在从 `evaluate` 回到 `plan` 的边来启动下一个 Sprint。`current_sprint` 在整个代码库中只被赋值为 `1`：

- `src/agents/planner.py:66` → `"current_sprint": 1`
- `src/workflow/graph.py:133` → `"current_sprint": 1`

没有任何代码对 `current_sprint` 做递增操作。Generator 中匹配 sprint goal 的逻辑（`src/agents/generator.py:46-49`）只会在 `step.get("id") == current_sprint` 时命中，而 `current_sprint` 永远是 1，因此 Planner 产出的 Step 2-5 永远不会被执行。

**当前状态：** 设计文档允许最多 5 个 Sprint，但当前实现只支持单 Sprint + 重试。Planner 的多 Sprint 拆解能力是多余的——产出的 Step 2-5 永远不会被执行。Tag 任务的 demo 场景恰好只需要 1 个 Sprint，因此测试全部通过，这个缺口未被暴露。

---

## 缺陷 2（设计-实现缺口）：重复动作检测触发后无强制策略切换机制

**涉及链路：** 链路 4 — Generate 节点的工具调用循环（`src/agents/generator.py:117-125`）

**设计文档依据：**

设计文档 5.5 节 Loop Validation 中明确：

> 重复检测：相同动作哈希出现 ≥3 次 → **强制换策略**

关键词是"强制"——不是建议，不是提示，是强制。

**产生原因：**

`src/agents/generator.py:117-125` 中，当 `should_force_strategy_change(action_hash)` 返回 True 时：

```python
if self.loop_controller.should_force_strategy_change(action_hash):
    result_str = "BLOCKED: Action repeated too many times. Try a different approach."
    tool_calls_log.append(...)
```

工具不会被执行，返回 `BLOCKED` 文本作为 ToolMessage 给 LLM。但这只是**通知** LLM 换做法，没有任何**强制**机制：

- LLM 收到的只是一句 `Try a different approach`，没有注入替代策略的指令
- LLM 可以继续调用同一个 action → 再次 BLOCKED → 循环消耗迭代预算直到超限
- LLM 可以换一个微小变体（只改一个参数），哈希值就不同了，绕过检测

当前实现是"建议换策略"而非"强制换策略"。检测机制存在且能触发，但触发后的行为不构成强制——LLM 的配合完全取决于它自己对 `BLOCKED` 文本的解读。

**当前状态：** 重复检测逻辑本身正确（SHA256 哈希 + 阈值判断 + 单元测试覆盖），但检测到重复后的"策略切换"只是返回一条文本提示，无强制力。设计文档承诺的"强制换策略"在实现层面是"建议换策略"。

**修复方案（方案 C：触发 Planner 重新规划）：**

核心思路：Generator 重复卡住时，不是让它自己想办法，而是中断当前 Sprint，回退到 Planner 节点让另一个 agent 重新决策。

Graph 结构变更：

```
当前：  plan → generate → evaluate → 条件边(end/generate/escalate) → END
修复后：plan → generate → evaluate → 条件边(end/generate/replan/escalate) → END
                                        ↑                                    │
                                        └──────── replan ◀──────────────────┘
```

具体改动点：

1. **`src/workflow/state.py`** — AgentState 新增 `stuck_action` 字段，记录被阻断的 action 信息（tool_name、args、重复次数），供 Planner 读取

2. **`src/agents/generator.py`** — `should_force_strategy_change` 触发时，不再返回 BLOCKED 文本继续循环，而是设置 `state["stuck_action"]` 并提前返回，将控制权交还 Graph

3. **`src/workflow/edges.py`** — `route_after_evaluate()` 新增第四条路由：当 `state.get("stuck_action")` 存在且仍有重试预算时，路由到 `"replan"` 而非 `"generate"`

4. **`src/agents/planner.py`** — 新增 `replan()` 方法（或复用 `execute()` 并检测 `stuck_action` 字段）。Planner 收到的上下文包含原始 request + 当前 plan + Generator 卡住的 action 信息，产出修订后的策略

5. **`src/workflow/graph.py`** — 新增 `"replan"` 节点，连接 `replan → generate` 边，构建完整的循环

设计原则对齐：
- 符合 1.3 节棘轮原则——发现 Generator 的错误模式后，工程化为 Planner 的介入机制，而非口头提醒
- 符合 1.4 节 Generator-Evaluator 分离——策略决策由 Planner 而非 Generator 自己做出
- Planner 的 `max_sprints = 5` 限制天然约束了 replan 次数，防止 Planner 本身陷入循环

---

## 缺陷 3（结构性）：LoopController 状态累积

**涉及链路：** 链路 4 — Generate 节点（`src/agents/generator.py:31-33` + `src/harness/loop/controller.py`）

**产生原因：**

`GeneratorAgent` 在 `__init__` 时创建 `self.loop_controller = LoopController()`，该实例持有 `_action_counts`（重复动作计数）、`_start_time`（超时起始时间）、`seen_actions`（已执行动作集合）等可变状态。`LoopController` 的生命周期绑定在 `GeneratorAgent` 实例上，而非单次 `execute()` 调用上。

当前 `build_graph()` 在 `src/workflow/graph.py:62` 创建一个全局 `generator` 实例，所有 Sprint 共用。如果未来引入多 Sprint 支持（设计文档 5.1 节允许最多 5 个 Sprint），同一个 `GeneratorAgent.execute()` 会被多次调用，前一个 Sprint 遗留的 `_action_counts` 和 `_start_time` 会影响下一个 Sprint 的循环控制判断。

**当前状态：** 单 Sprint 场景下不触发，测试全部通过。

---

## 缺陷 4（结构性）：RepeatDetector 与 LoopController 功能重复

**涉及链路：** 链路 4 — Generate 节点的重复检测逻辑（`src/agents/generator.py:117-119`）

**产生原因：**

`src/harness/loop/repeat_detector.py` 定义了完整的 `RepeatDetector` 类（含 `record()`、`is_repeated()`、`get_count()`、`reset()` 四个方法），而 `LoopController`（`src/harness/loop/controller.py:55-68`）内部独立实现了完全相同的功能（`_action_counts` 字典 + `should_force_strategy_change()` + `record_action()`）。两者的哈希算法一致（SHA256 取前 16 位），逻辑等价。

`RepeatDetector` 从未被任何模块 import——`GeneratorAgent` 直接使用 `LoopController` 内置的重复检测。两套实现并行存在于同一包（`src/harness/loop/`）中。

**当前状态：** `RepeatDetector` 是死代码，不影响运行。`LoopController` 的内置实现覆盖了全部功能。

---

## 缺陷 5（结构性）：TraceCollector 未接入生产链路

**涉及链路：** 链路 4 — Generate 节点的 trace 记录（`src/agents/generator.py:96-101, 125-158`）+ 链路 8 — 结果返回（`src/api/routes/tasks.py:99`）

**产生原因：**

`src/harness/observability/trace.py` 定义了 `TraceCollector`（含 `TraceStep` dataclass、`add_step()`、`finalize()`、`to_dict()` 方法），提供了结构化的 trace 采集 API。但 Generator 在工具调用循环中直接将 trace 写入 `state["execution_trace"]` 为原始 `list[dict]`：

```python
tool_calls_log.append({
    "tool_name": tool_name,
    "args": tool_args,
    "result": result_str,
    "timestamp": time.time(),
})
```

两条路径产出的数据结构不同：`TraceCollector` 使用 `TraceStep` dataclass（含 `agent`、`sprint`、`duration_ms`、`tokens_used` 等字段），而实际写入 state 的是无 schema 约束的 dict（只含 `tool_name`、`args`、`result`、`timestamp`）。

结果返回层（`tasks.py:99`）只取 `len(execution_trace)` 作为摘要，不依赖任何一方的结构。

**当前状态：** `TraceCollector` 未被实例化，不影响运行。trace 数据以 raw dict 形式存在于 state 中。

---

## 缺陷 6（结构性）：RAG 工具注册但未被任何 Agent 调用

**涉及链路：** 链路 3 — Plan 节点（`src/agents/planner.py`）+ 链路 4 — Generate 节点（`src/agents/generator.py`）

**产生原因：**

`src/tools/retrieval_ops.py` 中注册了 `retrieval_search` 工具，RAG 管线（chunking → embedding → pgvector 索引 → 语义搜索）在 `src/retrieval/` 中完整实现，`src/main.py:53-58` 的 lifespan 中启动时自动索引 toy-repo。

但 Planner 的 prompt（`src/agents/prompts/planner.py`）不包含 `retrieval_search` 工具描述，Planner 本身也不进入工具调用循环（单次 LLM 调用）。Generator 的 prompt（`src/agents/prompts/generator.py:19-24`）列举了 6 个可用工具，`retrieval_search` 不在其中：

```
## Available Tools
- read_file(path)
- list_directory(path)
- search_code(path, pattern)
- write_file(path, content)
- run_tests(path)
- run_lint(path)
```

LLM 只能调用 prompt 中描述的工具，因此 `retrieval_search` 在实际 PGE 流程中永远不会被触发。

**当前状态：** RAG 基础设施完整可用但从未被调用。Planner 依赖 `ProgressiveDisclosure`（目录树摘要），Generator 直接用 `read_file` 读取文件内容。

---

## 缺陷 7（结构性）：run_tests / run_lint 的 readOnlyHint 标注不准确

**涉及链路：** 链路 4 — Generate 节点的安全注解检查（`src/agents/generator.py:126`）+ 链路 5 — Evaluate 节点的 sensor 执行（`src/agents/evaluator.py:131-132`）

**产生原因：**

`src/tools/test_ops.py:97-109` 中，`run_tests` 和 `run_lint` 的注解为：

```python
annotations={"readOnlyHint": False, "destructiveHint": False, ...}
```

这两个工具的实际行为是只读的——`run_tests` 执行 `pytest`（不修改文件），`run_lint` 执行 `ruff check`（不修改文件）。`readOnlyHint: False` 表示"这个工具可能修改文件"，与实际语义不符。

当前安全链路中，`pre_write_hook` 只在 `tool_name == "write_file"` 时触发（`generator.py:126`），`run_tests`/`run_lint` 的 `readOnlyHint` 值不参与任何运行时决策。`rule_of_two.py` 中的 `validate_tool_set()` 会检查 `openWorldHint=true AND readOnlyHint=false` 的组合，但该函数未在生产路径中调用（见缺陷 8）。

**当前状态：** 标注不准确但不影响运行时行为。

---

## 缺陷 8（结构性）：Rule of Two 检查未接入生产链路

**涉及链路：** 链路 4 — Generate 节点的工具选择阶段

**产生原因：**

`src/harness/safety/rule_of_two.py` 实现了 `validate_tool_set()` 函数，用于检测工具集是否违反 Rule of Two 约束（`openWorldHint=true AND readOnlyHint=false` 的工具被标记为违规）。该函数还包含启发式的网络能力名称检测（`send_`、`call_`、`fetch_`、`http`、`request` 等前缀）。

但 `validate_tool_set()` 从未被任何生产代码调用。`ToolRegistry` 的 `register()` 方法不调用它，`build_graph()` 不调用它，`GeneratorAgent.execute()` 也不调用它。工具注册是纯粹的声明式操作，注册时不做任何校验。

Rule of Two 的**运行时防护**由 `pre_write_hook` 承担（拦截工作区外写入），但 Rule of Two 的**设计意图**是在工具注册阶段就排除违规工具，而非运行时拦截。当前实现是"事后拦截"而非"事前排除"。

**当前状态：** 工具集本身不包含违规工具（无 openWorld+非readOnly 组合），因此即使接入检查也不会产生拦截。函数作为安全基础设施存在但未生效。
