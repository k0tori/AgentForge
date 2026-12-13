# AgentForge

> **Harness Engineering** 框架 —— 展示如何通过系统化的控制、验证和可观测性构建可靠的 AI Agent，而非仅仅依赖 Prompt Engineering。

AgentForge 实现了 **Planner-Generator-Evaluator (PGE)** 多 Agent 架构。核心理念：LLM 是可替换的基础设施，包裹它的约束系统才是工程价值。

**[English Version](README_EN.md)**

---

## 为什么需要 AgentForge？

| 传统方式 | AgentForge 方式 |
|---------|----------------|
| Prompt → LLM → 输出 | 规划 → 生成 → 验证 → 重试/确认 |
| 信任模型输出 | 用 Sensors 验证（测试、Lint、评审） |
| 阅读日志调试 | 结构化追踪 + 会话回放 |
| "看起来能用" | Sprint 合同 + Default-FAIL 语义 |
| 单体 Agent | 角色隔离 + Fresh-Context 评估 |

---

## 架构总览

```
                          ┌─────────────────────────┐
                          │       API 层             │
                          │   FastAPI + SSE 流式推送  │
                          └────────────┬─────────────┘
                                       │
                                       ▼
        ┌──────────────────────────────────────────────────────────┐
        │              Harness Engine（LangGraph）                  │
        │                                                          │
        │   ┌─────────┐      ┌──────────────┐      ┌─────────────┐│
        │   │ Planner │─────▶│  Generator   │─────▶│  Evaluator  ││
        │   │  规划器   │      │   生成器      │      │   评估器     ││
        │   │         │      │              │      │             ││
        │   │ • 任务   │      │ • 工具调用    │      │ • 隔离上下文 ││
        │   │   拆解   │      │ • 代码生成   │      │ • 传感器    ││
        │   │ • Sprint │      │              │      │ • 评分标准   ││
        │   │   合同   │      │              │      │             ││
        │   └─────────┘      └──────┬───────┘      └──────┬──────┘│
        │                           │                     │       │
        │                           │   PASS ──────────────┴──▶ 结束│
        │                           │   FAIL ◀───── 反馈 ─────┘    │
        │                           │   (带熔断器的重试机制)         │
        │                           ▼                             │
        │              每次尝试在独立工作目录中进行                   │
        └──────────────────────────────────────────────────────────┘
                                       │
                                       ▼
        ┌──────────────────────────────────────────────────────────┐
        │                       基础设施                            │
        │  DeepSeek API │ PostgreSQL + pgvector │ Redis            │
        └──────────────────────────────────────────────────────────┘
```

> **图上两处需说明**（2026-10-04 审计后订正，2026-12-12 复核更新）：
> - RAG 检索已进入主链路：`graph.py` 导入 `retrieval_ops` 后，
>   `retrieval_search` 出现在 Generator 的工具清单中；检索索引不可用时
>   preflight 降级继续并在结果里记录 `retrieval_unavailable`，不中断任务。
>   图中不单列这一侧的标注，是因为它只是工具之一，不是独立流程层。
> - PostgreSQL 持久化已补齐 6 张表模型与仓储层，但它是**旁路门面**：
>   任务/执行轨迹写入失败只记日志、不拖垮任务，任务主记录仍是 SQLite
>   单写进程。图中的 PostgreSQL + pgvector 主要服务于向量检索与旁路留痕。

---

## 核心设计原则

### 1. Agent = Model + Harness（约束）

LLM（DeepSeek、GPT-4、Claude 等）是可替换的基础设施。真正的工程价值在于控制、验证和观测模型行为的约束系统。

### 2. Guides 与 Sensors 双重控制

- **Guides（行动前引导）**：CONVENTIONS.md 编码规范、任务模板、工具描述
- **Sensors（行动后验证）**：pytest 测试、ruff lint、LLM 评审

### 3. 棘轮原则（Ratchet Principle）

每发现一次错误模式，就将其工程化进系统 —— 要么写入 CONVENTIONS.md（Guide 层），要么加入 Evaluator 的验收标准（Sensor 层）。口头提醒不可靠。

### 4. Fresh-Context 隔离

Evaluator **永远看不到** Generator 的中间尝试、工具调用或思考过程，它只接收：
- 最终的代码 diff
- Sprint 合同（验收标准）

这防止了"评估污染"——评估者因看到生成过程而产生偏见。

### 5. Default-FAIL 合同

每条验收标准的初始状态都是 `FAIL`。Generator 必须主动提供证据（测试通过、Lint 通过）才能翻转为 `PASS` —— 而非"默认通过，出错才标记"。

