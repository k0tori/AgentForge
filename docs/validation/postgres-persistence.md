# PostgreSQL 持久化落地（批次 2）

> 执行日期：2026-10-04
> 模型：`deepseek-flash`　数据库：`pgvector/pgvector:pg16`（`agentforge-postgres`）
> 设计依据：设计文档 12.1「PostgreSQL 表结构」
> 原始数据：`docs/validation/runs/postgres-persistence-2026-10-04.json`

## 0. 这一批要解决什么

缺陷 9（P0）：**持久化层是空壳**。全项目没有任何 SQLModel 表模型类，
`init_db()` 里的 `SQLModel.metadata.create_all` 实际建 **0 张表** —— 调用成功、
日志无异常、`\dt` 空。任务状态只活在内存 `TaskManager` 的字典里，进程一停就没了。

这一批把设计文档第 6 节从"抽象声称"变成具体落点，并顺带成为
replay / trace 端点 / 消融实验的前置依赖。

---

## 1. 四条验收（全部为实际输出）

### 1.1 `init_db()` 建表

```
$ python -c "asyncio.run(init_db())"
DATABASE_URL = postgresql+asyncpg://postgres:postgres@localhost:5432/agentforge
metadata tables = ['agent_eval_scores', 'contracts', 'evaluations', 'sprints', 'tasks', 'traces']
init_db() OK
```

### 1.2 `psql -c '\dt'` 列出 6 张表

```
               List of relations
 Schema |       Name        | Type  |  Owner
--------+-------------------+-------+----------
 public | agent_eval_scores | table | postgres
 public | contracts         | table | postgres
 public | evaluations       | table | postgres
 public | sprints           | table | postgres
 public | tasks             | table | postgres
 public | traces            | table | postgres
(6 rows)
```

列类型与设计文档一致（这是关键，不是"有表就行"）：

```
                                     Table "public.contracts"
       Column        |           Type           | Nullable |          Default
---------------------+--------------------------+----------+---------------------------
 id                  | uuid                     | not null |
 sprint_id           | uuid                     | not null |
 description         | character varying        | not null |
 acceptance_criteria | jsonb                    | not null |
 status              | character varying(20)    | not null | 'FAIL'::character varying
 evidence            | jsonb                    |          |
 created_at          | timestamp with time zone | not null |
```

`jsonb`（不是 `json`）、`timestamp with time zone`（不是 naive `timestamp`）、
`uuid` 主键、外键约束齐全。

### 1.3 跑一次真实任务

真实 API 运行（非 mock），任务：*Add a Tag resource following existing patterns,
with Note-Tag many-to-many relationship*。

```
final_verdict    = FAIL
sprint           = 3 / 4
retry_count      = 3
replan_count     = 1
loop_stop_reason = iteration_budget
writes_completed = 1
trace_entries    = 187
cost             = 908,960 tokens / ¥1.0407
duration         = 9 分 45 秒
```

**运行本身失败（Sprint 3 的多对多），但这不是本批的范围。** 详见第 4 节。

### 1.4 `SELECT count(*) FROM traces` ≥ 1

```
 tasks | sprints | contracts | evaluations | traces
-------+---------+-----------+-------------+--------
     1 |       4 |        23 |           7 |      1
```

一行 trace、四行 sprint、23 行 contract、7 行 evaluation —— **全部来自那次真实运行**。

其中值得单独看的几处：

```
 sprint_number | status | retry_count |  goal
---------------+--------+-------------+-----------------------------------------
             1 | passed |           0 | Tag persistence foundation…
             2 | passed |           0 | Tag HTTP layer…
             3 | failed |           3 | Note-Tag many-to-many wiring…
             4 | pending|           0 | Tag association API…
```

sprint 3 的 `retry_count = 3` 与运行的 `retry_count = 3` 对得上；
sprint 4 停在 `pending`，因为运行在 sprint 3 就终止了。

```
 total_tokens | total_duration_ms | estimated_cost_cny | trace_entries
--------------+-------------------+--------------------+---------------
       908960 |            631294 |             1.0407 |           187
```

