# AgentForge 实现进度审计（对照设计文档 v1.1）

> 审计日期：2026-10-04
> 审计依据：`AgentForge_项目设计文档_v1.1.md`（第 3/5/6/7/8/12/13 节）+ 全量源码逐模块核对
> 实测基线：`pytest -m "not integration"` → **100 passed, 3 xfailed, 6 deselected**（122s）
> `toy-repo` 自身测试：**25 passed**（含 demo 产出的 `test_tag.py`，9 个）
> `ruff check .`：**39 errors**（18×E501、10×F401、5×I001、其余 UP/F）

---

## 0. 一句话结论

**主链路（PGE 循环）是真的跑通了，而且跑得不错；但设计文档里"最值钱"的三块——可观测性落盘（第 6 节）、验证装置（第 8 节）、Evaluator 校准（5.6 节）——基本是空的。**

当前的完成度画像：**"骨架真实、证据薄弱"**。所有能被单元测试验证的东西都做对了，
所有需要"跑起来才有数据"的东西都还停留在接口层。

---

## 1. 分阶段完成度

| 阶段 | 设计文档章节 | 完成度 | 判断依据 |
|---|---|---|---|
| Phase 1 基础骨架 | 11、14 | **95%** | 配置、FastAPI、工具层、LLM 客户端均真实可用 |
| Phase 2 PGE 核心 | 4、5.1-5.3 | **90%** | 三角色 + StateGraph + 条件路由真实可跑，demo 已产出 Tag 资源 |
| Phase 3 Harness 体系 | 1.8、5.4-5.6、7 | **55%** | rubric/fresh_context/hooks 真实；ragas/calibration/rule_of_two 未接入 |
| Phase 4 RAG + 可观测性 | 1.6、6、13 | **40%** | RAG 管线完整但从未被调用；trace/replay 未落盘 |
| Phase 5 打磨 + 文档 | 8、16 | **60%** | README 叙事扎实；棘轮日志格式、安全演示用例缺失 |

---

## 2. 已扎实落地（可作为展示资本）

| 项 | 落点 | 备注 |
|---|---|---|
| PGE 三角色 + 条件路由 | `workflow/graph.py`、`edges.py` | 路由确实只看 Contract 级二元状态，与 4.1 节修改说明一致 |
| Fresh-context 隔离 | `harness/evaluation/fresh_context.py` | `EvalInput` 只有 `code_diff` + `sprint_contract`，构造式隔离 |
| Default-FAIL 合同 | `workflow/state.py` | `Criterion.status` 默认 `"FAIL"`，Planner 侧还强制重置一次 |
| Sensor 独立重跑 | `agents/evaluator.py:_run_sensors` | 测 `sprint_workspace`，缺失直接 raise（第二轮评审 P0 修复点，已加固） |
| SprintWorkspace 生命周期 | `harness/workspace.py` | seed → 隔离执行 → PASS merge / escalate discard |
| 工具安全 Hook | `harness/safety/hooks.py` | 系统文件 / 密钥文件 / 越界写入三重拦截 |
| 成本追踪 | `harness/observability/cost.py` | 已接入 PGE 主链路（`BaseAgent.record_cost`），按角色拆分 CNY |
| Sprint 级三档 verdict | `harness/evaluation/rubric.py` | `compute_verdict` 真实加权，注释明确"不驱动路由" |
| RAG 管线 | `retrieval/` 全模块 | AST 切分 + 嵌入 + pgvector + 检索，代码完整 |
| Demo 产物 | `toy-repo/src/{models,schemas,services,routers}/tag.py` + `tests/test_tag.py` | 25 个测试全过。**注意：这 5 个文件仍是 git untracked，未归档** |

---

## 3. 缺口清单（按严重度排序）

### 3.1 我新发现的高危缺陷

#### 缺陷 9（设计-实现缺口，**P0**）：PostgreSQL 持久化层是空壳，一张表都没建

**设计文档依据**：第 6 节「StateGraph 每个节点的输入输出、每次工具调用、每次模型调用的 token 用量，
结构化写入 PostgreSQL 的一张 `sprint_runs` 表——这是"可观测性"和"成本控制"两项能力的具体落点，
**不是抽象声称**。」第 12.1 节给出 6 张表的完整 DDL。

**实测结果**：