---

## 棘轮原则落地：从发现问题到工程化修复

棘轮原则不是抽象口号 —— 以下是项目实际经历的两轮外部评审和修复过程，展示"每发现一次错误模式，就将其工程化进系统"如何真正执行。

### 第一轮：自评（2026-06-24）

项目完成初版实现后进行了一次全面自评，识别出整体完成度约 85%。核心模块（LLM Client、Workflow、Safety、Loop Control）完成度 95%+，但 Evaluation 层（70%）、API 层（40%）、测试（50%）存在明显缺口。

> 📄 详见 [`docs/project-review-2026-06-24.md`](docs/project-review-2026-06-24.md)

### 第二轮：外部评审（2026-06-26）

邀请外部评审者独立审查代码，发现了一个**自评完全漏掉的 P0 级问题**：

> **Evaluator 的计算型 Sensor 测的不是 Generator 写的代码。**
>
> FreshContext 隔离做到了"Evaluator 看不到 Generator 的中间过程"，但没有隔离"Evaluator 测的是不是 Generator 真正写的代码" —— Evaluator 的 `run_tests` 永远跑的是原始 codebase，而非 Generator 的 sprint workspace。

这正是自评的盲区：接口层面"模块存在、接口对、单测过"，但跨模块的数据流没有被验证。

> 📄 详见 [`docs/external-review-2026-06-26.md`](docs/external-review-2026-06-26.md)

### 修复：8 项问题逐一工程化

收到外部评审后，逐项修复并将每项修复写成带测试的代码变更：

| 优先级 | 问题 | 修复方式 | 测试验证 |
|--------|------|----------|----------|
| **P0** | SprintWorkspace 生命周期缺失 | 新建 `SprintWorkspace` 类，实现 seed → 隔离执行 → merge/discard | 9 项验证测试全通过 |
| **P0** | Evaluator 测错路径 | `evaluator._run_sensors` 改用 `state["sprint_workspace"]` | 真实工具集成测试覆盖 |
| **P0** | Generator 工具注册断层 | `graph.py` 显式导入所有工具模块 | E2E 测试覆盖 |
| **P0** | Token 预算计费错误 | `LoopController` 改为 delta 计算 | 单元测试覆盖 |
| **P1** | `_compute_diff` 全量输出 | 重写为真正的 unified diff | 集成测试验证 |
| **P1** | Retry 冲掉上次代码 | `force_reseed` 参数 + eval_feedback 含 PASS 条目 | 新增 2 个单测 |
| **P1** | Generator 路径解析错误 | `_resolve_tool_paths` 将相对路径映射到 workspace | 真实工具测试覆盖 |
| **P2** | 死代码 + 测试路径错误 | 删除 `_post_evaluate`，修正测试路径 | 验证测试覆盖 |

> 📄 修复详情：[`docs/fix-workspace-retry-eval-feedback-2026-06-26.md`](docs/fix-workspace-retry-eval-feedback-2026-06-26.md)
>
> 📄 E2E 验证：[`docs/review_e2e_2026-06-26.md`](docs/review_e2e_2026-06-26.md)

### 验证结果

修复后运行完整测试套件：

```
103（含真实 DeepSeek E2E）, 3 xfailed
```

| 优先级 | 状态 |
|--------|------|
| P0（SprintWorkspace 生命周期） | ✅ 全部修复 |
| P1（依赖完整性、E2E 验证、diff/retry） | ✅ 全部修复 |
| P2（死代码、时区一致性） | ✅ 大部分修复 |
| P3（配置可配置性） | ⚠️ 已知遗留（xfail） |

> 📄 完整验证报告：[`docs/validation-test-report-2026-06-26.md`](docs/validation-test-report-2026-06-26.md)

### 棘轮效应

这轮迭代中最关键的收获不是修了多少 bug，而是**哪些东西被工程化进了系统**：

1. **`SprintWorkspace` 类** — seed/merge/discard 生命周期从"分散在三处没人负责"变成"一个组件统一管理"
2. **`force_reseed` 参数** — retry 行为从"每次冲掉重来"变成"保留已有成果做 targeted fix"
3. **真实工具集成测试** — 从"14 个 mock 测试全通过但真实链路从未跑过"变成"4 个测试用真实文件 I/O 覆盖全链路"
4. **eval_feedback 含 PASS 条目** — Generator 在 retry 时知道哪些已通过、不要动

