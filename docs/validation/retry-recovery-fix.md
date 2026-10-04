# Generator retry 恢复机制：修复与验证（批次 4-prime）

> 日期：2026-10-04
> 上游：`docs/gap-closure-plan-2026-10-04.md` 第 11 节（缺陷 2 / 3 / 13 / 14）
> 原始数据：`docs/validation/runs/*.json`

---

## 1. 修了什么

| 缺陷 | 修法 | 落点 |
|---|---|---|
| **14** Generator retry 只读死循环 | `LoopController.reset_for_new_loop()`：每次尝试独立。重复计数不再跨 retry 累积 —— **这正是死锁根因**：第 1 次尝试合法的读取，到第 3 次尝试时已被永久 `BLOCKED`，Generator 连要修的文件都读不了 | `harness/loop/controller.py` |
| **2** `BLOCKED` 无强制力 | `write_file` 加入 `NEVER_BLOCK_TOOLS`（屏蔽写 = 保证零进展）；`_blocked_message()` 带出具体工具名与三条明确出路 | 同上 + `agents/generator.py` |
| **3** 循环状态跨 Sprint 累积 | `reset_for_new_loop()` 同时重置超时时钟（原来从 agent 构造时起算，不是本次尝试）与 token 基线 | `harness/loop/controller.py` |
| **13** `execution_trace` 覆盖而非累积 | 改为累积；新增的 Generator 内部诊断字段同步加入 `fresh_context.py` 的 `forbidden_keys`，确保绝不进入 Evaluator 视野 | `agents/generator.py`、`harness/evaluation/fresh_context.py` |
| **新增 15** 合同缺"代码能不能跑"的标准 → **虚假 PASS** | Planner 侧 `MANDATORY_CRITERIA` 闸门；Evaluator 侧 Sensor 摘要补 `exit_code` 并在非 0/1 时警告 | `agents/planner.py`、`agents/evaluator.py` |

**新增机制：`replan` 边。** Generator 卡死（本次尝试 0 次写入）不再盲目重试，而是回退 Planner 换方案：

```
plan → generate → evaluate → ┬─ end（全部 PASS）
                             ├─ generate（FAIL，还有重试额度）
                             ├─ replan（卡死，且重规划额度未用尽）→ plan
                             └─ escalate（额度用尽）
```

路由仍然只看 Contract 级二元状态；`generator_stuck` 是**机制信号**（"这次一次都没写"），不是分数，
也不参与 PASS/FAIL 判定 —— 硬约束 3 未被破坏（`test_all_pass_wins_over_stuck_flag` 钉住了这点）。

**循环不再静默结束。** 每次尝试都会记录 `loop_stop_reason`（`final_response` / `iteration_budget` /
`token_budget` / `timeout` / `stuck`）、`writes_completed`、`generator_stuck`。此前这三个条件
哪个先触发完全看不出来。

---

## 2. 测试

- 新增 23 个测试：`tests/unit/test_generator_stall.py`（4）、`tests/unit/test_planner_contract.py`（8）、
  `tests/unit/test_loop_controller.py`（+5）、`tests/unit/test_edges.py`（+5）、mock 补齐（1 处集成测试修复）
- 全量：**121 passed, 3 xfailed**（本批次开始时是 100 passed）

其中 `test_read_only_loop_stops_early_and_reports_stuck` 直接复现缺陷 14 的现场：
一个只读不写的假 LLM 驱动 Generator，断言它在 `repeat_threshold + stuck_block_threshold`
次迭代内早停、`loop_stop_reason == "stuck"`、且**没有**耗尽 `MAX_ITERATIONS`。

---

## 3. 真实运行验证（三次运行对比）

同一个任务、同一模型（`deepseek-v4-flash`）、同一 pre-Tag 基线，唯一变量是代码版本：

| | ① 修复前 | ② 修复后（无闸门） | ③ 修复后（有闸门） |
|---|---|---|---|
| final_verdict | FAIL | **PASS** | FAIL |
| retry_count | 3 | **0** | 3 |
| replan_count | — | 0 | **1** |
| 最后一次尝试的写入数 | **0** | **7** | 0 |
| generator_stuck | — | False | True |
| trace 条目 | 33 | 36 | 119 |
| 工具调用构成 | read 22 / list 5 / search 5 / **write 0** | read 21 / list 4 / search 2 / **write 7** | read 77 / search 22 / list 13 / **write 5** |
| token | 439,294 | **159,830** | 471,649 |
| 成本 | ¥0.4844 | **¥0.1792** | ¥0.5324 |
| 耗时 | ~5 min | **1m22s** | 5m35s |
| 产物是否真能跑 | — | ❌ 连 import 都过不了 | ❌ 0 passed / 16 failed |

