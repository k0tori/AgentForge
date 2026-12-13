# AgentForge 结构性缺陷清单

> 审查日期：2026-06-28
> 审查范围：全链路代码逐条追踪（API → Plan → Generate → Evaluate → 路由 → 结果返回）+ 设计文档对照
> 缺陷分级：
> - **设计-实现缺口**：设计文档承诺的能力当前不存在
> - **结构性问题**：不影响当前运行但会在特定场景下暴露
>
> **复核日期：2026-12-13**。下文条目原文为 2026-06-28 的记录，只作历史保留；
> 每条末尾的「复核结论（2026-12-13）」才是当前现状，引用代码位置与测试。

## 复核结论汇总（2026-12-13）

8 条全部已修复，其中缺陷 2 的强制信号与原方案不同、缺陷 7 的原判断被实测部分纠正，
逐条说明见各条末尾。

| # | 缺陷 | 结论 |
|---|---|---|
| 1 | 多 Sprint 推进未实现 | 已修复 |
| 2 | 重复动作无强制策略切换 | 已修复（零产出停滞触发强制 replan，与原设想的重复动作信号不同） |
| 3 | LoopController 状态跨尝试累积 | 已修复 |
| 4 | RepeatDetector 与 LoopController 重复 | 已修复（死代码已删除） |
| 5 | TraceCollector 未接入生产链路 | 已修复 |
| 6 | RAG 工具注册但从未被调用 | 已修复（Generator 侧） |
| 7 | run_tests/run_lint 的 readOnlyHint 不准 | 已修复（含纠正：run_tests 实测会写缓存，保持 False 是对的） |
| 8 | Rule of Two 检查未接入注册链路 | 已修复 |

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

**复核结论（2026-12-13）：已修复。** 条件边新增 `next_sprint` 路由：当前 Sprint 全部 PASS 且传感器通过、后面还有 Sprint 时回到 `generate` 执行下一 Sprint（`src/workflow/edges.py` 第 52-58 行路由、第 70-127 行 `handle_next_sprint` 递增 `current_sprint` 并装载下一 Sprint 的 criteria）；图上 `next_sprint -> generate` 边在 `src/workflow/graph.py` 第 351-353 行。Planner 仍限 5 个 Sprint（`src/agents/planner.py` 第 107 行）并写 `total_sprints`（第 151 行）。测试：`tests/unit/test_edges.py` 的 `test_passing_sprint_advances_when_later_criteria_exist`、`test_handle_next_sprint_advances_and_loads_next_criteria`，`tests/unit/test_planner_contract.py` 的 `test_each_sprint_keeps_its_own_criteria`。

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

**复核结论（2026-12-13）：已修复，机理与上文方案 C 同构但强制信号不同。** 没有新增 `stuck_action` 字段；强制信号是"这次尝试零文件写入"（`generator_stuck`）加连续 BLOCKED 提前停环：重复动作仍在调用层被 BLOCKED 并返回可执行的三选一消息（`src/agents/generator.py` 第 191-193 行、第 297-313 行），连续 3 次无进展即停环（`src/harness/loop/controller.py` 第 157-164 行 `is_stuck`，Generator 第 255-267 行停环）；尝试结束时以 `writes_completed == 0` 置 `generator_stuck`（Generator 第 272-293 行）。路由在 replan 预算内走 `replan`（`src/workflow/edges.py` 第 60-62 行，预算 `MAX_REPLANS` 默认 1），`handle_replan` 先把 codebase 回滚到任务起点再把控制权交回 Planner（`src/workflow/edges.py` 第 130-170 行；`src/workflow/graph.py` 第 343-345 行 `replan -> plan`）。注意一个有意例外：`write_file` 永不被重复检测 BLOCKED（`src/harness/loop/controller.py` 第 17-23 行），因为拦住写入必然零产出。测试：`tests/unit/test_edges.py` 的 `test_stuck_generator_routes_to_replan` 系列（第 142-245 行），`tests/unit/test_generator_stall.py` 的 `test_read_only_loop_stops_early_and_reports_stuck`、`test_repeated_identical_write_is_not_blocked`。

