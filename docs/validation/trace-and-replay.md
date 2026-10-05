# 结构化 Trace + Replay（批次 3）+ 棘轮机制收尾（批次 4/5）

> 执行日期：2026-10-05
> 模型：`deepseek-flash`　数据库：`agentforge-postgres`（6 张表）
> 任务：*Add a Tag resource following existing patterns, with Note-Tag many-to-many relationship*
> 原始数据：`docs/validation/runs/trace-replay-2026-10-05.json`

## 0. 这一批做了什么

| 批次 | 内容 |
|---|---|
| 3.1 | `TraceCollector` 接入主链路（缺陷 5）—— 它从项目第一天就存在，但**从未被实例化过** |
| 3.2 | `TraceStep` 补 `verdict` / `score` 两个字段（设计文档 6.1 的 evaluator 步需要） |
| 3.3 | 实现 `ReplayEngine.replay()`，口径定为**结构性一致** |
| 3.4 | `POST /{id}/replay` 端点 |
| 4.4 | 删除 `RepeatDetector` 死代码（缺陷 4） |
| 4.5 | Rule of Two 接入注册链路（缺陷 8）+ 工具标注收敛为单一真相来源 |
| 4.6 | 修正 `run_lint` 的 `readOnlyHint`（缺陷 7 —— 审计只说对了一半） |
| 5B | RAG 表态：**不接通**，把「已就绪但未启用」表改成有守护的诚实清单 |
| — | 给状态型文档加可执行守护（README 那张表已经漂过一次） |

---

## 1. 结构化 trace：真实运行产出

同一次运行：**Sprint 5/5**（迄今最远）、15 分 23 秒、**¥1.7039**、1,511,352 tokens。
Generator 的原始日志 309 条，归约为 **24 个结构化步骤**。

```
jsonb_typeof(trace_data) = object          ← 批次 2 时是 array
timeline 长度            = 24
summary = {total_steps: 24, sprint_retries: 6, sprints_completed: 4,
           final_verdict: "FAIL", total_duration_ms: 978194}
```

时间线本身就是一个可读的复盘（`GET /tasks/{id}/trace` 的真实输出）：

```
 step  1 | planner   plan     sprint=1 tok=7238    ms=22275
 step  2 | generator generate sprint=1 tok=145048  ms=44754  tools=[list_directory, read_file, …]
 step  3 | evaluator evaluate sprint=1 tok=14050   ms=12450  verdict=PASS score=89.65
 step  4 | generator generate sprint=2 tok=137562  ms=65105  …
 step  5 | evaluator evaluate sprint=2 tok=12610   ms=19054  verdict=FAIL score=31.5
 step  6 | planner   plan     sprint=1 tok=5770    ms=14450      ← replan 回退
 step  7 | generator generate sprint=1 tok=94429   ms=32385
 step  8 | evaluator evaluate sprint=1 tok=18617   ms=42450  verdict=PASS score=85.0
 …
 step 13 | generator generate sprint=4 tok=126530  ms=66171
 step 14 | evaluator evaluate sprint=4 tok=11315   ms=12351  verdict=FAIL score=33.75
 step 15 | generator generate sprint=4 tok=162972  ms=93209
 step 16 | evaluator evaluate sprint=4 tok=11675   ms=11811  verdict=FAIL score=21.75
 step 17 | generator generate sprint=4 tok=163565  ms=84037
 step 18 | evaluator evaluate sprint=4 tok=24207   ms=65751  verdict=PASS score=84.5
 step 19 | generator generate sprint=5 tok=109673  ms=56559
 step 20 | evaluator evaluate sprint=5 tok=21946   ms=64478  verdict=PASS_WITH_WARNINGS score=77.4
 step 21 | generator generate sprint=5 tok=105140  ms=40130
 step 22 | evaluator evaluate sprint=5 tok=14009   ms=23381  verdict=PASS_WITH_WARNINGS score=70.15
 step 23 | generator generate sprint=5 tok=110015  ms=35324
 step 24 | evaluator evaluate sprint=5 tok=20500   ms=54720  verdict=PASS_WITH_WARNINGS score=65.5
```

