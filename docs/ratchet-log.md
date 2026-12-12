# 棘轮日志（Ratchet Log）

> 设计依据：`AgentForge_项目设计文档_v1.1.md` 第 8.1 节。
> 格式：`日期 | 发现的问题 | 加固方式（Guide / Sensor / Hook） | 加固后的具体内容`
>
> **棘轮原则**：每发现一次错误模式，就把它工程化进系统 —— 让同一个坑第二次踩不到。
> 这份日志是**过程记录**，不是成果汇报：写的是"我们踩了什么、于是改了什么机制"，
> 而不是"我们做了什么功能"。
>
> **关于回填**：本文件建立于 2026-10-04。2026-10-04 之前的事件属于**事后回填**，
> 日期取事件实际发生的日期，并在备注里标注来源文档。
> 这不是设计文档要求的"持续记录"——真正的持续记录从 2026-10-04 起。
> 之所以如实标注，是因为一份声称"全程实时记录"、实则事后补写的日志，
> 恰恰违背了这个项目自己的原则。

---

## 日志

| 日期 | 发现的问题 | 加固方式 | 加固后的具体内容 | 来源 |
|---|---|---|---|---|
| 2026-06-24 | 初版实现自评：Evaluation 层仅 70%、API 层 40%、测试 50%，核心模块虽 95%+ 但整体可用性不足 | Guide | 产出首份结构化自评报告，把"完成度"从感觉变成逐模块打分 | `docs/project-review-2026-06-24.md` |
| 2026-06-26 | **Evaluator 的计算型 Sensor 测的不是 Generator 写的代码** —— `run_tests` 永远跑原始 codebase。自评完全漏掉（接口都对、单测都过，但跨模块数据流从未被验证） | **Hook + Sensor** | 新建 `SprintWorkspace` 类统一 seed/merge/discard 生命周期；`AgentState` 增加 `sprint_workspace` 字段；`EvaluatorAgent._run_sensors` 改测 `sprint_workspace`，**缺失时直接 raise**（禁止回退到 `codebase_path`） | `docs/external-review-2026-06-26.md` |
| 2026-06-26 | Generator 写的代码从未路径回到 codebase：PASS 也不 merge，escalate 也不 discard，工作目录无人负责 | Hook | `SprintWorkspace` 生命周期 + `graph.py::_route_and_cleanup` 把"路由决策"与"工作区清理"绑定在同一处 | 同上 |
| 2026-06-26 | Generator 工具注册断层：`code_ops` 不在依赖链上，registry 为空，LLM 拿不到工具 schema | Hook | `graph.py` 顶部显式 `import src.tools.*`，保证注册先于任何 `to_langchain_tools()` | 同上 |
| 2026-06-26 | Token 预算计费错误：跨 agent 累计，导致预算被错误耗尽 | Sensor | `LoopController.reset_token_baseline` 在每个 loop 前重置基线，预算衡量**本次 loop** 的消耗 | 同上 |
| 2026-06-26 | `_compute_diff` 输出全量而非增量，Evaluator 看到的是整份文件 | Sensor | 重写为真正的 unified diff | 同上 |
| 2026-06-26 | **Retry 冲掉上一轮代码**：每次重试都从零重写，上一轮做对的部分也被抹掉 | Guide | `SprintWorkspace.create(force_reseed=retry_count == 0)`：仅首次 reseed；retry 保留上轮代码做定点修复 | 同上 |
| 2026-06-26 | Generator 在 retry 时不知道哪些已经通过，容易把对的部分也改坏 | Guide | `eval_feedback` **必须包含 PASS 条目**，明确告诉 Generator"这些已通过、别破坏" | 同上 |
| 2026-06-26 | 相对路径越界：Generator 用相对路径写文件，`pre_write_hook` 判定越界而拒绝 | Hook | `GeneratorAgent._resolve_tool_paths` 先把相对路径映射到 sprint workspace | 同上 |
| 2026-06-26 | 死代码 `_post_evaluate` + 测试路径错误 | Guide | 删除死代码，修正测试路径 | 同上 |
| 2026-06-28 | 全链路逐条追踪（API → Plan → Generate → Evaluate → 路由 → 返回）后，记录 8 项结构性缺陷：多 Sprint 未实现、重复检测无强制力、LoopController 状态跨 Sprint 累积、`RepeatDetector` 死代码、`TraceCollector` 未接入、RAG 工具从未被调用、`readOnlyHint` 不准、Rule of Two 未接入注册链路 | Guide | 建立**缺陷清单文档**本身作为机制：把"散落在脑中的已知问题"变成"可逐条复核的清单" | `docs/structural-defects.md` |
| 2026-10-04 | **缺陷 9（P0）：PostgreSQL 持久化层是空壳** —— 全项目无任何 SQLModel 表模型类，`init_db()` 的 `create_all` 实际建 **0 张表**；设计文档 12.1 的 6 张表全不存在。任务状态只活在内存 `TaskManager` 里 | Guide | 见「待加固」——归入补齐计划批次 2 | `docs/implementation-audit-2026-10-04.md` |
| 2026-10-04 | **缺陷 10：项目自身 lint 门禁是红的** —— `ruff check .` 39 errors，而 `run_lint` 正是 Evaluator 的 Sensor 之一 | **Guide + Sensor** | 修清 39 个错误；新增 `scripts/lint.sh` 作为可执行门禁（非零退出即失败），不再依赖"有人记得跑" | 本文件 2026-10-04 条目 |
| 2026-10-04 | **缺陷 11：toy-repo 测试换环境就红** —— 标准环境下 19 failed / 6 passed，根因是模型用 naive `datetime.utcnow()`，而 sqlmodel 0.0.47 要求 tz-aware | Sensor | `created_at` 改用 `datetime.now(UTC)`；toy-repo 恢复 25 passed | 本文件 2026-10-04 条目 |
| 2026-10-04 | demo 产物（5 个 Tag 文件）跑通了却从未进版本库，处于 untracked 状态 | Guide | 提交归档（`0cba327`） | 本文件 2026-10-04 条目 |
| 2026-10-04 | 第 8 节「验证装置」三项素材全缺：无棘轮日志、无 contract 快照、安全演示从未执行 | Guide | 建立本文件；补 contract 快照与安全演示记录 | `docs/validation/` |
| 2026-10-04 | **缺陷 13：`execution_trace` 覆盖而非累积**（`generator.py:173`），4 次尝试只剩最后一次，trace 无法复盘 | Guide | 见「待加固」——归入批次 3 | `docs/validation/security-demo.md` |
| 2026-10-04 | **缺陷 14：Generator 在 retry 时陷入只读死循环**，33 次工具调用里 0 个 `write_file`，3 次重试全部空转 → demo 在当前模型下不可复现 | **Hook + Guide** | `LoopController.reset_for_new_loop()` 让每次尝试独立（重复计数不再跨 retry 累积，这正是死锁根因）；`write_file` 加入 `NEVER_BLOCK_TOOLS`（屏蔽写等于保证零进展）；卡死即早停并记录 `loop_stop_reason`；新增 `replan` 边：卡死不再盲目重试，而是回退 Planner 换方案 | `docs/validation/retry-recovery-fix.md` |
| 2026-10-04 | **缺陷 2：`BLOCKED` 只返回一句文本，无强制力**（2026-10-04 首次拿到实证） | Hook | `GeneratorAgent._blocked_message()` 改为带具体工具名与三条明确出路（立刻写 / 换文件 / 如实报告被什么卡住） | 同上 |
| 2026-10-04 | **缺陷 3：`LoopController` 状态跨 Sprint/retry 累积**（超时时钟从 agent 构造时起算，不是本次尝试） | Hook | `reset_for_new_loop()` 同时重置超时时钟与 token 基线 | 同上 |
| 2026-10-04 | **缺陷 13：`execution_trace` 覆盖而非累积**，4 次尝试只剩最后一次，无法复盘 | Guide | 改为 `state.get("execution_trace") + tool_calls_log` 累积；`fresh_context.py` 的 `forbidden_keys` 同步加入新增的 Generator 内部诊断字段，确保它们绝不进入 Evaluator 视野 | 同上 |
| 2026-10-04 | **缺陷 15：合同缺"代码能不能跑"这条标准 → 虚假 PASS** —— Planner 产出的 10 条全是结构存在性检查，Evaluator 逐条判 PASS，一份 `ImportError` 的代码被 merge | **Guide + Sensor** | Planner 侧新增 `MANDATORY_CRITERIA` 闸门：合同必须包含"测试通过"与"应用可导入"两条，且不占用 LLM 的 10 条配额；Evaluator 侧的 Sensor 摘要补上 `exit_code`，并在非 0/1 退出码时显式警告"0 failed 不等于成功"（收集错误时 pytest 返回 `0 passed / 0 failed / exit 4`，旧摘要读起来像"没有失败"） | `docs/validation/retry-recovery-fix.md` |
| 2026-10-04 | **缺陷 1：多 Sprint 推进未实现，且合同是全局的** —— Planner 合理地拆出 5 个 Sprint，Generator 只执行 Sprint 1，而合同覆盖全部 5 个 → 后面的标准永远不可能满足 | **Guide + Hook** | 验收标准改为**按 Sprint 分片**（挂在 `Step.criteria` 上，`sprint_contract` 只描述当前 Sprint）；新增 `next_sprint` 节点推进 `current_sprint` 并把下一个 Sprint 的标准装载进来；每个 Sprint PASS 都 merge（作为检查点），下一个 Sprint 从已更新的 codebase 重新 seed；Sprint id 归一化为 1..N 并重映射 dependencies；Planner 未给出分片标准时**收敛为单 Sprint**（空合同在构造上不可满足） | `docs/validation/multi-sprint-fix.md` |
| 2026-10-04 | **缺陷 12：Evaluator 看到的 diff 被截断 → 把"我看不到"说成"文件不存在"** —— Tag 任务真实 diff 长 11,896 字符，Evaluator 只看到前 8,000 | **Guide + Sensor** | diff 改为带 `=== CHANGED FILES (N) ===` 清单；截断改为**按文件省略**并显式标注 `[ELIDED: … 这个文件确实被改了]`，绝不静默丢掉尾部；Evaluator 的 prompt 明确"清单是权威、被省略不等于不存在"；diff 预算提到 24,000 | `docs/validation/multi-sprint-fix.md` |
| 2026-10-04 | **空合同 = 立即 PASS** —— `all([])` 为 True，空合同会直接路由到 `end` 并 merge 任意产出 | Hook | `route_after_evaluate` 增加显式空合同分支 → `escalate`；`handle_escalation` 对空合同给出专属信息（不再谎称"重试超限"） | `tests/unit/test_edges.py::test_empty_contract_never_counts_as_pass` |
| 2026-10-04 | **缺陷 16：replan 在已 merge 的 codebase 上重跑** —— 前面几个 Sprint 已 merge 成检查点，replan 却把 `current_sprint` 倒回 1，于是 Sprint 1 重写内容完全相同的文件 → diff 为空 → Evaluator 无证据 → Default-FAIL 卡死 | **Hook + Guide** | ① `SprintWorkspace` 增加**任务起点快照**：首次生成前拍下 codebase，replan 时 `restore_origin()` 回滚（新增文件删除、修改文件还原、`.git` 等忽略路径绝不触碰）；② Evaluator 的输入增加 `=== CURRENT FILES ===` 当前状态区块（文件清单始终完整、正文按文件省略并标注），并在 prompt 里写明"diff 为空不等于未实现" | `docs/validation/defect16-fix.md` |
| 2026-10-04 | **多对多关系的库写法陷阱导致整套测试一起红** —— Generator 用 Core `Table` 作 `link_model`，sqlmodel 0.0.47 下直接抛 `TypeError`；更关键的是 `CONVENTIONS.md` 第 6 条**强制**要求所有模块用 `from __future__ import annotations`，而它会让 mapper 配置失败 → **项目自己的强制规范与自己的 demo 任务互斥**。Generator 自己写了 `test_debug_mappers.py` 排查也没找到 | **Guide + Sensor** | `CONVENTIONS.md` 第 6 条加模型模块例外，新增第 8 节完整记录 ORM 惯用法（链接表必须是 `SQLModel` 类、声明 `Relationship` 的模块不用未来注解、以及"为什么 mapper 失败会拖垮整套测试"）；新增 `tests/unit/test_toy_repo_conventions.py` 把两条规则钉成**可执行检查**（失败变体放子进程跑，避免污染全局 registry） | `docs/validation/demo-passed.md` |
| 2026-10-04 | **Sensor 只返回计数，反馈不可执行** —— Evaluator 写道"20 passed, 1 failed … I could not obtain per-test output to pin the exact node id"。它已猜对问题所在，却拿不到用例名；而 `run_tests` 本来就跑了 `pytest -v`，失败用例名就在输出里，只是被丢掉了 | Sensor | `run_tests` 新增 `failed_tests` 字段（从 `FAILED <nodeid>` / `ERROR <nodeid>` 解析、去重、上限 20）；`_format_sensor_info` 把失败用例名列进 Evaluator 输入 | `tests/unit/test_test_ops_parsing.py` |
| 2026-10-04 | **缺陷 9（P0）：PostgreSQL 持久化层是空壳** —— 无任何 SQLModel 表模型类，`init_db()` 的 `create_all` 在空 registry 上是**合法调用**（成功、无日志、建 0 张表），任务状态只活在内存 `TaskManager` 里 | **Guide + Sensor** | 新建 `src/storage/models.py`（设计文档 12.1 的 6 张表）、`repositories.py`（含 `ensure_task` 幂等、sprint upsert、合同先删后插）、`persistence.py`（旁路门面，DB 故障只记日志）；`database.py` 显式 import 模型 —— **这正是根因**；JSONB 用 `.with_variant` 显式声明，测试**编译 PG 方言 DDL 断言里面是 `JSONB`**；Default-FAIL 同时落到 Python 默认值与 `server_default` 两层；新增 `GET /{id}/trace` 与 `GET /{id}/eval` | `docs/validation/postgres-persistence.md` |
| 2026-10-04 | **Evaluator 的因果归因错得很自信，把 Generator 带偏了三个重试** —— 它判定 Sprint 3 失败是"多对多的核心失败"，并点名 "prime suspect 是 `tag.py` 里的 `list["Note"]`"。实测：`configure_mappers()` **通过**，多对多实现完全正确；四个失败**全部**是 Generator 自己写的测试里的 bug（子串匹配被解释性注释误伤、把 `RelationshipProperty` 对象集合和字符串比较、在 SQLAlchemy 原生 `AsyncSession` 上调 `exec()`） | Guide（部分）+ 待加固 | ① `toy-repo/CONVENTIONS.md` §8 修正：原文引用的可执行检查其实属于 **AgentForge 仓库**，Generator 却据此在自己的工作区创建了该文件并写了 4 个坏断言 —— 现已写明"本仓库不应创建同名文件"；② §8.2 补充"检查未来注解要解析 AST，不要子串匹配"；③ 新增测试钉住"手写字符串注解**可用**"（推翻上述 prime suspect）。**归因能力本身归入批次 3** | `docs/validation/postgres-persistence.md` |
| 2026-10-05 | **缺陷 4：同一功能在同一个包里有两份实现，其中一份零引用** —— `RepeatDetector` 与 `LoopController` 的内置重复检测算法一致（SHA256 取前 16 位）、逻辑等价，但前者从未被 import | Guide | 零引用确认后删除，并同步订正 `docs/agentforge-architecture-guide.md` 里那句已经作废的描述 | `docs/agentforge-architecture-guide.md` |
| 2026-10-05 | **缺陷 18（归因能力）：判定没问题，缺的是归因** —— 连续两次真实运行的终点线 FAIL 都不是实现坏了，而是 Generator 刚写下的断言本身错了。它分不清"我的测试错了"和"我的实现错了"，于是把剩余预算烧在不存在的问题上 | **Guide + Sensor** | ① 新 Sensor：把 diff 的 `CHANGED FILES` 清单与失败用例交叉，判出"失败的是不是本 Sprint 刚写的测试"，放在重试反馈**最前面**；② Guide：`CONVENTIONS.md` §5.1 给出判断顺序（先读断言、把值打出来看，再改实现），§5.2 写明"套件全绿 ≠ 功能可用"。**护栏**：明写不许删/跳过/放宽测试，并列出本 Sprint 动过的测试文件使削弱可见；无清单时判 `unknown` 并明说"不要假设是测试的错" | `tests/unit/test_provenance.py` |
| 2026-10-05 | **缺陷 19：harness 亲手把 Generator 指向了错误的目录** —— `GENERATOR_USER_PROMPT` 里写着 `read_file("{codebase_path}/src/models/note.py")` 这类**具体示例**。实测两次真实运行，**61% 的路径调用读的是原始 codebase**（187/305、156/262）。后果不是浪费而已：原始目录是任务前快照，**不含本 Sprint 的改动**，于是它会认为"我刚写的东西不见了" | **Guide + Hook** | ① 源头：prompt 的读取示例全部改为指向 sprint workspace，并删掉原始路径（workspace 本就是完整副本，不损失任何信息）；② 纵深：`_resolve_tool_paths` 新增绝对路径处理 —— 指向原始 codebase 的路径**重定位**到 workspace 对应文件（服务模型本意，而不是用一次往返去教一条本不该出现的规则）。原先它只处理相对路径，绝对路径原样透传 | `tests/unit/test_path_resolution.py` |
| 2026-10-05 | **缺陷 8（结构性）：Rule of Two 只是一个带函数的注释** —— `validate_tool_set()` 存在，但**没有任何代码路径调用它** | **Hook** | `ToolRegistry.register()` 调用它，并在两种情况下**拒绝注册**：工具无标注条目（未标注无法评估，沉默必须与安全可区分）、工具 `openWorld` 且非 `readOnly`。配套测试真的去注册一个带外发能力的工具，断言必然失败 | `tests/unit/test_tool_safety.py` |
| 2026-10-05 | **安全输入有两个真相来源** —— 每个工具模块通过 `annotations=` 传一份，`TOOL_ANNOTATIONS` 里另存一份，而 Rule of Two 校验的是后者；两份一旦漂移，校验就作用在过时数据上 | **Guide + Hook** | `register()` 改为按名字查表，**`annotations=` 参数删除**；有测试断言该参数不会回来。另修掉一个潜伏 bug：原函数把硬违规与名称启发式警告混在一个列表返回，接入注册后会把名字带 `fetch` 的安全工具误挡 —— 现已拆成 `validate_tool_set()`（拒绝）与 `audit_tool_names()`（仅告警） | `tests/unit/test_tool_safety.py` |
| 2026-10-05 | **缺陷 7：`readOnlyHint` 不准 —— 审计说对了一半** —— 审计称 `run_tests`/`run_lint` "实际只读"。实测：`ruff check` 不创建任何文件；`pytest` 会创建 `.pytest_cache/` 与 `__pycache__/`（实测新增 7 个文件） | **Sensor** | `run_lint` 改为 `readOnlyHint: True`；`run_tests` **保持 `False`**，并在标注处写明实测依据。新增一条测试**真的去跑这两个工具**，把观测到的行为与标注比对 —— 标注决定 Rule of Two，值错了要么放过不安全工具、要么挡掉安全工具 | `tests/unit/test_tool_safety.py::test_read_only_annotations_match_measured_behaviour` |
| 2026-10-05 | **缺陷 5（结构性）：`TraceCollector` 从未被实例化** —— 类与 `to_dict()` 都在，但没有任何代码构造它；落库的是 Generator 的原始 per-call 日志，里面没有"哪个 agent 在哪个 Sprint 做了什么" | **Guide** | `_traced()` 包装三个节点产出结构化步骤；`generate` 步骤只取**本次尝试**的工具调用（原始 trace 是累积的）；`TraceStep` 补上 `verdict`/`score`（批次 3.2，score 取加权和） | `docs/validation/trace-and-replay.md` |
| 2026-10-05 | **"没检查成"与"检查通过了"长得一样** —— replay 若把不可执行的步骤静默跳过，报告会读成"一致" | **Guide** | replay 的每次工具调用都必须带状态；产物已不在记为 `unavailable`，只读工具重跑并比对记为 `replayed/matched`，写工具记为 `skipped_side_effect`。判定分 `CONSISTENT` / `CONSISTENT_PARTIAL` / `DIVERGED` / `STRUCTURAL_ONLY` —— 一个都没重跑时**不叫通过** | `tests/unit/test_replay.py` |
| 2026-10-05 | **状态型文档会随代码漂移** —— README 的「已就绪但未启用」表在批次 2 落地持久化后仍写着"无表模型"，无人发现（**是我上一批自己引入的**） | **Sensor** | 新增 `tests/unit/test_docs_consistency.py`（离线静态）：① 引用路径必须存在；② 表里列出的模块**不可**从 `src/main.py` 到达 —— **这一条正是能抓住上面那次漂移的**；③ `NotImplementedError` 声明属实；④ 文档里的仓库路径不得指向已删除的文件。做过反证实验确认不是空转 | `tests/unit/test_docs_consistency.py` |
| 2026-12-12 | **缺陷 20：读操作没有任何边界** —— 写有 `pre_write_hook` 管住，但 `read_file` / `list_directory` / `search_code` 没有 `allowed_workspace` 参数，可以读文件系统任意位置；`guard_tool_call` 的拒绝只存在于 Generator 这一个调用点，工具本身零边界（且 `ablation/measure.py` 的 `search_marker` 早已按 `allowed_workspace=` 调用 `search_code`，运行时必崩，无人调用也无人发现） | **Hook** | 新增 `pre_read_hook`（secret/system 恒拒、workspace 按根拒绝、解析符号链接防逃逸），`guard_tool_call` 的读分支改走同一 Hook；三个读工具新增 `allowed_workspace` 参数并在遍历时跳过越界/秘密文件；Generator 循环用 `_confine_tool_args` 注入 `(sprint_workspace, codebase_path)` 双根并覆盖模型自填值；内部直调方（CONVENTIONS 读取、ProgressiveDisclosure、search_marker）显式传根；replay 剥离已失效的注入根 | `tests/unit/test_read_boundary.py` |
| 2026-12-12 | **Generator 效率（观察项转机制）** —— 真实运行单次尝试读 27 次只写 7 次，重复读与目录探索吃掉迭代预算，常常在刚拿到关键报错时耗尽。注：缺陷 19 已把 61% 的读重定位回 workspace，本条是其剩余部分 | **Guide + Hook** | ① Guide：prompt 注入 workspace 文件清单（相对路径、上限截断、跳过缓存与秘密文件），模型无需花工具调用发现目录结构；清单属 guides 层，ablation 的 bare 臂不注入以保持臂间可比；② Hook：同一次尝试内相同读结果复用（键按工具+决定结果的参数归一化），任一成功写入整体失效（写后重读必拿新内容），错误结果不缓存；重复检测的 BLOCKED 阈值不变，缓存只省执行不省判定。真实运行效果待 E2E 验证，本条只钉机制不钉收益数字 | `tests/unit/test_generator_efficiency.py` |
| 2026-12-12 | **Redis 无 key 设计** —— 缓存层接过去是裸 key 字符串拼接（检索哈希在 retrieval 模块现算、任务状态 key 随手拼），失败处理靠每个调用方自己 try/except，README 只能标"尚无 key 设计落地"；且无 TTL 下限校验、无淘汰策略，内存打满时默认 `noeviction` 会让写入直接报错 | **Hook** | key 设计收归 `src/storage/cache.py` 一处：`agentforge:v{N}:` 命名空间+版本（值结构不兼容时 bump 版本、旧 key 靠 TTL 过期，缓存非权威所以无需迁移）；任务状态 24h / 检索 30min 与设计文档 12.3 对齐且写入强制正数 TTL；Redis 不可用或值损坏时缓存层内部降级为未命中，检索调用方删掉自有 try/except；Compose 补 `allkeys-lru`+内存上限。预留的 context/history 模式无调用方，只记在模块文档里不写空壳 API | `tests/unit/test_cache.py` |

