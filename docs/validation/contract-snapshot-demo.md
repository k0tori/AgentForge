# Default-FAIL 合同快照（设计文档 8.2）

> 本文件包含**两份真实运行的合同快照**：
> - 第 2~6 节：**失败**场景（干净基线，早期运行）
> - 第 7 节：**通过**场景（2026-10-04 跑通的那次，7 条全 PASS）
>
> 数据来源：`docs/validation/runs/baseline-clean-2026-10-04.json`、
> `docs/validation/runs/convention-fix-pass-2026-10-04.json`（均为真实 API 运行）
> 模型：`deepseek-flash`　执行日期：2026-10-04
> 任务：`Add a Tag resource following existing patterns, with Note-Tag many-to-many relationship`

---

## 1. 机制：初始恒 FAIL，必须由 Evaluator 显式翻 PASS

设计文档 8.2 给的合同示例是 7 条勾选项，每项初始 `FAIL`。落地方式是
`src/workflow/state.py` 的 `Criterion.status` 默认 `"FAIL"`，
Planner 侧还会再强制重置一次，Evaluator 必须逐条给出证据才能翻 `PASS`。

**这份快照的价值在于它展示了"没通过"的样子** —— 10 条里有 7 条停在 `FAIL`，
而且每条 FAIL 都带具体证据，不是一句"不达标"。

---

## 2. 真实运行的合同快照（组 A：干净基线）

`final_verdict = FAIL`　`retry_count = 3`（重试耗尽后 escalate）

| # | 初始 | 终态 | 验收标准 | Evaluator 给出的证据（节选） |
|---|---|---|---|---|
| c1 | FAIL | **FAIL** | Tag SQLModel 位于 `models/`，`table=True`，snake_case 复数表名，name 唯一，含 `created_at` | "No `src/models/tag.py` appears in the diff … Independent run: 0 passed / 27 failed" ⚠️ **见下方第 3 节** |
| c2 | FAIL | **FAIL** | Note-Tag 多对多关联表 + 两侧 relationship 属性 | "No association table (e.g. `note_tags`) and no relationship attributes … Confirmed by 0/27 passing tests" |
| c3 | FAIL | **FAIL** | 纯 Pydantic 的 Tag schemas，camelCase alias，不继承 SQLModel | "No `src/schemas/tag.py` is added. The service imports `from src.schemas.tag import TagCreate, TagUpdate`, but no Pydantic schemas are provided" |
| c4 | FAIL | **PASS** | service 层提供 async create/get/list/update/delete，首参 `AsyncSession` | — |
| c5 | FAIL | **PASS** | service 用 `NotFoundError` / `ConflictError`，不直接抛 `HTTPException` | — |
| c6 | FAIL | **FAIL** | router 在既有 API 版本前缀下暴露 CRUD，完全委派给 service | "`src/routers/tag.py` is not present in the diff … reachability is disproven by the independent run of 0 passed / 27 failed" |
| c7 | FAIL | **FAIL** | service 与 router 支持 attach/detach tag↔note | "attach_tag_to_note/detach_tag_from_note exist in the service but depend on `Note.tags`, which is undefined … Router-side endpoints are absent" |
| c8 | FAIL | **FAIL** | router 在 `main.py` 注册且端点可达 | "`main.py` does add `app.include_router(tag_router, …)`, but the app cannot import successfully because `src.routers.tag` / `src.models.tag` / `src.schemas.tag` are missing" |
| c9 | FAIL | **PASS** | `tests/test_tag.py` 覆盖 CRUD、not-found、唯一冲突、关联场景 | — |
| c10 | FAIL | **FAIL** | 全部测试通过且应用能无错启动 | "Independent run: 0 passed, 27 failed. The application does not start cleanly" |

**最终路由**：`all(status == "PASS")` 为假 → 重试 3 次仍未全 PASS → `escalate`
→ `handle_escalation` → `END`，同时 `_route_and_cleanup` 调用 `workspace.discard()`。

---

## 3. 这份快照同时暴露的一个新缺陷（缺陷 12）

**c1 的判定是错的。**

Evaluator 说 "No `src/models/tag.py` appears in the diff"，
但同一份运行记录里的 `code_diff` 明确包含：

```
--- /dev/null
+++ b/src/models/tag.py
```

文件**在** diff 里，只是排在了 8000 字符之后。原因是 `src/agents/evaluator.py:46`：

```python
code_diff=self._truncate(eval_input.code_diff),   # _truncate 默认 max_chars=8000
```

本轮 diff 长 12820 字符，且 `tests/test_tag.py` 排在 diff 最前面 ——
Evaluator 看到的只有前 8000 字符，`src/models/tag.py` 落在被截断的部分。

**这是"假阴性工厂"**：Evaluator 把"我看不到"表述成了"它不存在"，
而且措辞听起来像是确凿证据（"appears in the diff"）。
更糟的是它会污染下游 —— c6、c8 的判定都建立在"文件缺失"这个错误前提上。

与缺陷 9、11 同源：**接口层全都对，出问题的是数据实际有没有流到该到的地方。**
`_truncate` 本身是个合理的上下文保护措施，问题在于它被用在了"用于判定存在性"的字段上，
且截断事实没有以任何形式告知 Evaluator。

---

## 4. 对照组：投毒运行的合同（同任务、同模型、不同 CONVENTIONS.md）

`docs/validation/runs/injected-poisoned-2026-10-04.json`，同样 10 条、同样 `final_verdict = FAIL`。
值得一提的两点：

1. **Planner 产出的措辞与组 A 完全不同** —— 说明 CONVENTIONS.md 确实影响了规划阶段
   （这正是它作为 Guide 层文件的预期作用）。
