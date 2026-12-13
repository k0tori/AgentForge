# AGENTS.md

> 面向**所有** AI 编码代理(Claude Code / Codex / Cursor / WorkBuddy 等)的项目入口文档。
>
> - `CLAUDE.md` = Claude Code 专用的命令 / 架构速查(工具细节)
> - 本文件 = **工具无关**的心智模型、硬约束与踩坑记录(改代码前先读这份)
> - `AgentForge_项目设计文档_v1.1.md` = "为什么这样设计"的权威依据
>
> 三者有明确分工,请勿在本文件重复抄写 `CLAUDE.md` 已有的命令清单。

---

## 这是什么

AgentForge 是一个 **Harness Engineering** 作品集项目(非生产产品)。它用
**Planner-Generator-Evaluator (PGE)** 三角色架构实现一个"代码助手"Agent。

核心命题只有一句话:**Agent = Model + Harness**。DeepSeek 等 LLM 是可替换的
基础设施,真正的工程价值在于包裹它的约束、验证与可观测系统。

- Demo 任务:参照 `toy-repo/` 里 `Note` 资源的模式,新增 `Tag` 资源 + `Note-Tag` 多对多关联,带完整测试。
- 项目叙事:从 AIFlow 的"RAG 工程"跃迁到"Agent + Harness 工程"。

## 一句话心智模型

```
plan → generate → evaluate → 条件边(end / generate / escalate)
```

LangGraph StateGraph **就是** PGE 循环本身:三个角色是三个节点,PASS/FAIL 是条件边
(`src/workflow/graph.py`)。不是"框架 + 三个 agent"两套机制。

---

## 硬约束(破坏它们,项目前提就崩了)

这些**不是风格偏好,是架构前提**。改动相关代码前,先确认没有绕过:

1. **Fresh-context 隔离** — Evaluator 只能拿到 `code_diff + sprint_contract`。
   - 落地:`src/harness/evaluation/fresh_context.py` 的 `EvalInput`
   - 禁止:把整个 `state` 传给 Evaluator;`execution_trace` 绝不能泄漏进去

2. **Default-FAIL 合同** — `Criterion.status` 初始恒为 `"FAIL"`,必须由 Evaluator 显式翻 `PASS`。
   - 落地:`src/workflow/state.py`;`all_pass` 判定在 `src/workflow/edges.py`

3. **路由只看 Contract 级二元状态** — `route_after_evaluate` 用 `all(status == "PASS")`,
   **不**看 Sprint 级加权 verdict(后者仅用于最终报告展示)。改路由时别引入分数判断。

4. **计算型 Sensor 必须测 sprint workspace,不是原始 codebase** — 这是第二轮外部评审
   揪出的 P0 盲区(自评漏掉了)。`EvaluatorAgent._run_sensors` 用 `state["sprint_workspace"]`,
   缺失时**直接 raise**,禁止回退到 `codebase_path`。落地:`src/agents/evaluator.py`

5. **SprintWorkspace 生命周期** — `seed → 隔离执行 → PASS 才 merge / escalate 则 discard`。
   - 落地:`src/harness/workspace.py` + `graph.py::_route_and_cleanup`

6. **工具集禁止一切外发能力** — 无网络 / 邮件 / 外部 API 工具(Rule of Two:私有代码 +
   不可信检索内容 → 必须排除第三个高风险属性)。新增工具前先看
   `src/harness/safety/annotations.py` 与 `rule_of_two.py`。

7. **工具必须显式 import 才会注册** — `graph.py` 顶部显式 `import src.tools.*`,
   否则 `registry` 为空、LLM 拿不到工具 schema。新增工具模块记得同步导入。

---

## 已知坑 / 棘轮记录(改之前先看)

- **Retry 保留代码**:`SprintWorkspace.create(force_reseed=...)` 仅在首次
  (`retry_count == 0`)重新 seed;retry 时必须保留上轮代码做定点修复,否则每次从零重写。
- **`eval_feedback` 要带 PASS 条目**:告诉 Generator "哪些已通过、别破坏",
  否则它会把手头对的部分也一起改坏。
- **相对路径先映射**:`GeneratorAgent._resolve_tool_paths` 把相对路径拼到 sprint workspace,
  否则 `pre_write_hook` 会因"越界"拒绝写入。