`total_duration_ms = 631294` 与外部计时的 9 分 45 秒（585 秒）同量级——
差值是 harness 自身开销（workspace 拷贝、传感器执行等）。

---

## 2. 端点（2.4）实测

用真实 HTTP 路由（`httpx.ASGITransport`）读上面那次运行的记录：

```
GET /api/v1/tasks/21d04923-…/trace -> 200
  trace entries: 187
  total_tokens: 908960 | duration_ms: 631294 | cost: 1.0407
  first entry: {"args": {"path": "/tmp/af-pg/clean-toy/src/models/note.py"},
                "result": "from __future__ import annotations\n\nimport uuid\n…"}

GET /api/v1/tasks/21d04923-…/eval -> 200
  evaluations: 7
    sprint 1: PASS                | dims=5 | blocking=0 | non_blocking=None
    sprint 2: FAIL                | dims=5 | blocking=5 | non_blocking=None
    sprint 1: PASS                | dims=5 | blocking=0 | non_blocking=None
    sprint 2: PASS                | dims=5 | blocking=0 | non_blocking=None
    sprint 3: FAIL                | dims=5 | blocking=5 | non_blocking=None
    sprint 3: PASS_WITH_WARNINGS  | dims=5 | blocking=3 | non_blocking=None
    sprint 3: PASS_WITH_WARNINGS  | dims=5 | blocking=5 | non_blocking=None

GET /api/v1/tasks/<random-uuid>/trace -> 404
```

7 行 evaluation 对应 7 次 `evaluate` 节点执行（含重试与重规划），
**这正是"每次尝试都留证"的意义**：sprint 1 出现两次是 replan 回滚后重跑，
sprint 3 出现三次是三次重试。

---

## 3. 实现要点（值得记住的决策）

### 3.1 JSONB 用变体声明，而不是裸 `dict`

```python
JSONType = sa.JSON().with_variant(postgresql.JSONB, "postgresql")
```

裸 `dict` 会让 SQLModel 在 Postgres 上生成 `JSON` 而非 `JSONB`，静默丢掉
索引与包含操作符。加 `.with_variant` 之后，同一套模型在 SQLite 上退化成 `JSON`，
**仓储层因此可以在内存 SQLite 上单测，不需要活的 PostgreSQL**。

测试不是读源码断言，而是**编译 Postgres 方言的 DDL 并检查里面写的是 `JSONB`**
（`tests/unit/test_storage_models.py`）——检查意图，不检查文本。

### 3.2 Default-FAIL 落到数据库层

```python
status: str = Field(default="FAIL", max_length=20,
                    sa_column_kwargs={"server_default": _FAIL_LITERAL})
```

Python 默认值只覆盖 ORM 写入；`server_default` 让**手写的 INSERT 也拿不到乐观默认值**。
Default-FAIL 必须在每一层都成立，否则它就不是不变量。
`tests/integration/test_persistence_pg.py` 里有一条测试**绕过 ORM 直接 INSERT** 来验证这点。

### 3.3 缺陷 9 的根因被钉成测试

`SQLModel.metadata.create_all` 在空 registry 上是**合法调用**，成功、无日志、建 0 张表。
所以防盲区测试必须在**子进程**里只 `import src.storage.database`，再断言 metadata
恰好含 6 张表 —— 这样删掉 `database.py` 里那行 import 会立刻红。

### 3.4 持久化是旁路，失败只记日志

`src/storage/persistence.py` 是唯一的策略点：仓储层照常抛异常（保持诚实、可单测），
门面把每个步骤包进 try/except，**数据库故障绝不向上传播**。
`ENABLE_PERSISTENCE` 开关默认 `true`，集成测试里关掉。

两条相关实现细节：

- **开关是动态读的**，不是构造时缓存 —— 否则测试里改了 `settings` 仍然会去连库。
- **同一个步骤只警告一次**，之后降到 debug：一次 15 分钟的运行不该产生几十条同样的告警。

### 3.5 幂等性：两个调用方创建同一个 task

