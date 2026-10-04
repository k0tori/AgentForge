# 缺陷 16 修复与验证：replan 回滚 + Evaluator 证据通道

> 日期：2026-10-04
> 上游：`docs/gap-closure-plan-2026-10-04.md` 第 13 节
> 原始数据：`docs/validation/runs/defect16-fix-clean-2026-10-04.json`
> 模型：`deepseek-flash`

---

## 1. 修了什么

| 成因 | 修法 | 落点 |
|---|---|---|
| **① replan 在已 merge 的 codebase 上重跑** | `SprintWorkspace` 增加**任务起点快照**：首次生成前拍下 codebase（幂等）；`handle_replan` 调 `restore_origin()` 回滚 —— 删除快照之后新增的文件、还原被修改的文件、清理因此变空的目录，`.git` / `__pycache__` 等忽略路径绝不触碰。`current_sprint` / `total_sprints` 一并复位（只有在 codebase 真的干净时，"从 Sprint 1 重来"才成立） | `harness/workspace.py`、`workflow/edges.py` |
| **② Evaluator 只能看增量，看不到产物** | 新增 `build_state_digest()`：列出 workspace 里全部源文件（**清单始终完整**），正文按文件省略并显式标注。Evaluator 的 prompt 增加 `=== CURRENT FILES ===` 区块与一段说明：**"diff 为空不等于未实现"** | `harness/evaluation/fresh_context.py`、`agents/evaluator.py`、`agents/prompts/evaluator.py` |

新增 12 个测试（快照/回滚语义、目录清理、忽略路径保护、状态摘要），全量 **151 passed / 3 xfailed**。

---

## 2. 真实运行验证：两个机制都生效了

同任务、同模型、同 pre-Tag 基线。本次运行：**17 分 34 秒 / ¥1.5353 / 1,357,557 tokens**。

### ① 回滚在真实运行中触发了

```
codebase_rolled_back = True
replan_count         = 1
replan_reason        = "The previous attempt completed 0 file writes and its tool
                        loop stopped because of: iteration_budget."
```

trace 里可以直接看到：replan 之后 Generator **重新从 Sprint 1 开始写**（`src/models/tag.py`
等文件在 replan 后被重新创建），而不是在一个已经完成的 codebase 上空转。

### ② Evaluator 的证据质量发生了质变

这是本次最直观的收获。对比同一个 Sprint 的判定证据：

**修复前**（只能看 diff，越界即"不存在"）：
> "No `src/models/tag.py` appears in the diff."
> "The code_diff is empty (no changes). Cannot be satisfied."

**修复后**（能看到当前状态，判定绑定到独立测试结果）：
> "Routes `POST /api/v1/notes/{note_id}/tags/{tag_id}` and `POST /api/v1/notes/{note_id}/tags/`
> **exist in `src/routers/note.py` and call `note_service.attach_tag`, so the wiring is present.**
> However my independent run of the full suite is **1 passed / 33 failed (exit code 1)**.
> … Criterion not satisfied."

它现在会**区分"结构在不在"和"运行时行不行"**，并且把结论落在独立 Sensor 的结果上 ——
这正是 Default-FAIL 想要的证据形态。

### ③ Harness 正确拒绝了坏代码

Sprint 4 的产出让整个测试套件变红（`1 passed / 33 failed`），Evaluator 判 FAIL，
**这份代码没有被 merge**。运行结束后 codebase 是健康的：

```
/tmp/af-f16/clean-toy  →  23 passed
```

`generator_stuck = False`、`writes_completed = 1` —— Generator 没有死锁，它在真干活、真失败。

### ④ 进度

| | 批次 4-prime | 批次 4b | 批次 4c（本次） |
|---|---|---|---|
| 到达的 Sprint | 1 | 3（阶段一 4） | **4 / 5** |
| codebase 状态 | 无产物 | 34 passed | **23 passed（健康）** |
| Evaluator 证据 | 靠文本边界 | 引用 diff 清单 | **引用当前代码 + 独立测试结果** |

---

## 3. 剩下的失败是真实的能力/环境限制，不是 harness 缺陷