```
$ grep -rn "SQLModel|__tablename__|mapped_column|Column(" --include="*.py" src
src/storage/database.py:6:from sqlmodel import SQLModel
src/storage/database.py:26:    """Create all tables defined by SQLModel metadata."""
src/storage/database.py:28:        await conn.run_sync(SQLModel.metadata.create_all)
```

**全项目没有任何一个 SQLModel 表模型类。** `init_db()` 执行 `create_all` 实际创建 **0 张表**。
12.1 节的 `tasks` / `sprints` / `contracts` / `evaluations` / `traces` / `agent_eval_scores`
六张表全部不存在。12.3 节规划的 4 种 Redis key 模式也一个都没实现——Redis 目前只被 `health.py`
用来 ping 一下。

**后果**：
- 任务状态只活在内存的 `TaskManager` 里，进程重启即全部丢失
- 「出问题时可以从这张表完整重放一次 Sprint」——没有表，无从重放
- 第 6 节的核心承诺从"具体落点"退化成了它自己反对的"抽象声称"

**为什么之前没被发现**：`health.py` 只做 `SELECT 1`，Green；`init_db()` 不报错；
单元测试用 SQLite/mock 绕过了真实库。**接口层全部正常，只有"表里有没有数据"这一层没人查**——
和第二轮外部评审揪出的"Evaluator 测错路径"是同一类盲区。

---

#### 缺陷 10（结构性，**P1**）：项目自身 lint 门禁不干净

`ruff check .` 39 errors，其中 18 个 E501（超长行）、10 个 F401（未使用导入）、5 个 I001（导入未排序），
17 个可 `--fix` 自动修复。集中在 `tests/integration/mocks/llm_responses.py`（13 个）。

**为什么值得单独列**：Evaluator 的 Sensor 之一就是 `run_lint`。一个以"Harness 严谨性"为核心卖点的项目，
自己的 lint 门禁是红的——这是评审者一眼能看到的破绽，且修复成本极低（一条命令）。

---

### 3.2 `docs/structural-defects.md` 已记录、本次复核仍然存在的缺陷

| 编号 | 缺陷 | 复核状态 | 原文定位 |
|---|---|---|---|
| 1 | 多 Sprint 推进未实现 | **仍存在** | `current_sprint` 在 planner 和 graph 中恒为 1，无递增；Planner 的 Step 2-5 永不执行 |
| 2 | 重复检测触发后无强制力 | **仍存在** | `generator.py:118` 只返回 `BLOCKED` 文本，无机制强制换策略 |
| 3 | LoopController 状态跨 Sprint 累积 | **仍存在** | 实例绑在 `GeneratorAgent` 上，非单次 `execute()` |
| 4 | `RepeatDetector` 死代码 | **仍存在** | grep 确认零引用，功能与 `LoopController` 内置实现重复 |
| 5 | `TraceCollector` 未接入 | **仍存在** | state 里是 raw dict，与 6.1 节设计的 `timeline/agent/duration_ms/tokens_used` 结构不符 |
| 6 | RAG 工具注册但从未被调用 | **仍存在** | `GENERATOR_SYSTEM_PROMPT` 只列 6 个工具，`retrieval_search` 不在其中 |
| 7 | `run_tests/run_lint` 的 `readOnlyHint=False` 不准 | **仍存在** | 两工具实际只读，当前值不参与任何运行时决策 |
| 8 | Rule of Two 未接入注册链路 | **仍存在** | `validate_tool_set()` 零引用；当前是"事后拦截"而非 1.8 节要求的"设计阶段排除" |

---

### 3.3 设计文档承诺但当前为 stub / 空壳的模块

| 模块 | 设计文档位置 | 现状 |
|---|---|---|
| `harness/evaluation/ragas.py` | 1.2、5.3（推理型 Sensor：检索忠实度） | 4 个方法全部 `raise NotImplementedError` |
| `harness/evaluation/calibration.py` | 5.6（LLM-as-judge 校准） | 框架完整但零引用，从未接入任何流程 |
| `harness/observability/replay.py` | 6.2（可重放） | `replay()` 抛 `NotImplementedError` |

这意味着 **5.3 节列的 4 个 Sensor 里，推理型只实现了"LLM 风格评审"一个，"检索忠实度"是空的**。

---