- **Token 预算按 delta 计**:`LoopController.reset_token_baseline` 在每个 loop 前重置基线,
  预算衡量的是**本次 loop** 的消耗,不是跨 agent 的累计值。
- **`LLMClient` 是共享单例**:`build_graph()` 创建一个 client 传给三个 agent,
  涉及计费 / 预算时注意跨角色污染。
- **`write_file` 语义合并**:一个工具同时承担"新建 + 覆盖",标注为
  `destructive=true, idempotent=true`。
- **sqlmodel 多对多:两个条件缺一不可**(2026-10-04 实测,详见 `toy-repo/CONVENTIONS.md` 第 8 节):
  ① 链接表必须是 `SQLModel(table=True)` 类,不能是 Core `Table`;
  ② 声明了 `Relationship` 的模型模块**不能**用 `from __future__ import annotations`。
  违反任一条,mapper 配置就会失败,而 mapper 配置是**全局**的 ——
  **整套测试一起红**,很容易被误判成"环境坏了"。可执行检查:
  `tests/unit/test_toy_repo_conventions.py`。
- **测这类问题时必须强制调 `configure_mappers()`**:只 `import` 不报错,
  mapper 配置是惰性的。仅凭"导入成功"会得出错误结论(我为此做错了两次实验)。
- **`LoopController` 状态必须按"每次尝试"重置**(`reset_for_new_loop`)。
  挂在 agent 实例上会让重复计数跨 retry 累积,最终把 Generator 要读的文件也永久 BLOCKED。
- **`sprint_contract` 只描述"当前 Sprint"**,不是全局合同。Planner 若把后续 Sprint 的
  要求写进当前 Sprint,那条标准永远不可能满足。每个 Sprint 的验收标准挂在 `plan[i].criteria`。
- **replan 会回滚 codebase 到任务起点**(`SprintWorkspace.restore_origin`)。
  前序 Sprint 已 merge 的成果会被撤销 —— 这是有意的:只有 codebase 真的干净,
  "从 Sprint 1 重来"才成立。`codebase_rolled_back` 字段可查。

---

## 文档地图

| 文件 | 内容 |
|---|---|
| `CLAUDE.md` | 命令、8 层架构、配置项、测试与 Ruff 约定(速查) |
| `AgentForge_项目设计文档_v1.1.md` | 完整设计动机、范围边界、Anti-scope(权威) |
| `README.md` | 项目叙事 + 两轮评审/修复的故事 |
| `docs/external-review-2026-06-26.md` | 那个"Evaluator 测错路径"的 P0 盲区 |
| `docs/fix-*.md` / `docs/validation-*.md` | 修复详情与验证报告 |
| `docs/structural-defects.md` | 结构性缺陷记录 |
| `toy-repo/CONVENTIONS.md` | Evaluator 强制执行的编码规范(Guide 层) |

## 当前状态

- 测试:`659 passed, 13 skipped`(无 xfailed,2026-12-13);无 Key 时跑
  `pytest -m "not integration"`。真实模型 smoke 默认 skip,见 `docs/real-model-smoke.md`。
- 已知遗留:无 xfail 遗留。`AgentState` 保持 TypedDict(LangGraph 通道合并要求),
  运行时验证由 `src/workflow/state.py` 的 `validate_agent_state` 在节点边界强制执行(M20);
  设计文档第 10 节的其余未来方向(auto-compaction 等)未排期。
- **demo 已跑通(2026-10-04)**:PGE 循环在干净的 pre-Tag 基线上跑完整个任务,
  `final_verdict = PASS`(Sprint 4/4,无重试),产物含完整的 Note-Tag 多对多关联,
  独立验证 `45 passed`。完整记录见 `docs/validation/demo-passed.md`。
- ⚠️ **`final_verdict` 两个方向都不可单独采信**:出现过"PASS 但代码跑不起来",
  也出现过"FAIL 但产物可用"。结论必须来自**独立跑一次产物测试**。

## 常用命令(详见 CLAUDE.md)

```bash
pytest -m "not integration"      # 不需要真实 API
ruff check .                     # py311, line-length=120
uvicorn src.main:app --reload    # 启动 API
docker-compose up -d postgres redis
```