读得出来的东西：Sprint 4 用了 **3 次** 尝试（14/16 FAIL → 18 PASS），
Sprint 5 的分数是**递减**的（77.4 → 70.15 → 65.5）—— 越改越差，
最后卡在 Generator 自己写的一个测试上（见第 4 节）。

> **一个被测试抓到的真 bug**：第一版实现里，`tokens_used` 全是 0。
> 原因是 `before` 与 `after` 共享同一个 `CostTracker` 实例（state 按引用携带它），
> "从两边各读一次算差值"永远是 0。现在在节点前后各采样一次。

---

## 2. Replay 实测

判定口径写在代码与响应里：`comparison_basis = "structural: (agent, action, sprint, tool names) per step"`。
**`thought` 与 `result` 只记录、不比较** —— LLM 不确定，比较它们会让 replay 永远失败。

```
POST /api/v1/tasks/1293f4e6-…/replay   {"workspace_root": "/tmp/af-ab/clean-toy"}
→ 200  verdict=STALE
   consistency = {replayed: 100, matched: 41, mismatched: 59,
                  skipped: 16, unavailable: 2, errors: 0}
   steps_total=24  steps_replayed=11  truncated=true（默认上限 100 次调用）
```

**为什么是 `STALE` 而不是「不一致」**：replay 重跑的是**工具**，不是 agent。
录制的调用发生在各个 sprint 工作区、当时那些文件是那个样子；拿它去比对
**合并之后**的 codebase，文件早就变了。59 个 mismatch 说的是
「录制的观测对不上现在的产物」，不是「行为变了」。判定名最初叫 `DIVERGED`，
真实数据一跑就发现说得过头，已改名。

`skipped: 16` 全是 `write_file` —— **replay 绝不写任何东西**。

### 2.1 旧格式行仍然可读

批次 2 留下的那行 `trace_data` 是 list 形状。实测：

```
GET  /trace  → 200，187 条原始记录，summary={}，trace_id=null   （可读，不 500）
POST /replay → 200，verdict=STRUCTURAL_ONLY，steps_total=0
```

**`STRUCTURAL_ONLY` 不叫通过** —— 一个调用都没能重跑，就不该读成"一致"。

---

## 3. Replay 立刻抓到的一个真 bug（缺陷 17）

第一次重放时，`errors: 7~8`，全部是同一个：

```
TypeError: '>' not supported between instances of 'int' and 'str'
```

顺藤摸瓜，根因是**这个项目第三次踩同一个坑**：

> 所有工具模块都带 `from __future__ import annotations`，于是
> `inspect.signature` 返回的是**字符串注解**。schema 生成器写的是
> `type_map.get(param.annotation, "string")` —— 于是**每个参数都被声明成 string**。
>
> 模型被告知 `max_depth` 是字符串，规规矩矩传了 `"3"`，
> `list_directory` 内部 `depth > max_depth` 就炸了。

录制数据里能看到它对同一个工具交替传 `"3"` 和 `4` —— 模型在试。
**两次真实运行都为此浪费了 Generator 的迭代。**

修法两层：

1. **根因**：schema 生成改用 `typing.get_type_hints()` 解析字符串注解；
   `X | None` 与 `Optional[X]` 都取非 None 的那一支。
2. **纵深防御**：`execute()` 按签名做字符串→数值/布尔的强制转换，
   解析不了就原样放行（让工具自己报错，而不是给出静默的错误答案）。

实测：**`errors: 8 → 0`**。

---

## 4. 产物：31 passed / 1 failed —— 失败的是 Generator 自己写的测试

```
$ cd /tmp/af-ab/clean-toy && python -m pytest -q
1 failed, 31 passed
```

与 Evaluator 的独立运行（`32 collected, 31 passed, 1 failed`）**完全一致** ——
Sensor 的可信度再次得到验证。

多对多**确实落地了**：

```
src/models/note_tag_link.py    class NoteTagLink(SQLModel, table=True)
src/models/note.py             tags: list[Tag] = Relationship(
                                   link_model=NoteTagLink,
                                   sa_relationship_kwargs={"lazy": "selectin"})
```