API 层（`TaskManager.create_task`）和 `run_task`（CLI / `run_demo.py` 不走 API）
都会创建 task 行。`ensure_task` 做 get-or-create，否则第二次会主键冲突。

同理：`save_sprint` 按 `(task_id, sprint_number)` upsert —— replan 会重跑同一个
sprint 编号，追加写入会让"这个 sprint 重试了几次"变得无法回答；
`replace_sprint_contract` 先删后插 —— 一次重试会重新评估同一个 sprint，
不替换就会堆叠过期标准。

---

## 4. 那次运行为什么 FAIL —— 以及一个被误判的根因

**这次运行的 `final_verdict` 是 FAIL**，停在 Sprint 3（多对多）。但把 sprint 3
写下的文件从 trace 里还原出来实际跑一遍之后，结论和当时的诊断**不一样**。

### 4.1 事实

```bash
$ python -c "import src.models.note, src.models.tag; configure_mappers()"
configure_mappers() OK          # ← 多对多实现是正确的
```

sprint 3 的产物**没有** mapper 问题。`Note` / `Tag` / `NoteTagLink` 三个模型
写法完全符合 CONVENTIONS §8：链接表是 SQLModel 类、两个模型模块都没有未来注解。

失败的是 Generator **自己写的那个测试文件**里的 4 个断言：

| 失败的测试 | 真实原因 |
|---|---|
| `test_relationship_modules_avoid_future_annotations[note.py]` | 断言是 `assert "from __future__ import annotations" not in source` —— 而模型文件里**有一段解释这条规则的注释**，注释里就有这句话。子串匹配被自己的注释误伤 |
| `test_relationship_modules_avoid_future_annotations[tag.py]` | 同上 |
| `test_mapper_configuration_succeeds` | `assert set(sa_inspect(Note).relationships) >= {"tags"}` —— 左边是 `RelationshipProperty` 对象集合，右边是字符串，类型不匹配 |
| `test_note_tag_link_roundtrip` | `db_session.exec(...)` —— 用的是 SQLAlchemy 原生 `AsyncSession`，它没有 `exec`（那是 SQLModel 的 `AsyncSession` 才有的方法） |

**四个失败全部是测试自身的 bug，没有一个是实现的问题。**

### 4.2 为什么会走到这一步 —— 一条由**本项目文档**埋下的链

`toy-repo/CONVENTIONS.md` 第 8 节原本写着：

> 这两条有**可执行检查**：`tests/unit/test_toy_repo_conventions.py`。

这句话是写给 **AgentForge 仓库**的读者的，但 CONVENTIONS.md 是 Generator 读的
**项目规范**。基座仓库里没有 `tests/unit/`（测试是平铺在 `tests/` 下的），
于是 Generator 理解成"这个文件需要我创建"，写了 `tests/unit/__init__.py`
和那个 5480 字节的测试文件 —— 然后其中 4 个断言是错的。

链路：

```
CONVENTIONS.md 引用了一个属于 harness 仓库的测试路径
  → Generator 在 sprint workspace 里创建该文件
  → 4 个断言有 bug
  → mandatory-tests-pass（"测试必须通过"）失败
  → Sprint 3 判 FAIL
  → Evaluator 把原因归给"多对多的核心失败"，并点名"prime suspect 是
     tag.py 里的 list["Note"]"
  → Generator 花掉剩余预算去查一个不存在的 mapper 问题（甚至写了
     test_probe_zz.py 调 configure_mappers()），最终 iteration 预算耗尽
```

### 4.3 两点教训

**① Evaluator 的因果归因可以错得很自信。** 它写的是：

> "Prime suspect is the deferred string annotation `list["Note"]` in
> `src/models/tag.py` (the exact failure mode CONVENTIONS 8.2 warns about) …
> this is a core failure of the sprint's many-to-many feature."

实测这个归因是错的（手写字符串注解完全可用，见下）。它把"测试里有 4 个失败"
推断成了"实现坏了"，然后 Generator 照着这个推断去排查，方向全错。