这些不是临时补丁，是系统性地把"上次踩过的坑"变成了"下次不可能再踩"。

---

## 快速开始

### 环境要求

- Python 3.11+
- Docker（用于 PostgreSQL + pgvector 和 Redis）
- DeepSeek API Key

### 安装

```bash
# 克隆仓库
git clone https://github.com/k0tori/AgentForge.git
cd AgentForge

# 创建虚拟环境
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

# 安装依赖
pip install -e ".[dev]"
```

### 配置

```bash
# 复制环境变量模板
cp .env.example .env
```

编辑 `.env`，填入你的 API Key：

```env
DEEPSEEK_API_KEY=sk-your-key-here
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-flash

DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/agentforge
REDIS_URL=redis://localhost:6379
```

### 启动基础设施

```bash
docker compose up -d postgres redis
```

这会启动：
- **PostgreSQL**（pgvector 扩展）— 端口 5432
- **Redis** — 端口 6379

不带服务名的 `docker compose up -d --build` 会构建并启动 `sandbox`、`executor`、`api-init` 和 `api`。`sandbox` 只是把镜像留在本地的一次性服务，不挂 Docker socket，也不常驻。`executor` 单独持有 Docker socket；`api` 以 uid 10002 运行，不挂 socket。任务库在卷 `agentforge-tasks` 的 `/var/lib/agentforge/tasks.sqlite`，重建容器不会丢掉任务记录。共享工作区是宿主路径 `/var/lib/agentforge/workspaces`，容器内外使用同一绝对路径。执行端把当时解析到的本地 image ID 记在卷 `executor-image-pins`。之后普通重启和 `up -d` 不会因为标签变了就换沙箱镜像。重建镜像后要使用新的 ID，按 `docs/sandbox.md` 删除钉文件，或只对一次进程设置 `SANDBOX_IMAGE_PIN_REFRESH=1`。只启动数据库时：

```bash
docker compose up -d postgres redis
```

这不会构建沙箱镜像。完整说明见 `docs/sandbox.md`。

### 运行测试

```bash
# 单元测试 + 集成测试（不需要真实 API）
pytest -m "not integration"

# 完整测试（需要真实 DeepSeek API Key）
pytest

# 单个测试文件
pytest tests/unit/test_edges.py

# 按名称匹配
pytest -k "test_route"
```

### 启动 API 服务

```bash
uvicorn src.main:app --reload
```

健康检查不需要密钥：`GET /api/v1/health`。浏览器打开 http://localhost:8000/docs 不会自动带 `X-API-Key`，所以会返回 401。

### 提交任务

```bash
# 开发者入口是 CLI，见 docs/task-loop.md。它走下面这个 API，不在本进程跑任务。
# 创建任务（异步执行 PGE 循环）。字段名是 intent。
# 受保护路由需要 X-API-Key。空的 API_KEY 不会放行。
# Compose 的本地值是 agentforge-local-dev-key，不写进镜像。健康检查不需要这个头。
# 不调用模型的演示见 docs/task-loop.md。它默认关闭，结果不是 PGE 的 PASS。
curl -X POST http://localhost:8000/api/v1/tasks/ \
  -H "Content-Type: application/json" \
  -H "X-API-Key: agentforge-local-dev-key" \
  -d '{"intent": "参照 Note 资源，新增 Tag 资源并建立多对多关联"}'

# 查询任务状态
curl http://localhost:8000/api/v1/tasks/{task_id} \
  -H "X-API-Key: agentforge-local-dev-key"

# 列表（最新在前，可按 status 过滤、limit/offset 分页；行里没有完整 result）
curl "http://localhost:8000/api/v1/tasks/?status=failed&limit=20" \
  -H "X-API-Key: agentforge-local-dev-key"

# 取消在跑的任务（终态任务取消是幂等 no-op；cancelled 不是成功）
curl -X POST http://localhost:8000/api/v1/tasks/{task_id}/cancel \
  -H "X-API-Key: agentforge-local-dev-key"

# 重试 failed/interrupted/cancelled 任务（新建任务，复用原 intent 与 options；
# 上传型 intake 已清理时从创建期的 origin 快照重建，无快照才 409）
curl -X POST http://localhost:8000/api/v1/tasks/{task_id}/retry \
  -H "X-API-Key: agentforge-local-dev-key"

# 删除终态任务（行、结果/origin bundle、残留 intake 与侧通道记录一起删；
# pending/running 返回 409，先取消；删除不可逆）
curl -X DELETE http://localhost:8000/api/v1/tasks/{task_id} \
  -H "X-API-Key: agentforge-local-dev-key"

# 批量删除（1-100 个 id，逐项成败、部分成功不回滚；失败清单见响应 failed）
curl -X POST http://localhost:8000/api/v1/tasks/batch-delete \
  -H "Content-Type: application/json" \
  -H "X-API-Key: agentforge-local-dev-key" \
  -d '{"task_ids": ["<task_id_1>", "<task_id_2>"]}'

# SSE 流式监听
curl http://localhost:8000/api/v1/tasks/{task_id}/stream \
  -H "X-API-Key: agentforge-local-dev-key"
```