### 结论 1：缺陷 14 的修复有效

② vs ①：**一次通过，无重试无重规划，7 次写入，成本降 63%，耗时降 84%。**
只读死锁确实消失了 —— 这是本次修复的直接目标，达成了。

### 结论 2：闸门有效 —— 虚假 PASS 被消除

② 那次 PASS 是**假的**：合并后的代码 `ImportError`，而 Evaluator 逐条判 PASS。
原因见结论 3 之后的「缺陷 15」。③ 加上闸门后，同样的产出得到的是
`mandatory-tests-pass: FAIL（Passed 0, Failed 16, exit code 1）` 与
`mandatory-app-runs: FAIL`，`final_verdict = FAIL`，**没有合并任何东西**。

同时 `replan` 边第一次在真实运行中触发（`replan_count = 1`）。

---

## 4. 但 demo 仍然不可复现 —— 而且现在知道真正的原因了

这是本次验证最有价值的产出。看 ③ 那次运行的 plan：

```
{'id': 1, 'description': 'Create the Tag SQLModel ... and wire the many-to-many relationship into Note'}
{'id': 2, 'description': 'Add the Tag request/response Pydantic schemas ...'}
{'id': 3, 'description': 'Implement Tag service functions ...'}
{'id': 4, 'description': 'Add the Tag router ... and register it in the application'}
{'id': 5, 'description': 'Add endpoints on the Note resource to attach and detach tags ...'}
```

**5 个 Sprint。而 Generator 只执行 Sprint 1**（`current_sprint` 恒为 1，缺陷 1）。
结果是：

- 它**正确完成了 Sprint 1 的工作** —— c1~c4（模型 / 字段 / 关联表 / Note relationship）全部 PASS
- 然后它继续读了 4 次尝试、77 次 `read_file`，因为它看到合同里 c5~c10 还是 FAIL，
  却**没有办法在 Sprint 1 的范围内满足它们**
- 合同是**全局**的（覆盖全部 5 个 Sprint），而执行是**单个 Sprint** 的 —— 这两者不一致

所以真正卡住 demo 的不是模型能力、不是 token 预算、也不是 iteration 预算，而是
**缺陷 1：多 Sprint 推进未实现**，叠加**合同没有按 Sprint 分片**。

对照 ② 那次能写出全部 7 个文件，说明当 Planner 恰好只拆出 1 个 Sprint 时任务就能完成 ——
**这是一个概率问题，不是能力问题**。同一模型、同一任务，Plan 拆成几段决定了成败。

### 因此下一批应该做什么

不是继续调 `MAX_ITERATIONS`，也不是换模型，而是：

1. **让合同按 Sprint 分片**（每个 Sprint 一份 contract，Evaluator 只评估当前 Sprint 的合同）
2. **实现 `current_sprint` 递增**（缺陷 1），让 Sprint 2~5 真的会被执行

这两件事是同一个改动的两面，也是批次 6 消融实验能否成立的前置条件。

---

## 5. 明确没修的

| 项 | 状态 |
|---|---|
| 缺陷 1：多 Sprint 推进 | **未修 —— 已确认为 demo 不可复现的真正原因** |
| 缺陷 4：`RepeatDetector` 死代码 | 未修 |
| 缺陷 7：`readOnlyHint` 不准 | 未修 |
| 缺陷 8：Rule of Two 未接入注册链路 | 未修 |
| 缺陷 12：Evaluator 的 `code_diff` 被截断（8000 字符） | 未修，批次 3 |
| Generator 读得过多（77 读 / 5 写） | 未修，观察项 —— 但可能是"合同与 Sprint 不一致"的**症状**而非病因 |
| 产物的 sqlmodel 写法问题 | 未修。`Relationship(link_model=X, sa_relationship_kwargs={...})` 在 sqlmodel 0.0.47 下直接抛 `TypeError`；不带 `sa_relationship_kwargs` 则正常。这是环境/库的问题，但 Generator 会踩 |

---

## 6. 复现

```bash
# fixture：pre-Tag 的 toy-repo（a18576d）+ tz 修复
git -C <repo> archive a18576d toy-repo | tar -x -C /tmp/af-guard
mv /tmp/af-guard/toy-repo /tmp/af-guard/clean-toy
for f in user note; do
  git -C <repo> show HEAD:toy-repo/src/models/$f.py > /tmp/af-guard/clean-toy/src/models/$f.py
done

# 运行
python scripts/run_demo.py --codebase /tmp/af-guard/clean-toy --out /tmp/af-guard/out/with-guard.json
```

输出写到 `/tmp` 再手动拷回 —— `sync-to-wsl.sh` 是 `rsync --delete`，WSL 侧新建的文件会被下次同步删掉。