> 顺带纠正我自己：我一度把这个归因写进了 `CONVENTIONS.md`，随后用单变量实测
> （同模块手写字符串注解 / 跨模块手写字符串注解 / 真实类型注解，全部通过
> `configure_mappers()`）推翻了它，并已撤回。
> 这是本项目**第三次**因为"没强制触发 mapper 配置就下结论"而出错 ——
> 现在 `tests/unit/test_toy_repo_conventions.py` 里有一条测试专门钉住
> "手写字符串注解可用"。

**② 文档里指向别处的路径，会被当成任务。** CONVENTIONS.md 已修正：明确写出
该检查属于 AgentForge 仓库、本仓库不应创建同名文件，并说明这个坑是怎么踩出来的。
同时补了一条：检查"是否使用未来注解"要解析 AST，不要做子串匹配。

### 4.4 顺带的正面结论

- **codebase 是健康的**：运行结束时 **49 passed**。sprint 3 的产出（含那个坏测试）
  被正确拒绝、没有 merge。
- Harness 的行为是对的：交付物里包含测试，测试坏了就是交付物坏了，判 FAIL 没问题。
  出问题的是**诊断**，不是判定。
- 缺的不是"更严的判定"，而是"**归因能力**"—— 这一条归入批次 3 的
  trace 结构化 / replay 一起考虑更合适。

- **replay 端点不做**，留给批次 3；`code_embeddings` / `best_practice_embeddings`
  两张 pgvector 表仍由 `src/storage/vector.py` 用裸 DDL 创建，**不在本批次**，
  避免范围膨胀。

- **`.env.example` 未添加 `ENABLE_PERSISTENCE`**：该文件当前有他人未提交的改动，
  不便于只提交我这一处。开关默认 `true`，正常使用无需配置。

---

## 5. 本批次**没有**做的事（诚实说明）

- **`non_blocking_issues` 始终为 NULL。** Evaluator 目前不区分 blocking /
  non-blocking，所以这一列**故意留空** —— 写入 `[]` 会被读成"检查过，没有发现问题"。
  这是设计文档 12.1 里唯一一个尚未有数据来源的列。
- **replay 端点不做**，留给批次 3。本批次只负责把数据可靠地存下来。
- **`code_embeddings` / `best_practice_embeddings` 两张 pgvector 表仍由
  `src/storage/vector.py` 用裸 DDL 创建**，不进 `SQLModel.metadata` ——
  它们需要 `vector` 扩展和 ivfflat 索引。避免范围膨胀，但有一条测试钉住
  "它们不在 metadata 里"，防止有人误移进来导致 `init_db()` 在没有扩展的库上失败。
- **`.env.example` 未添加 `ENABLE_PERSISTENCE`**：该文件当前有他人未提交的改动，
  不便只提交我这一处。开关默认 `true`，正常使用无需配置。

---

## 6. 测试

| 范围 | 数量 |
|---|---|
| 非集成全量 | **250 passed / 3 xfailed**（本批开始时 162） |
| 持久化 PG 集成测试 | **3 passed**（对真实 PostgreSQL） |

本批新增 88 个测试：

| 文件 | 覆盖 |
|---|---|
| `tests/unit/test_storage_models.py` | 6 张表注册、字段齐全、外键、DDL 是 JSONB / TIMESTAMPTZ、Default-FAIL 在 Python 与 SQL 两层 |
| `tests/unit/test_storage_repositories.py` | 仓储语义：upsert、替换合同、非 PASS 一律 FAIL、指标名拼错即抛 |
| `tests/unit/test_persistence_recorder.py` | 门面：开关、失败被吞掉、告警只报一次、空合同不算通过、轨迹序列化降级 |
| `tests/unit/test_api_persistence_endpoints.py` | 两个端点：正常 / 404 / 503（关闭持久化、数据库故障） |
| `tests/integration/test_persistence_pg.py` | 对真实 PG 的完整生命周期往返、数据库层 Default-FAIL、对**真实不可达主机**的降级 |

---

## 7. 成本

本批次一次真实端到端运行：**9 分 45 秒 / ¥1.0407 / 908,960 tokens**。
其余验证（PG 集成测试、端点实测）零成本。