---

## 项目结构

```
AgentForge/
├── src/
│   ├── agents/                 # PGE 三角色
│   │   ├── base.py            # 基础 Agent，带 safe_execute
│   │   ├── planner.py         # 任务拆解 + Sprint 合同生成
│   │   ├── generator.py       # 工具增强的代码生成
│   │   └── evaluator.py       # Fresh-Context 隔离评估
│   │
│   ├── harness/               # 约束工程核心
│   │   ├── evaluation/        # Sensors 与验证
│   │   ├── loop/              # 循环控制（预算、超时、重复检测）
│   │   ├── safety/            # 工具安全标注与钩子
│   │   ├── context/           # 受控信息暴露
│   │   ├── observability/     # 执行追踪与成本统计
│   │   └── workspace.py       # Sprint 工作区生命周期管理
│   │
│   ├── workflow/              # LangGraph StateGraph 编排
│   │   ├── graph.py           # PGE 循环定义 + 路由清理
│   │   ├── state.py           # 类型化状态 Schema
│   │   └── edges.py           # 条件路由（合同级 PASS/FAIL）
│   │
│   ├── tools/                 # Generator 工具集
│   │   ├── registry.py        # 带标注的工具注册
│   │   ├── file_ops.py        # 文件读写
│   │   ├── code_ops.py        # 代码搜索
│   │   └── test_ops.py        # 测试 / Lint 执行
│   │
│   ├── retrieval/             # RAG 流水线（工具，非核心流程）
│   ├── api/                   # FastAPI REST + SSE
│   ├── llm/                   # DeepSeek API 封装
│   └── storage/               # PostgreSQL + pgvector + Redis
│
├── toy-repo/                  # Demo 目标：FastAPI 服务（User + Note）
│   └── CONVENTIONS.md         # Evaluator 强制执行的编码规范
│
├── tests/
│   ├── unit/                  # 单元测试
│   ├── integration/           # 集成测试（含真实工具执行）
│   ├── e2e/                   # E2E 测试（需真实 DeepSeek API）
│   └── validation/            # 评审问题验证测试
│
└── docs/                      # 评审报告与修复记录
```

---

## Toy 仓库

`toy-repo/` 是一个最小化的 FastAPI 服务，作为 PGE 循环的演示目标：

- **User 资源**：基线模式（Pydantic Schema、SQLModel、Service 层、测试）
- **Note 资源**：添加一对多关系，提供更丰富的 RAG 语料
- **CONVENTIONS.md**：Evaluator 强制执行的编码规范（命名、分层、错误处理、测试）

每个资源严格遵循四层结构：`models/` → `schemas/` → `services/` → `routers/`

### Tag 资源：demo 已跑通（2026-10-04）

PGE 循环在干净的 pre-Tag 基线上跑完了整个任务，产物已独立验证：

```
final_verdict = PASS   (Sprint 4/4, 无重试, 7 分 08 秒, ¥0.94)
产物：src/models/{tag,note,note_tag_link}.py + schemas / services / routers
python -m pytest -q  →  45 passed   (基线 15，新增 30 个测试)
```

产物里包含完整的 **Note-Tag 多对多关联**（`NoteTagLink` 链接表 +
`Note.tags` / `Tag.notes` 双向关系），遵守了 `CONVENTIONS.md` 第 8 节的 ORM 惯用法。

**这段历程本身是这个项目最有价值的部分。** 此前归档的产物只实现了 Tag CRUD，
多对多从未被解决；2026-10-04 用当前模型重跑后，一路定位并修掉了 7 个问题才跑通：