唯一失败的断言是 Generator 自己写的：

```python
def test_tag_name_is_unique_string() -> None:
    column = Tag.__table__.c.name
    assert isinstance(column.type, String)      # ✗ 这一行就挂了
```

实测（sqlmodel 0.0.47）：

```
AutoString 的 MRO:  AutoString → TypeDecorator → … （不含 sqlalchemy.String）
isinstance(AutoString(), String)        = False
isinstance(AutoString().impl, String)   = True     ← 真正该断言的对象
```

**实现是对的，测试的断言是错的。** 列本身完全正确
（`Column('name', AutoString(length=50), nullable=False)`）。

### 4.1 这是**连续第二次**栽在同一个模式上

上一次（批次 2）：Generator 自写的 `test_toy_repo_conventions.py` 里 4 个断言有 bug。
这一次：Generator 自写的 `test_tag.py` 里 1 个断言有 bug。

`mandatory-tests-pass` 这条标准**没有错**（交付物包含测试，测试坏了就是交付物坏了）。
但结果是：**Generator 自己写的测试质量成了终点线上的绑定约束**，
而它分不清"我的测试写错了"和"我的实现写错了"。

→ 记为**缺陷 18**，与缺陷 17 一起进「待加固」。
这不是 Harness 的判定缺陷，是**归因能力**缺陷 —— 与批次 2 发现的
「Evaluator 因果归因错得很自信」是同一个问题的两个面。

---

## 5. Rule of Two 与工具标注

`ToolRegistry.register()` 现在会**拒绝**注册：

- 在 `TOOL_ANNOTATIONS` 里没有条目的工具（未标注无法评估，沉默不能与安全同形）；
- `openWorld` 且非 `readOnly` 的工具。

标注收敛为**单一真相来源**（`annotations=` 参数已删除），
并有一条测试**真的去跑 `run_tests` / `run_lint`**，把观测到的行为与标注比对：

| 工具 | 实测行为 | 标注 |
|---|---|---|
| `ruff check` | 不创建任何文件 | `readOnlyHint: True` |
| `pytest` | 创建 `.pytest_cache/` 与 `__pycache__/`（实测新增 7 个文件） | `readOnlyHint: False` |

审计称两者"实际只读"—— 对 `run_lint` 正确，对 `run_tests` **是错的**。

---

## 6. 文档守护

README 的「已就绪但未启用」表在批次 2 之后仍写着"无表模型"，无人发现。
新增 `tests/unit/test_docs_consistency.py`（离线静态）：

1. 引用的路径必须存在；
2. 表里列出的模块**不可**从 `src/main.py` 到达 —— **这一条正是能抓住那次漂移的**；
3. `NotImplementedError` 的声明属实；
4. 文档里的仓库路径不得指向已删除的文件。

做过反证实验：把已经过时的"执行重放"行放回去，第 2、3 条立刻变红 —— 不是空转。

本批移出该表的三项：PostgreSQL 持久化、执行重放、Rule of Two 校验。
表里只剩三项真正未启用的（RAG 管线 / RAGAS Sensor / LLM-as-judge 校准）—— 这就是 5B。

---

## 7. 测试与成本

| 范围 | 数量 |
|---|---|
| 非集成全量 | **325 passed / 3 xfailed**（本批开始时 250） |
| 集成（含真实 PG） | 9 passed |

本批新增 75 个测试，分布：

| 文件 | 覆盖 |
|---|---|
| `test_tool_safety.py` | Rule of Two 拒绝注册、单一真相来源、**标注与实测行为比对** |
| `test_tool_schema.py` | schema 类型正确（未来注解陷阱的回归测试）、参数强制转换 |
| `test_trace_wiring.py` | 每节点一步、`generate` 只取本次尝试、`verdict`/`score`、summary 推导、fresh-context 隔离 |
| `test_replay.py` | 骨架口径、只读重放、**写工具绝不执行**、unavailable 不算通过、路径重定位、截断 |
| `test_docs_consistency.py` | 文档表与主链路的可达性一致性 |

本批一次真实端到端运行：**15 分 23 秒 / ¥1.7039**。其余验证零成本。
