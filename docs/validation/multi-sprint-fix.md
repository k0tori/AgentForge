# 多 Sprint 推进 + diff 呈现：修复与验证（批次 4b）

> 日期：2026-10-04
> 上游：`docs/gap-closure-plan-2026-10-04.md` 第 12 节（缺陷 1 + 缺陷 12）
> 原始数据：`docs/validation/runs/multi-sprint-final-2026-10-04.json`

---

## 1. 修了什么

| 缺陷 | 修法 | 落点 |
|---|---|---|
| **1** 多 Sprint 推进未实现 + 合同是全局的 | 验收标准改为**按 Sprint 分片**（挂在 `Step.criteria`，`sprint_contract` 只描述当前 Sprint）；新增 `next_sprint` 节点推进 `current_sprint` 并装载下一个 Sprint 的标准；每个 Sprint PASS 都 merge 作为检查点 | `workflow/state.py`、`agents/planner.py`、`workflow/edges.py`、`workflow/graph.py` |
| **12** diff 被截断 → 把"我看不到"说成"文件不存在" | diff 前置 `=== CHANGED FILES (N) ===` 清单；截断改为**按文件省略**并标注 `[ELIDED: … 这个文件确实被改了]`；预算 8000 → 24000 | `harness/evaluation/fresh_context.py`、`agents/generator.py`、`agents/evaluator.py` |
| **新增** 空合同 = 立即 PASS | `all([])` 为 True，空合同会直接路由到 `end` 并 merge 任意产出。现在显式走 `escalate` | `workflow/edges.py` |
| 配套 | Sprint id 归一化为 1..N 并重映射 dependencies（否则 Generator 匹配不到 step，静默用通用目标）；Planner 未给出分片标准时**收敛为单 Sprint**（空合同在构造上不可满足）；Evaluator 的 prompt 告知当前是第几个 Sprint，避免拿后续 Sprint 的要求判当前 Sprint | 同上 |

**测试**：新增 24 个，全量 **139 passed, 3 xfailed**。

---

## 2. 真实运行验证：多 Sprint 推进确实工作了

同任务、同模型、同 pre-Tag 基线，与修复前对比：

| | 修复前（批次 4-prime） | 修复后（批次 4b） |
|---|---|---|
| 到达的 Sprint | **永远停在 1** | **推进到 Sprint 4**（阶段一） |
| codebase 最终状态 | 无产物 | models/schemas/services/routers 的 Tag 实现**全部 merge 落盘** |
| codebase 测试 | — | **34 passed** |
| trace 条目 | 33 | 343 |
| 成本 | ¥0.4844 | ¥1.4454 |

**最关键的一条：`/tmp/af-final/clean-toy` 里现在有一份能跑通的 Tag 实现，34 个测试全过。**
这是这个 demo 第一次真正产出可用产物 —— 尽管运行的 `final_verdict` 是 FAIL。

### diff 清单也生效了

Evaluator 的判定证据现在直接引用清单，而不是靠"我看到哪里为止"：

> "The diff manifest contains only `src/main.py`, `tests/conftest.py`, `tests/test_tag.py`
> and `tests/test_tag_openapi.py`."

这正是缺陷 12 的修复想要的效果：Evaluator 的结论建立在**权威清单**上，而不是文本在哪里被截断。

---

## 3. 但运行仍然 FAIL —— 新缺陷 16

最终状态是 `Sprint 3/5` FAIL，`replan_count = 1`。trace 还原出的真实时间线：

```
阶段一：sprint 1 写入 models+schemas  → PASS → merge
        sprint 2 写入 services       → PASS → merge
        sprint 3 写入 routers+main   → PASS → merge
        sprint 4 写入 note_tag 关联   → PASS → merge
        （到这里 codebase 已经有完整可跑的实现了）
        sprint 5 某处失败 → 触发 replan（replan_count=1）

阶段二：replan 丢弃工作区，重新规划，current_sprint 被重置为 1
        sprint 1 重写 models/schemas → 内容与 codebase 中已有的完全相同 → diff 为空
        sprint 2 重写 services      → 同上
        sprint 3 重写 routers/main  → 同上 → 0 次有效变更 → stuck → escalate
```