| # | 问题 | 没有它会怎样 |
|---|---|---|
| 1 | retry 只读死循环 | Generator 第 3 次重试时连要修的文件都读不了 |
| 2 | 合同缺"代码能不能跑" | 结构对但跑不起来的代码会被判 PASS 并 merge |
| 3 | 多 Sprint 推进未实现 | Planner 拆 5 个 Sprint，Generator 只做第 1 个 |
| 4 | diff 被截断 | 11,896 字符只看得到 8,000，被截掉的被说成"不存在" |
| 5 | replan 在已完成的 codebase 上重跑 | 零 diff → 无证据 → Default-FAIL 卡死 |
| 6 | **规范与 demo 任务互斥** | `from __future__ import annotations` 让 mapper 配置失败，整套测试一起红 |
| 7 | Sensor 只返回计数 | Evaluator 只能报"1 个测试失败"，Generator 无从下手 |

第 6 条不在 Harness 层 —— 它是**项目自己的强制规范与自己 demo 任务互斥**。
完整记录见 [`docs/validation/demo-passed.md`](docs/validation/demo-passed.md)。

> ⚠️ `final_verdict` **两个方向都不可单独采信**：出现过"PASS 但代码跑不起来"，
> 也出现过"FAIL 但产物可用"。结论必须来自独立跑一次产物测试。

---

## 技术栈

| 层次 | 技术 |
|------|------|
| LLM | DeepSeek API（OpenAI 兼容协议） |
| Agent 编排 | LangGraph StateGraph |
| LLM 框架 | LangChain Core + LangChain OpenAI |
| API | FastAPI + uvicorn + SSE-Starlette |
| 嵌入模型 | Sentence-Transformers（all-MiniLM-L6-v2, 384 维） |
| 向量存储 | PostgreSQL + pgvector |
| 缓存 | Redis |
| ORM | SQLModel + SQLAlchemy（async） |
| 验证 | Pydantic v2 + pydantic-settings |
| HTTP 客户端 | httpx |
| 测试 | pytest + pytest-asyncio |
| Lint | Ruff（Python 3.11, line-length=120） |

---

## 可观测性

> **诚实声明（2026-10-04 首发，2026-12-12 复核更新）**：本节的上一版把
> "结构化 trace 落盘 / 按 trace 重放 / 三个查询端点"写作已具备的能力，
> 实际当时均未落地。下面是复核代码后的分档说明；与代码的对应由
> `tests/unit/test_docs_consistency.py` 守护，含包级子模块可达性检查。

**已落地：**

- **每个 Sprint 的 Token 用量** — 内置成本意识（基于 DeepSeek 定价的 CNY 估算），按 Planner / Generator / Evaluator 分角色拆分
- **验收标准通过率** — 衡量约束系统有效性
- **工具调用记录** — Generator 的工具调用以 raw dict 形式记在 state 里，供调试查看
- **结构化 trace 落盘（旁路）** — 设计文档第 6 节的 6 张 PostgreSQL 表模型与仓储层已补齐（`src/storage/models.py` 等），PGE 主链路经旁路门面写入任务/执行轨迹；DB 故障只记日志，不拖垮任务，任务主记录仍是 SQLite 单写进程
- **查询与重放端点** — `GET /tasks/{id}/trace`、`GET /tasks/{id}/eval`、`POST /tasks/{id}/replay` 均已实现；replay 是"只读工具按记录参数重跑 + 结构对比"，不是把 LLM 重新跑一遍（设计即如此，见 `src/harness/observability/replay.py`）
- **重复检测的强制力** — 相同动作哈希 ≥3 次不只返回文本：Generator 收到带明确出路的 `BLOCKED` 消息，连续卡死则早停并触发 replan（缺陷 2/14 已修）

**未落地：**

- **Redis 缓存** — key 设计已落地（`agentforge:v1:` 命名空间+版本、任务状态 24h / 检索结果 30min 的 TTL、全部 key 强制带 TTL、Compose 侧 `allkeys-lru` 淘汰、Redis 不可用时缓存层内部降级为未命中）；任务 context / session history 两个预留模式尚无调用方，见 `src/storage/cache.py` 模块文档
- **RAGAS 检索忠实度** — 已实现为确定性词元指标（RAGAS 风格近似，非 ragas 库 LLM 指标）：Generator 检索内容经持久化旁路计算后写入 `agent_eval_scores` 行；LLM-as-judge 校准已接入但默认关闭（配置 `CALIBRATION_SAMPLES_PATH` 才运行，见 `src/config.py`）

---

## 已就绪但未启用

历史上本表列出「代码已完整实现、但不在 v1 主链路中被调用」的能力——
「说清楚我没做」比「看起来做了」更安全。截至 2026-12-12，表中的能力
已全部接入主链路（见下方移出记录），故当前表为空；守护测试会阻止把
已接入的能力重新写进来，也会阻止把未接入的模块误标为已接入。