---

## 待加固（已知但尚未工程化）

这些条目**故意留在表外**，因为它们还没有对应的机制 —— 写进上表会制造"已经修好了"的错觉。
它们的推进计划见 `docs/gap-closure-plan-2026-10-04.md`。

| 缺陷 | 当前状态 | 计划批次 |
|---|---|---|
| 缺陷 9：PG 6 张表不存在 | **已修** | — |
| 缺陷 1：多 Sprint 推进未实现 | **已修** | — |
| 缺陷 2：重复检测触发后无强制力 | **已修** | — |
| 缺陷 3：LoopController 状态跨 Sprint 累积 | **已修** | — |
| 缺陷 4：`RepeatDetector` 死代码 | **已修** | — |
| 缺陷 5：`TraceCollector` 未接入主链路 | **已修** | — |
| 缺陷 6：RAG 工具注册但从未被调用 | 未启用（有意） | 已按 5B 表态，见 README |
| 缺陷 7：`run_tests`/`run_lint` 的 `readOnlyHint` 不准 | **已修**（只对了一半，见日志） | — |
| 缺陷 8：Rule of Two 未接入注册链路 | **已修** | — |
| 缺陷 12：Evaluator 的 code_diff 被截断 → 假阴性 | **已修** | — |
| **缺陷 16：replan 在已 merge 的 codebase 上重跑** | **已修** | — |
| **sqlmodel 多对多写法陷阱（规范与 demo 任务互斥）** | **已修** | — |
| **Sensor 只返回计数，反馈不可执行** | **已修** | — |
| 缺陷 13：`execution_trace` 覆盖而非累积 | **已修** | — |
| 缺陷 14：Generator retry 只读死循环，demo 不可复现 | **已修** | — |
| 缺陷 15：合同缺"能不能跑"的标准 → 虚假 PASS | **已修** | — |
| Generator 效率：单次尝试读 27 次、只写 7 次，10 个 iteration 用尽时刚拿到 ImportError 就退出了 | **已缓解**（机制已落地，真实运行验证待 E2E） | — |
| `ragas.py` / `calibration.py` 两个 stub | 未实现（有意） | 批次 6 |
| **缺陷 17：schema 生成器读不到真实类型** —— 工具模块都带 `from __future__ import annotations`，`inspect.signature` 返回字符串注解，于是 `type_map.get(...)` 把**每个参数都声明成 string**；模型传 `"3"` 给 `max_depth`，工具抛 `TypeError`。两次真实运行都为此浪费了 Generator 迭代 | **已修**（批次 3 验证时发现） | — |
| **缺陷 18：Generator 自写测试的断言错误成为终点线上的绑定约束** —— 连续两次真实运行的最终 FAIL 都源于此（2026-10-04：4 个断言有 bug；2026-10-05：`isinstance(column.type, String)` 对 `AutoString` 永远为 False，而实现完全正确） | **已修**（2026-10-05） | — |
| **缺陷 19：harness 自己指示 Generator 去读原始 codebase** —— user prompt 里写着 `read_file("{codebase_path}/src/models/note.py")` 这样的具体示例。实测两次真实运行，**61% 的路径调用读的是原始 codebase**（187/305、156/262），读的是它改不动、且不含本次改动的副本 | **已修**（2026-10-05） | — |
| **缺陷 20：读操作没有任何边界** —— `pre_write_hook` 管住了写，但 `read_file` / `list_directory` / `search_code` 可以读文件系统任意位置（无 `allowed_workspace` 参数）。写有边界而读没有，这条不对称目前没有测试守护 | **已修** | — |

---

## 写法约定

1. **只记"错误模式 → 机制"，不记"功能开发"。** "新增了 Tag 资源"不是棘轮条目，
   "因为 Generator 反复忘记清理关联记录，于是在 contract 里加了级联清理验收项"才是。
2. **加固方式必须落在 Guide / Sensor / Hook 三者之一。** 如果一条记录写不出属于哪一类，
   说明它很可能只是"提醒自己下次注意"——那不是棘轮，是口号。
3. **修不动的缺陷写进「待加固」，不要写进日志表。** 日志表只放已经落地的机制。
4. 每条都要能指到一个**具体文件或具体产物**，而不是"我们改进了流程"。