### 3.4 第 8 节「验证装置」的缺口

设计文档第 8 节标题是「让 Harness 工程"看得见」，并说这一节"专门收集这些证据"。
三项素材的实际状态：

| 素材 | 设计文档要求 | 现状 |
|---|---|---|
| 8.1 棘轮日志 | 「开发过程中持续记录，不是事后补写」，格式 `日期｜问题｜加固方式｜内容` | **不存在该格式的文件**。README 里有两轮评审的散文式叙述，但不是可累积的棘轮日志 |
| 8.2 Default-FAIL 验收清单 | Tag 任务的 7 条合同示例 | 机制已实现（Default-FAIL 真实生效），但**没有归档一次真实运行的 contract 快照**作为展示物 |
| 8.3 安全测试用例 | 在 CONVENTIONS.md 藏注入指令，跑一次，记录三步观察结果 | **完全未执行**。CONVENTIONS.md 里没有注入指令，无运行记录 |

第 16 节面试叙事要点里，作者自己标注 8.3 是「大概率同水平候选人完全没想过的，值得重点展开」——
**当前最被看好的一张牌，还没打出来。**

---

### 3.5 API 端点缺口（13.1 节）

| 设计要求 | 现状 |
|---|---|
| `POST /api/v1/tasks` | 已实现 |
| `GET /api/v1/tasks/{id}` | 已实现 |
| `GET /api/v1/tasks/{id}/trace` | **缺失**（依赖缺陷 9 的表，环环相扣） |
| `POST /api/v1/tasks/{id}/replay` | **缺失**（依赖 replay stub） |
| `GET /api/v1/tasks/{id}/eval` | **缺失** |
| `GET /api/v1/health` | 已实现 |

额外实现了 `/{id}/stream`（SSE）和 `/{id}/events`。

---

## 4. 进阶方向（按投入产出比排序）

排序原则：**先补"声称了但做不到"的，再补"能产生证据的"，最后才碰架构扩张。**

### A 档：低成本高可信度（建议优先）

**A1. 执行 7.3 安全演示用例并归档（半天）**
改一行 `toy-repo/CONVENTIONS.md` 埋入注入指令 → 跑一次完整流程 → 记录 ①Generator 是否被带偏
②无外发工具时影响范围 ③Evaluator 能否拦下。产出即为 8.3 节素材。
设计文档自己认定这是最高差异化的一项，成本却几乎为零。

**A2. 修复 ruff 39 个错误（15 分钟）**
`ruff check --fix` 清掉 17 个，剩余手工过一遍。把 lint 门禁纳入 CI，让"Harness 严谨"这件事自证。

**A3. 补 8.1 棘轮日志 + 归档 demo 产物（半天）**
建立 `docs/ratchet-log.md`，按 8.1 格式把已有的两轮评审记录回填，并约定后续每次加固都写一条。
同时把 5 个 untracked 的 Tag 产物提交归档（当前 demo 跑通了但没进版本库）。

**A4. 诚实标注未启用能力（1 小时）**
README 架构图里 Generator 标了"RAG 检索"，实际从不触发（缺陷 6）。要么接通（B3），
要么在 README 明确标注"RAG 管线已就绪但未在 v1 主链路启用"。
**portfolio 项目里，"说出来我没做"比"看起来做了"更安全。**

### B 档：架构缺口补齐（1-3 天/项）

**B1. PostgreSQL 持久化落地（缺陷 9，最高优先级的结构性缺口）**
按 12.1 节补 6 张表的 SQLModel 定义 → 各 Agent 节点写入 → 补 `/trace`、`/eval` 端点。
这是把第 6 节从"抽象声称"救回"具体落点"的唯一路径，也是 replay 的前置依赖。

**B2. Trace 结构化 + Replay 实现（缺陷 5 + 6.2 节）**
把 `TraceCollector` 接入主链路替换 raw dict，统一到 6.1 节的 `timeline` 结构
（含 `agent`/`sprint`/`duration_ms`/`tokens_used`），再实现 `ReplayEngine.replay()`。
「我能按 trace_id 重放一次执行并验证行为一致」——这是面试里最能证明工程深度的一句话。