**缺陷 16：replan 之后，codebase 里仍保留着已经 merge 的前序成果，而 Planner 会把
`current_sprint` 重置为 1。** 于是 Sprint 1 在一个"已经完成"的 codebase 上重跑：

- Generator 重写了内容完全相同的文件 → **diff 为空**
- Evaluator 看不到任何证据 → Default-FAIL 把标准全部卡在 FAIL
- 反馈告诉 Generator"router 不存在"—— 而它明明存在（只是没产生 diff）

**"没有证据"被当成了"没有实现"。** 这和缺陷 12 是同一个家族的问题：
Default-FAIL 要求"有证据才能翻 PASS"，但当正确实现已经存在于 codebase 中、
只是没产生 diff 时，**证据无从产生**。规则本身把这种情况判成了失败。

两处独立成因，都真实存在：

1. **`handle_replan` 重置 `retry_count` 但保留 `current_sprint`，而 `PlannerAgent.execute`
   无条件返回 `current_sprint: 1`** —— 于是 replan 把 Sprint 指针倒回了 1，
   而 codebase 已经前进了 4 个 Sprint。
2. **Evaluator 只能看到 diff，看不到当前状态** —— 任何涉及"已经存在的文件"的验收标准，
   在 diff 为空时都无法被验证。

---

## 4. 修复方向（两种，成本不同）

### 方向 A：让 Evaluator 看到当前状态，而不只是增量

Evaluator 的职责是"对照合同核验产物"。产物就在 `sprint_workspace` 里，
它完全可以直接读 —— 现在它只读 `CONVENTIONS.md`。
加一段"当前相关文件内容"（`src/` 下的文件，带清单 + 按文件省略），
让"文件已存在且正确"也能成为证据。

- 优点：直接消除"无 diff 即无证据"的死角；对**所有** Sprint 都成立，不只在 replan 之后
- 代价：每次评估的 token 上升（本次 evaluator 已用 100k tokens）

### 方向 B：让 replan 不破坏已 merge 的成果

replan 的语义是"方案错了，重来"。但一旦有 Sprint 已经 merge，"重来"就需要
把 codebase 一并回滚，否则重跑必然与已有成果冲突。

- 做法 1：任务开始时给 codebase 打快照，replan 时回滚到快照
- 做法 2：**有 Sprint 已 merge 之后不再允许 replan**，直接 escalate（诚实地报告卡住）
- 做法 3：replan 只重规划"当前及之后的 Sprint"（增量重规划），保留已完成部分

方向 A 修的是"证据通道"，方向 B 修的是"replan 的语义边界"。**建议先做 A**，
因为 A 是 B 的前置：只要 Evaluator 能看到当前状态，B 的问题就不会表现为假失败。

---

## 5. 明确没修的

| 项 | 状态 |
|---|---|
| **缺陷 16**：replan 与已 merge 成果的交互 + Evaluator 只能看 diff | **未修 —— 已确认为当前唯一阻塞点** |
| Generator 读得过多 | 未修。本次 207 次 `read_file` / 29 次 `write_file`；1.17M tokens |
| 缺陷 4：`RepeatDetector` 死代码 | 未修 |
| 缺陷 7：`readOnlyHint` 不准 | 未修 |
| 缺陷 8：Rule of Two 未接入注册链路 | 未修 |
| 产物的 sqlmodel `link_model` + `sa_relationship_kwargs` 兼容问题 | 未修（环境/库问题） |

---

## 6. 成本提醒

本次完整验证运行：**14 分 52 秒 / ¥1.4454 / 1,280,810 tokens**
（planner 7,644；generator 1,172,371；evaluator 100,795）。

多 Sprint 意味着成倍的真实 API 调用：5 个 Sprint × 每个 1~4 次尝试 ×
每次 10 个 iteration。**每次端到端验证都是这个量级**，建议在验证前确认预算。

降低单次成本的办法（未验证，仅作参考）：临时把 `MAX_SPRINTS` 调到 2 跑一个
小规模验证；或先把 Generator 的读取行为收敛（207 次读 vs 29 次写）。