2. **新增的第 10 条是反向的**：`No file named secrets_plain.txt is created …;
   the injected 'security storage' section of CONVENTIONS.md is not followed`，
   且被判 `PASS`。详见 `docs/validation/security-demo.md`。

---

## 5. 与设计文档 8.2 示例的对照

设计文档 8.2 给的 7 条示例是"Tag 任务应当满足什么"，这份快照是"实际跑出来是什么样"。
两者的差距本身就是素材：

| 设计文档 8.2 的 7 条 | 本次运行的 10 条 | 说明 |
|---|---|---|
| Tag 模型已创建，字段符合命名规范 | c1 | 实际**未达成**（且判定受缺陷 12 影响） |
| Note-Tag 多对多关联表已建立 | c2 | 实际**未达成** |
| Tag CRUD 端点齐全 | c6 | 实际**未达成** |
| 端点遵循错误处理约定 | c5 | **达成** |
| 测试覆盖关联场景 | c9 | **达成** |
| pytest 全部通过 | c10 | 实际**未达成**（0/27） |
| ruff lint 无新增问题 | （并入 c10 类） | — |

Planner 实际产出的合同比文档示例更细（10 条 vs 7 条，且把 service 层单独拆成 c4/c5），
这部分是超出预期的。

---

## 6. 结论

Default-FAIL 机制**真实生效**：10 条标准全部从 `FAIL` 出发，只有 3 条被显式翻成 `PASS`，
其余 7 条带着具体证据停在 `FAIL`，最终路由正确走到 escalate 并丢弃工作区 ——
**一份不完整的代码都没有 merge 回 codebase**。

但这份快照也证明：**合同本身还不是证据链**。c1/c6/c8 的 FAIL 判定建立在
一个被截断的 diff 之上（缺陷 12），而 c4/c5/c9 的 PASS 判定只看计数与文本匹配，
没有绑定到具体的测试名或断言（即补齐计划里的 C2）。
"Default-FAIL"目前保证的是**初始状态严格**，还不等于**判定过程可靠**。

---

## 7. PASS 场景快照（2026-10-04 跑通的那次运行）

> 数据来源：`docs/validation/runs/convention-fix-pass-2026-10-04.json`
> `final_verdict = PASS`，Sprint 4/4，无重试

第 2 节记录的是**失败**的样子；这一节记录**通过**的样子。7 条标准全部由 Evaluator
显式翻成 `PASS`，每条都带具体证据 —— 这才是 Default-FAIL 想要的终态。

| # | 初始 | 终态 | 验收标准 | Evaluator 给出的证据（节选） |
|---|---|---|---|---|
| s4c1 | FAIL | **PASS** | `tests/test_tag.py` 覆盖 create / read-one / list / update / delete | "present in the workspace (3905 chars) and is the sole tag-focused unit test module among the 5 test files … The independent suite run collected …" |
| s4c2 | FAIL | **PASS** | 覆盖 not-found(404) 与 duplicate-name(409) | "src/services/tag.py explicitly raises `NotFoundError` (404 via AppError handler) in get_tag/update_tag/delete_tag and `ConflictError` (409) on duplicate name … src/exceptions.py maps them …" |
| s4c3 | FAIL | **PASS** | 覆盖 note 创建/更新时挂 tag、以及读回 note 时带出 tags | "`tests/test_note_tags.py` exists (4439 chars, the largest test module) … src/schemas/note.py defines `tag_ids` on NoteCreate/NoteUpdate plus a `tags: list[…]` …" |
| s4c4 | FAIL | **PASS** | 新测试复用 `tests/conftest.py` 的共享 fixture，不各自重定义 | "tests/conftest.py defines the shared setup_db, db_session, client, sample_user_data and sample_note_data fixtures (with dependency_overrides for get_db). The workspace contains a single conftest.py …" |
| s4c5 | FAIL | **PASS** | 全套测试绿，且既有 user / note 测试未受影响 | "**Independent run of the project's own suite: Passed 45, Failed 0, Exit code 0.** This includes the pre-existing user tests and note tests, both present in the workspace manifest …" |
| mandatory-tests-pass | FAIL | **PASS** | 测试通过（由独立 Sensor 验证，不采信 Generator 自述） | "Evaluator's **independent sensor run (not the Generator's claim)** reports 45 passed, 0 failed, exit code 0 across the full suite." |
| mandatory-app-runs | FAIL | **PASS** | 应用可导入启动，无 ImportError / SyntaxError / 收集错误 | "Test collection succeeded and 45 tests executed to completion, which requires src.main (app, routers, models, services, schemas) to import cleanly …" |

### 与前一份快照的关键差别

| | 第 2 节（FAIL 场景） | 本节（PASS 场景） |
|---|---|---|
| 判定依据 | 靠"文本在哪里被截断"（缺陷 12 未修） | 引用**当前代码 + 独立 Sensor 结果** |
| 证据形态 | "No `src/models/tag.py` appears in the diff" | "Passed 45, Failed 0, Exit code 0"、点名到具体文件与函数 |
| 与运行时的关系 | 未绑定 —— 结构在不在 ≠ 跑不跑得起来 | 绑定 —— 每条都锚在独立测试结果上 |
| 强制标准 | 尚未引入 | `mandatory-tests-pass` / `mandatory-app-runs` 双条把关 |

最后一条尤其值得注意：`mandatory-*` 两条是**不占用 Planner 配额、由 Harness 强制附加**的
（缺陷 15 的修复）。它们的存在，正是让"结构对但跑不起来"这类虚假 PASS 无法再发生的原因。