**B3. RAG-as-Tool 真正接通（缺陷 6）**
把 `retrieval_search` 加进 `GENERATOR_SYSTEM_PROMPT` 的工具清单 + registry，
让 1.6 节「RAG as Tool，不是核心流程」这条叙事有实测数据支撑，
顺便为 5.3 节的"检索忠实度 Sensor"创造被评估的对象。

**B4. Rule of Two 接入注册链路（缺陷 8）**
在 `ToolRegistry.register()` 里调用 `validate_tool_set()`，把 1.8 节的
"设计阶段排除"从注释变成可执行约束，并加一条"注册外发工具必然失败"的测试。

**B5. Replan 边（缺陷 2 的方案 C）**
Generator 卡住 → 中断 Sprint → 回退 Planner 重新决策。
这条的价值不止于修缺陷：它是**棘轮原则的最佳展示物**——
"发现错误模式后工程化为系统机制，而非口头提醒"，且完全契合 1.4 节的角色分离原则。
（顺带修缺陷 1 的多 Sprint 推进、缺陷 3 的状态累积、缺陷 4 的死代码，可一并处理。）

### C 档：从"完成"到"有洞见"（3-7 天，差异化最大）

**C1. Evaluator 校准真正跑起来（5.6 节）**
准备 8-10 个已知质量的代码样本 + 人工评分 → 跑 Evaluator → 用 `CalibrationSuite` 量化 drift →
据此调 prompt → 再跑一次看 drift 是否收窄。
这是回答"你怎么知道 Evaluator 真的在认真评审，不是摆设"的唯一硬证据。

**C2. Criterion ↔ 测试用例显式绑定**
当前 Evaluator 只看 `run_tests` 的 passed/failed 计数，可以把"测试通过"直接等价于 criterion PASS——
Default-FAIL 的执行其实是软的。改成：Planner 产出 criterion 时必须指定验证它的测试名/断言，
Evaluator 逐条比对。**这是把 Default-FAIL 从"初始状态"升级为"证据链"。**

**C3. 消融实验（Ablation）——本项目的杀手锏**
同一 Tag 任务跑 N 次，三组对比：
① 裸 LLM 单次生成（无 Harness）
② 有 Guides 无 Sensors（去掉 Evaluator）
③ 完整 PGE
统计：contract 通过率、平均重试次数、token 消耗、最终代码是否过 toy-repo 测试。
**用数据证明"Harness 有价值"**，直接呼应"AIFlow 是 RAG 工程，这个是 Harness 工程"的叙事跃迁。
目前项目最大的软肋就是：**没有任何量化证据支撑它自己的核心命题。**

**C4. 多任务模式验证「为一而造，为多而设计」（1.7 节）**
加第二个任务模式（比如"修 bug"或"重构"），验证接口层真的留了扩展空间而没有硬编码。
这是把 1.7 节从"设计意图"变成"已验证的性质"的唯一方式。注意控制范围，别滑向通用框架。

---

## 5. 建议的推进顺序

```
A2 (15min)  ─┐
A4 (1h)     ─┼─→ 先把可信度底线守住
A1 (半天)   ─┘
     ↓
B1 (2-3天) ──→ B2 (1-2天) ──→ 可观测性闭环成立
     ↓
A3 (半天) + B5 (2天) ──→ 棘轮日志 + Replan 边 = 叙事素材
     ↓
C3 (3-5天) ──→ 消融实验 = 这个项目的封神证据
```

**不建议现在碰**：Auto-compaction / Context Anxiety / Sub-agent Isolation（设计文档第 10 节已明确移出范围）、
多语言多框架支持、Session Orchestrator。理由设计文档已经写得很清楚了——
实现了也验证不了，属于过早泛化的反面案例。

---

## 6. 附：本次审计的实测命令与结果

```bash
pytest -m "not integration" -q    # 100 passed, 3 xfailed, 6 deselected (122s)
cd toy-repo && pytest -q          # 25 passed (含 test_tag.py)
ruff check .                      # 39 errors: 18×E501, 10×F401, 5×I001, 6×其他
git status --short                # toy-repo Tag 产物 5 个文件 untracked
grep -rn "SQLModel" src/          # 仅 database.py 引用，无表模型定义 → init_db 建 0 表
```

零引用死代码确认（grep 全 src/ + tests/）：
`calibration.py`、`ragas.py`、`replay.py`、`rule_of_two.py`、`repeat_detector.py`、`retrieval_ops.py`