Evaluator 在 Sprint 4 的判定里写得很准：

> "the entire suite is red (33 failures, including unrelated user/note/tag tests),
> which is the signature of a **broken mapper/table-creation setup** triggered by the
> new relationship wiring."

trace 也印证：Sprint 3 刚接上多对多关系，`run_tests` 立刻从 `43 passed / 2 failed`
掉到 `6 passed / 39 failed`；随后 Generator 自己写了 `tests/test_debug_mappers.py`
和 `tests/test_zz_debug_mapper.py` —— **它知道 mapper 坏了，但修不好**。

### 环境侧的确切原因（零成本实验，四种写法实测）

在 sqlmodel 0.0.47 + sqlalchemy 2.0.54 下：

| 多对多写法 | 结果 |
|---|---|
| Core `Table(...)` + `Relationship(link_model=X)` | ❌ `TypeError: Boolean value of this clause is not defined` |
| Core `Table(...)` + `link_model` + `sa_relationship_kwargs` | ❌ 同上 |
| **`class Link(SQLModel, table=True)` + `Relationship(link_model=Link)`** | ✅ 可用 |
| **`class Link(SQLModel, table=True)` + `link_model` + `sa_relationship_kwargs`** | ✅ 可用 |

**关键在链接表是 Core `Table` 还是 `SQLModel` 类**，不在 `sa_relationship_kwargs`。
而 Generator 反复选择前者，于是整个 mapper 配置失败、全套测试一起红。

（顺带修正一条此前记错的结论：之前我把差异归因到 `sa_relationship_kwargs`，
是因为两次对照实验同时换掉了两个变量。这次单变量重测才定位准确。）

### 结论

**Harness 现在的表现是对的**：多 Sprint 会推进、证据链是硬的、坏代码被拒绝、失败原因被准确描述。
卡住的是 Generator 在"这个库版本的冷门写法"上的知识 —— 这件事和 Harness 工程质量无关。

### 建议（三选一）

| 方案 | 做法 | 评价 |
|---|---|---|
| **A（推荐）** | 在 `toy-repo/CONVENTIONS.md` 里写明本项目采用的 ORM 惯用法（链接表用 `SQLModel` 类） | Guide 层本来就是这个用途。真实项目也会记录这类约定，且不改变任务的工程难度 |
| B | 给 toy-repo 钉一个 `Table` 写法可用的 sqlmodel 版本 | 消除陷阱，但换版本可能引入别的问题 |
| C | 接受现状，把这次运行作为"Harness 正确拒绝坏代码"的案例归档 | 诚实，但 demo 始终跑不到 PASS |

**不建议**继续调 `MAX_ITERATIONS` 或换模型 —— 证据指向的是库写法陷阱，不是预算或模型能力。

---

## 4. 明确没修的

| 项 | 状态 |
|---|---|
| 中间 Sprint 的强制标准 | 目前只挂在**最后一个** Sprint（"测试通过 / 应用可导入"是完成闸门）。理论上中间 Sprint 可能 merge 一份把套件搞红的代码；本次运行未发生（坏代码被拒），暂不改 |
| 缺陷 4/5/6/7/8 | 未修 |
| 缺陷 9：PostgreSQL 空壳 | 未修（P0，批次 2 范围） |
| Generator 读得过多 | 未修。本次 211 次 `read_file` / 33 次 `write_file` |

---

## 5. 复现

```bash
git -C <repo> archive a18576d toy-repo | tar -x -C /tmp/af-f16
mv /tmp/af-f16/toy-repo /tmp/af-f16/clean-toy
for f in user note; do
  git -C <repo> show HEAD:toy-repo/src/models/$f.py > /tmp/af-f16/clean-toy/src/models/$f.py
done
python scripts/run_demo.py --codebase /tmp/af-f16/clean-toy --out /tmp/af-f16/out/r.json
```

输出写 `/tmp` 再手动拷回 —— `sync-to-wsl.sh` 是 `rsync --delete`，WSL 侧新建的文件会被下次同步删掉。