---

## 缺陷 3（结构性）：LoopController 状态累积

**涉及链路：** 链路 4 — Generate 节点（`src/agents/generator.py:31-33` + `src/harness/loop/controller.py`）

**产生原因：**

`GeneratorAgent` 在 `__init__` 时创建 `self.loop_controller = LoopController()`，该实例持有 `_action_counts`（重复动作计数）、`_start_time`（超时起始时间）、`seen_actions`（已执行动作集合）等可变状态。`LoopController` 的生命周期绑定在 `GeneratorAgent` 实例上，而非单次 `execute()` 调用上。

当前 `build_graph()` 在 `src/workflow/graph.py:62` 创建一个全局 `generator` 实例，所有 Sprint 共用。如果未来引入多 Sprint 支持（设计文档 5.1 节允许最多 5 个 Sprint），同一个 `GeneratorAgent.execute()` 会被多次调用，前一个 Sprint 遗留的 `_action_counts` 和 `_start_time` 会影响下一个 Sprint 的循环控制判断。

**当前状态：** 单 Sprint 场景下不触发，测试全部通过。

**复核结论（2026-12-13）：已修复。** `LoopController.reset_for_new_loop` 清空重复计数、连续 BLOCKED 计数、写入计数、超时时钟与 token 基线（`src/harness/loop/controller.py` 第 42-61 行，docstring 里点名了本缺陷），Generator 在每次尝试开始时调用它（`src/agents/generator.py` 第 137-140 行）。Agent 实例仍长寿复用，但状态生命周期已改绑"每次尝试"。测试：`tests/unit/test_loop_controller.py` 的 `test_reset_for_new_loop_clears_repeat_counts`、`test_reset_for_new_loop_rebases_timeout_clock`。

---

## 缺陷 4（结构性）：RepeatDetector 与 LoopController 功能重复

**涉及链路：** 链路 4 — Generate 节点的重复检测逻辑（`src/agents/generator.py:117-119`）

**产生原因：**

`src/harness/loop/repeat_detector.py` 定义了完整的 `RepeatDetector` 类（含 `record()`、`is_repeated()`、`get_count()`、`reset()` 四个方法），而 `LoopController`（`src/harness/loop/controller.py:55-68`）内部独立实现了完全相同的功能（`_action_counts` 字典 + `should_force_strategy_change()` + `record_action()`）。两者的哈希算法一致（SHA256 取前 16 位），逻辑等价。

`RepeatDetector` 从未被任何模块 import——`GeneratorAgent` 直接使用 `LoopController` 内置的重复检测。两套实现并行存在于同一包（`src/harness/loop/`）中。

**当前状态：** `RepeatDetector` 是死代码，不影响运行。`LoopController` 的内置实现覆盖了全部功能。

**复核结论（2026-12-13）：已修复（删除死代码）。** `repeat_detector.py` 已不存在，`src/harness/loop/` 下只剩 `controller.py` 一个实现文件（重复检测即其中的哈希计数，`src/harness/loop/controller.py` 第 112-133 行）；`src/` 内 `RepeatDetector` 零引用。删除记录见 `docs/ratchet-log.md` 的 2026-10-05 条目。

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

**复核结论（2026-12-13）：已修复。** `run_task` 为每次运行创建 `TraceCollector` 并由节点包装器把 plan/generate/evaluate 的结构化步骤写进去（`src/workflow/graph.py` 第 468-469 行创建、第 141-191 行 `_append_trace_step` 从 Generator 的 raw 日志增量取本次工具调用、第 194 行起 `_traced` 包装每个节点）；运行结束时 finalize 并产出 `structured_trace`（第 540-549 行），持久化层把它（而非 raw 日志）写入 `traces` 表（`src/storage/persistence.py` 第 289-301 行），回放端点读的也是它。raw `execution_trace` 仍作为 Generator 自己的累计日志存在，这是设计而非残留：结构化 trace 由它派生，但落库与回放只认结构化版本。测试：`tests/unit/test_trace_wiring.py` 全文件（如 `test_generate_step_captures_only_this_attempts_calls`、`test_the_trace_cannot_reach_the_evaluator`）。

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