| 能力 | 落点 | 状态 |
|---|---|---|

> **这张表有可执行守护**：`tests/unit/test_docs_consistency.py` 检查
> ① 引用的路径真实存在；② 列出的模块**不可**从 `src/main.py` 到达 ——
> 一旦被接进主链路，它就不该留在这里；③ 声称 `NotImplementedError` 的确实抛。
> 没有这道守护时，这张表已经漂过一次（持久化落地后仍写着"无表模型"）。
>
> 已经移出本表的（现已接入主链路）：
> **PostgreSQL 持久化**（批次 2）、**执行重放**（批次 3.3/3.4，`POST /{id}/replay`）、
> **Rule of Two 校验**（批次 4.5，`ToolRegistry.register()` 现在会拒绝违规工具）、
> **RAG 检索管线**（`graph.py` 导入 `retrieval_ops` 后 `retrieval_search` 进入
> Generator 工具清单；检索不可用时 preflight 降级并记录 `retrieval_unavailable`）、
> **LLM-as-judge 校准**（`CalibrationSuite` JSONL 加载 + `EvaluatorAgent.score_diff`
> 适配，默认关闭：配置 `CALIBRATION_SAMPLES_PATH` 后每次评估额外重评分样本并把
> 漂移报告写进 state，只报告不驱动路由；见 `tests/unit/test_calibration.py`）、
> **RAGAS 风格检索指标**（确定性词元重叠实现，见 `src/harness/evaluation/ragas.py`；
> Generator 把检索内容存入 harness 自有状态 `retrieval_contexts`，持久化旁路在
> 每次评估后计算并写入 `agent_eval_scores`；Evaluator 不接触这些内容）。
> Redis 缓存的 key 设计已落地（命名空间+版本、TTL 强制、失效降级都在 `src/storage/cache.py` 内）；设计文档 12.3 的 `task:{id}:context` 与 `session:{id}:history` 是预留模式，尚无调用方。

设计文档第 10 节已明确把 Auto-compaction、Context Anxiety、Sub-agent Isolation、
多语言多框架支持、Session Orchestrator 移出范围 —— **实现了也验证不了，属于过早泛化的反面案例**，
因此它们连"已就绪"都算不上，这里不再列出。

---

## 设计理念：为一而造，为多而设计

v1 只支持一种任务模式："参照现有模式实现新功能"。但 Planner、Generator、Evaluator 之间的接口设计，按照"未来可能支持更多任务类型"的标准来写 —— 不是现在就把更多模式做出来，而是现在不把路堵死。

---

## 致谢

AgentForge 建立在以下优秀的开源项目之上：

**Agent 编排与 LLM**
- [LangGraph](https://github.com/langchain-ai/langgraph) — StateGraph 编排引擎，驱动 PGE 循环的条件路由与状态流转
- [LangChain](https://github.com/langchain-ai/langchain) — LLM 抽象层，提供 ChatOpenAI 接口与工具调用协议

**Web 框架**
- [FastAPI](https://github.com/tiangolo/fastapi) — 异步 API 框架，提供路由、依赖注入与自动文档
- [uvicorn](https://github.com/encode/uvicorn) — ASGI 服务器
- [SSE-Starlette](https://github.com/sysid/sse-starlette) — Server-Sent Events 支持，用于任务状态流式推送

**数据存储**
- [PostgreSQL](https://www.postgresql.org/) + [pgvector](https://github.com/pgvector/pgvector) — 关系数据库 + 向量相似度搜索
- [Redis](https://github.com/redis/redis) — 缓存与会话存储
- [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy) + [SQLModel](https://github.com/tiangolo/sqlmodel) — 异步 ORM 与模型定义
- [asyncpg](https://github.com/MagicStack/asyncpg) — PostgreSQL 异步驱动

**AI 与向量**
- [Sentence-Transformers](https://github.com/UKPLab/sentence-transformers) — 代码嵌入模型（all-MiniLM-L6-v2）
- [DeepSeek](https://platform.deepseek.com/) — LLM 后端（OpenAI 兼容协议）

**工具与验证**
- [pytest](https://github.com/pytest-dev/pytest) + [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio) — 测试框架
- [Ruff](https://github.com/astral-sh/ruff) — 高性能 Python Linter
- [Pydantic](https://github.com/pydantic/pydantic) — 数据验证与 Settings 管理
- [httpx](https://github.com/encode/httpx) — 异步 HTTP 客户端

---

## 许可证

MIT