**复核结论（2026-12-13）：已修复（Generator 侧）。** Generator 的工具清单里已列 `retrieval_search`（`src/agents/prompts/generator.py` 第 38 行），且每次 LLM 调用传入的是 registry 里全部已注册工具（`src/agents/generator.py` 第 159 行），`src/workflow/graph.py` 第 19 行显式 import `src/tools/retrieval_ops` 保证它在册。命中还会同时被收集进 `retrieval_contexts` 供持久化侧的 RAGAS 风格指标使用（Generator 第 222-223 行、第 284-288 行）。Planner 仍是单次调用、没有工具循环，这是有意设计（它靠目录树摘要做渐进披露），不算本缺陷的残留；检索存储不可用时任务照常继续并在结果里带 `retrieval_unavailable` 降级标记。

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

**复核结论（2026-12-13）：已修复，且原判断对 `run_tests` 一半是错的。** 注解现在只有一处真源 `src/harness/safety/annotations.py`（工具模块不再自带副本，registry 注册时来这里查）。`run_lint` 改为 `readOnlyHint: True`（第 56-62 行，实测 `ruff check` 不产生文件）；`run_tests` 保持 `False`，因为 2026-10-05 的实测发现 pytest 会往工作区写 `.pytest_cache/` 与 `__pycache__/`（第 45-55 行注释记录了实验），"不修改文件"不成立。测试：`tests/unit/test_tool_safety.py` 的 `test_read_only_annotations_match_measured_behaviour`（第 166 行）就是按实测行为钉住的。

---

## 缺陷 8（结构性）：Rule of Two 检查未接入生产链路

**涉及链路：** 链路 4 — Generate 节点的工具选择阶段

**产生原因：**

`src/harness/safety/rule_of_two.py` 实现了 `validate_tool_set()` 函数，用于检测工具集是否违反 Rule of Two 约束（`openWorldHint=true AND readOnlyHint=false` 的工具被标记为违规）。该函数还包含启发式的网络能力名称检测（`send_`、`call_`、`fetch_`、`http`、`request` 等前缀）。

但 `validate_tool_set()` 从未被任何生产代码调用。`ToolRegistry` 的 `register()` 方法不调用它，`build_graph()` 不调用它，`GeneratorAgent.execute()` 也不调用它。工具注册是纯粹的声明式操作，注册时不做任何校验。

Rule of Two 的**运行时防护**由 `pre_write_hook` 承担（拦截工作区外写入），但 Rule of Two 的**设计意图**是在工具注册阶段就排除违规工具，而非运行时拦截。当前实现是"事后拦截"而非"事前排除"。

**当前状态：** 工具集本身不包含违规工具（无 openWorld+非readOnly 组合），因此即使接入检查也不会产生拦截。函数作为安全基础设施存在但未生效。

**复核结论（2026-12-13）：已修复。** `ToolRegistry.register()` 现在先查单一真源注解表：无登记条目直接拒绝，`validate_tool_set` 报硬违规也拒绝（`src/tools/registry.py` 第 173-184 行），Rule of Two 的职责拆分写在 `src/harness/safety/rule_of_two.py` 第 8-27 行——硬违规（未登记、openWorld 且非 readOnly）拒绝注册，名称启发式只记 warning 不阻断。测试：`tests/unit/test_tool_safety.py` 的 `test_unannotated_tool_cannot_be_registered`、`test_openworld_write_tool_cannot_be_registered`、`test_production_tool_set_satisfies_rule_of_two`；`tests/unit/test_wiring.py` 的 `test_registered_tools_satisfy_rule_of_two`。
