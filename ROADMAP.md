# AgentForge 路线

## 目标用户

要在自己的仓库里把一个功能需求变成可审查 diff 的开发者。他们用 CLI 或 HTTP API，不先要聊天界面。

## 核心用例

1. 提交一个代码任务，指定本地仓库路径。
2. 查询任务是在跑、失败、被中断，还是完成。
3. 完成后在独立 git 分支上看 diff，当前工作区不被覆盖。
4. 进程重启后仍能查到已完成的结果；当时还在跑的任务被标成中断，而不是一直 running。

## 非目标

- 多角色编排、RAGAS、回放、校准套件
- Web UI
- 用真实大模型分数证明生成质量

## Backlog

### P0

- [x] 任务记录落在 SQLite，重启可查
- [x] 前一个执行进程退出后，在途任务标为 `interrupted`；活着的执行进程不会被第二个进程回收
- [x] 确定性演示默认关闭：打开后只写 `.agentforge/` 下的副本，并提交到分支
- [x] 相同幂等键和相同请求复用任务；请求不同则 409。工作区不被覆盖

### P1

- [x] 真实模型 smoke 只在已有凭据时跑，并单独报告，不与确定性闭环混为一谈（M15）
- [x] 任务列表、取消、重试：列表可过滤分页，取消进入 `cancelled` 终态，重试新建任务复用原 options（M16）
- [x] API 进程不再直接持有 Docker socket（M3，`03e02cbc65f52ade5acd85c0d06a54d9be6cca5e`）
- [x] 沙箱镜像随默认 Compose 构建发布，并在进程内固定本地 image ID（M4，`2308ac5921ed261da028744ecd8c7eb6773490fa`）

## 本轮（M1）完成标准

- 文档里的确定性请求能在 `.agentforge/` 下的 toy-repo 副本上产生分支和 diff
- 演示结果的 `acceptance` 是 `not_run`，`final_verdict` 不是 PASS
- 持锁进程退出后，`GET` 返回完成结果或 `interrupted`
- 第二个进程不能把活着的任务收成 interrupted，并且 GET 读到的是 SQLite 里的当前状态
- `pytest tests/integration/test_task_lifecycle.py tests/integration/test_task_processes.py` 在 CI 的 test job 里跑
- `SANDBOX_MODE=docker pytest tests/sandbox -m sandbox` 在 CI 的 sandbox job 里跑
- 沙箱默认仍是 docker，不可用时不退回宿主执行

## M1 已验收

验收范围只有三件事：单写进程、SQLite 持久任务记录、确定性演示闭环。

这不包括真实 PGE 模型质量，也不包括多 worker 执行。

- head：`1c82cdd8b8b484e826019a85e7eede77d46fff83`
- CI：push [45155636618](https://github.com/k0tori/AgentForge/actions/runs/45155636618) 与 pull_request [45155642750](https://github.com/k0tori/AgentForge/actions/runs/45155642750)，test 与 sandbox 都成功
- 双进程证据：`tests/integration/test_task_processes.py`（活进程不被回收、退出后才 interrupted、publish 跨进程锁）

## M2

默认 PGE 路径遇到缺密钥、Docker 不可用、镜像不在本地、模型超时或失败时，任务在有限时间内变成 `failed`，`final_verdict` 不是 PASS，错误可在重启后查询。检索依赖不可用时任务可以继续，结果里带 `retrieval_unavailable`。

故障注入在 `tests/unit/test_failure_reporting.py` 和 `tests/integration/test_pge_failures.py`。它们不调用付费模型，也不代替 `tests/sandbox` 的真实容器证据。

超时的边界：截止时间会取消正在 `await` 的协程，并让本次沙箱子进程在轮询中被杀掉、容器被删除。已经进入 `subprocess` 的 git 命令会跑完这一条，但不会再开始下一条，也不会把任务收成 PASS。它不会把任意后台线程停掉。

M1 与 M2 已按限定范围在 PR #2 验收并冻结，head 是 `0f4cad76861032b3d6666eff94256340271f440a`。这不包括真实模型质量，也不包括多 worker。

## M3 已验收

PR #3，head `03e02cbc65f52ade5acd85c0d06a54d9be6cca5e`。API 不持有 Docker socket；执行端通过 Unix socket 只跑 pytest/ruff。重启只回收本安装标识下的容器。

## M4 已验收

PR #4，head `2308ac5921ed261da028744ecd8c7eb6773490fa`。默认 `docker compose up -d --build` 构建沙箱镜像，不再依赖单独的 sandbox profile。执行端在进程内固定 `docker image inspect` 的本地 image ID，`docker run` 使用这个 ID，`--pull never`。这不是 registry digest，重启会重新解析当前标签。镜像不在本地或已固定的 ID 被删除时失败，不拉取，不在宿主执行。

未做：真实模型 smoke、git 发布进沙箱、多 worker、UI、POSIX ACL、容器逃逸证明、向外部仓库推镜像。

## M5 已验收

PR #5，head `b31a501b2631c0efa39c3faee6e81bcb4913bdf9`。不带服务名的 `docker compose up -d --build` 拉起 API、Postgres、Redis、executor 和一次性 sandbox。确定性演示、缺密钥的 PGE 失败，以及重建 API 后的任务记录都走真实 HTTP。这不包括把宿主机上的任意仓库直接交给 CLI。

## M6 已验收

PR #6，head `72f2f7d09aa63e87dac5ceb5a2dd9a593a8888fa`。`API_KEY` 缺失或为空时，受保护路由返回 401。健康检查不鉴权，也不返回密钥。镜像里没有默认密钥。Compose 只在本地注入 `agentforge-local-dev-key`。

## M7

`agentforge` CLI 是这条本地整栈的 HTTP 客户端。开发者把宿主机上已经有 HEAD 的一个 Git 仓库交给它。CLI 只上传这个仓库的副本，API 把副本放在自己的 `.agentforge/intake/` 里再发布到独立分支。原来的工作树不被覆盖。Compose 不挂 `$HOME`。CLI 不在本进程调用 `run_task`。

验收路径是确定性演示。没有模型密钥时不会改成宿主执行，也不会把 Docker socket 交给 API。

未做：真实模型 smoke、多 worker、UI、生产发布、自动 push 到远端、清理 intake 副本。本地结果分支的写回在 M8。

## M8

任务成功后，CLI 从 API 取回这条结果分支的 git bundle，并把它写成 `--codebase` 里的 `refs/heads/agentforge/<task-id>`。不 checkout，不改工作树，不移动 HEAD，不自动 push。同名本地引用如果不是同一提交且不能快进，就拒绝，不覆盖。空密钥或错密钥不写任何新引用。

未做：真实模型 smoke、多 worker、UI、生产发布、自动 merge、默认 push、清理 intake、把结果 checkout 到工作树。显式 `--push` 在 M9。

## M9

`--push` 默认关闭。加上之后，只在本地结果分支写成功时，把 `refs/heads/agentforge/<task-id>` 以非强制快进推到 `origin`（或 `--remote`）。不推当前分支，不 force-push，不 checkout，不改工作树，不移动 HEAD。远端不能快进时拒绝，本地和远端的结果引用都不被改写。空密钥、错密钥或本地冲突都不会 push。

未做：真实模型 smoke、多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树。intake 副本的清理在 M10。

## M10

任务进入终态后，API 只删除这个任务自己的 `.agentforge/intake/<token>/`。正在跑的任务保留自己的副本。别的 token、宿主机仓库、工作树和 HEAD 都不碰。已完成任务在删除前把 `refs/heads/agentforge/<task-id>` 存成 `.agentforge/results/<task-id>.bundle`，所以 `GET /api/v1/tasks/{id}/bundle` 在副本消失后仍导出同一条分支。失败、中断和被拒的任务也删掉自己的 intake。导入失败时的回滚保持原样。

未做：真实模型 smoke、多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树。

## M11

已完成任务的结果 bundle 和任务库写在同一目录。`TASK_DB_PATH` 是 `/var/lib/agentforge/tasks.sqlite` 时，文件在 `/var/lib/agentforge/results/<task-id>.bundle`，跟着 `agentforge-tasks` 卷走。本地默认 `.agentforge/tasks.sqlite` 仍把 bundle 放在 `.agentforge/results/`。API 容器重建之后，先前 completed 的任务还能查到，`GET /api/v1/tasks/{id}/bundle` 仍只导出 `refs/heads/agentforge/<task-id>`。CLI `--import-task` 仍把这条分支写进开发者仓库：不 checkout，不改工作树，不移动 HEAD。

终态仍只删自己的 `.agentforge/intake/<token>/`。completed 且有结果分支时，先成功保存 bundle 再删 intake；保存失败则留下 intake。失败、中断和被拒不存结果 bundle。不靠留下 intake 副本扛过重建。Compose 仍不挂 `$HOME`，API 仍不持有 Docker socket。

未做：真实模型 smoke、多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树。

## M12

执行端把本地沙箱 image ID 的钉写进自己的卷 `executor-image-pins`，路径是 `/var/lib/agentforge/image-pins/<SANDBOX_EXECUTOR_ID>`。进程重启和容器重建后仍读这个钉。已有有效钉、且该 ID 还在本地时，不再 `docker image inspect` 当前 `SANDBOX_IMAGE` 标签，即使标签已经指向别的本地镜像。没有钉的第一次启动才解析当前标签并写入。钉上的 ID 不在本地，或钉文件不可用时，走 `image_missing` / `sandbox_image_missing`，不拉取，不在宿主执行，也不改用当前标签。`docker run` 仍使用这个本地 ID 和 `--pull never`。这不是 registry digest，也不向外部仓库推镜像。

这个卷只挂在执行端上，不挂到 API，也不是任务库卷。Compose 不挂 `$HOME`。卷名带 Compose 项目前缀，钉文件再按 `SANDBOX_EXECUTOR_ID` 分开，两个 Compose 项目不能共用一个钉。API 仍不持有 Docker socket。

显式刷新才改用新的本地 ID：删掉该标识的钉文件后重启执行端，或只对一次进程设置 `SANDBOX_IMAGE_PIN_REFRESH=1`。不要把这个变量写进 Compose 服务环境。普通重启和普通 `up -d` 不刷新。刷新时如果当前标签不在本地，旧钉保持原样。

M3–M11 的行为保留：重启只回收本安装标识下的容器；CLI 仍是 HTTP 客户端，`--push` 默认关，不 force-push，不 checkout，不改开发者 HEAD 或工作树；intake 终态清理和结果 bundle 持久化不变。

未做：真实模型 smoke、多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树、把钉改成 registry digest、向外部仓库推镜像、容器逃逸证明。

## M13

终态是 `failed` 或 `interrupted`（含发布被拒后记成 failed）时，如果任务结果里已经有 `result_branch`，并且这条分支就在该任务自己的 intake 副本上，先按 completed 的同一套规则把 bundle 写到任务库旁边的 `results/<task-id>.bundle`，成功后再删这份 intake。Compose 下仍是 `/var/lib/agentforge/results/`。导出或保存失败则留下这份 intake。没有记下 `result_branch`，或记下的名字在 intake 上并不存在时，不写 bundle，只删这份 intake。不会因为 `published_branch_name()` 的期望名去导出或编造分支。缺密钥的 PGE 失败仍然没有 bundle，`GET /bundle` 仍是 404。

状态保持 `failed` / `interrupted`。不改成 completed，不改 `acceptance` / `final_verdict`，也不把这条分支当成验收通过。中断错误里“该分支不是已接受的结果”仍然成立。

`GET /api/v1/tasks/{id}/bundle` 对已经存了 bundle 的 failed/interrupted 任务返回同一份只含 `refs/heads/agentforge/<task-id>` 的 bundle；没有 bundle 时仍 404。鉴权与 completed 相同。API 容器重建后，同一 `GET` 的正文不变。

普通跑任务仍只在 `status == completed` 时自动把分支写进开发者仓库。`--import-task` 可以给“已有 `result_branch` 且 bundle 可取”的 failed/interrupted 任务写入该引用：不 checkout，不改工作树，不移动 HEAD。成功写入后，打印的 summary 仍是原来的 failed/interrupted 状态和错误，进程以非 0 退出。`--push` 仍只在 summary status 为 completed 时推送。

M7–M12 保留：执行端镜像钉仍跨重启持久化；completed 的 bundle 路径和重建后可取行为不变；终态仍只删自己的 intake；API 不持有 Docker socket；Compose 不挂 `$HOME`；`--push` 默认关，不 force-push，不 checkout。

未做：真实模型 smoke、多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树、把钉改成 registry digest、向外部仓库推镜像、容器逃逸证明。

## M14

终态是 `failed` 或 `interrupted` 时，先走 M13。结果里已经有 `result_branch`，并且这个名字就在该任务自己的 intake 上，先把 bundle 写到任务库旁边的 `results/<task-id>.bundle`，成功后再删这份 intake。Compose 下仍是 `/var/lib/agentforge/results/`。导出或保存失败则留下这份 intake。已经记下的名字在 intake 上并不存在时，不用 `published_branch_name()` 顶替，不写 bundle，只删这份 intake。

只有 `result_branch` 缺失或为空时，才检查这份 intake 上是否已经有 `refs/heads/agentforge/<task-id>`。不扫别的 token，也不从错误正文里解析或编造分支名。引用不存在就只删这份 intake，不写 bundle，也不补写 `result_branch`。引用存在时，按 completed 的同一套规则导出只含这一条引用的 bundle。成功后把 `result_branch` 写进这条任务已有的 result。status、acceptance、final_verdict、error / error_code 保持 failed 或 interrupted，不改成 completed，不把 `demo_completed` 变成 true，也不把这条分支当成验收通过。然后再删这份 intake。导出、保存，或写回 `result_branch` 失败时，留下这份 intake。

`GET /api/v1/tasks/{id}/bundle` 对这样补记下的任务返回同一份单引用 bundle。API 容器重建后正文不变。没有这条引用的失败（例如缺密钥的 PGE）仍是 404。鉴权与 completed 相同。

普通跑任务仍只在 `status == completed` 时自动把分支写进开发者仓库。`--import-task` 可以写入这次补记下的 failed / interrupted 引用：不 checkout，不改工作树，不移动 HEAD。成功写入后，summary 仍是原来的 failed / interrupted 状态和错误，进程以非 0 退出。`--push` 仍只在 summary status 为 completed 时推送。

M7–M13 保留：执行端镜像钉仍跨重启持久化；completed 的 bundle 路径和重建后可取行为不变；终态仍只删自己的 intake；API 不持有 Docker socket；Compose 不挂 `$HOME`；`--push` 默认关，不 force-push，不 checkout。

未做：真实模型 smoke、多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树、把钉改成 registry digest、向外部仓库推镜像、容器逃逸证明、取消/重试/列表任务、扩大 CLI 范围。

## M15

真实模型 smoke 只在 `DEEPSEEK_API_KEY` 已经存在时运行，并单独报告。闸门在 `tests/e2e/conftest.py`，判断只有 `src/config.py::has_model_credential()` 一处，`require_pge_ready()` 用的是同一个函数。没有凭据时整个 `tests/e2e` 目录 skip，不向用户要密钥，不写 `.env`，不改用别的模型。

smoke 测试同时带 `integration` 和新的 `real_model` 标记，所以 `pytest -m "not integration"` 不会收集到付费调用。CI 里是独立 job `real-model-smoke`：没有 secret 时这个 job 不算通过，只在 step summary 里写"not run"。它不与确定性闭环共用报告。

缺凭据时普通任务仍然失败（`missing_model_config`），smoke 的 skip 不改变这一点。规则见 `docs/real-model-smoke.md`。

未做：多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树、把钉改成 registry digest、向外部仓库推镜像、容器逃逸证明、取消/重试/列表任务、扩大 CLI 范围。

## M16

任务生命周期骨架补齐三件此前一直列在「未做」里的事：列表、取消、重试。

`GET /api/v1/tasks/` 是最新在前的列表：`status` 可过滤（枚举外的值 422），`limit` 默认 50、`1–200`，`offset` 默认 0，`total` 是过滤后的总数、不受分页影响。行里只有摘要（intent、状态、错误码、verdict、result_branch 等），不嵌完整 `result`。绑定了任务库时从 SQLite 读，非 owner 的只读进程也看得到当前状态，不吃可能过期的进程缓存。

`POST /api/v1/tasks/<id>/cancel` 给 `pending`/`running` 任务加了终态 `cancelled`：`error_code=task_cancelled`，结果里 `acceptance=cancelled`、`final_verdict=FAIL`、`demo_completed=false`，不是成功。运行中的任务先取消它的 asyncio 句柄并有界等待（30 秒）让清理跑完，再结算；已经记下的结果分支与 failed/interrupted 同样先存 bundle 再删 intake，未记下但 intake 上已有期望引用的按 M14 同样补记，状态保持 `cancelled`，所以 `--import-task` 与 `GET /bundle` 对 cancelled 同样可用（完成口径不变：普通跑任务仍只在 `completed` 时自动写回，`--push` 仍只在 `completed` 时推）。对终态任务重复取消是幂等 no-op，返回原状态。取消只对持有任务库的进程有效：非 owner 进程返回 503，不替别的进程改状态。

`POST /api/v1/tasks/<id>/retry` 只接受 `failed`/`interrupted`/`cancelled`，其余状态 409。它新建任务（新 id，不走幂等键去重），复用原 intent、codebase 路径和创建时保存的 options——options 落在新增的 `options_json` 列里，旧库启动时自动补列、不改已有行。原 codebase 路径已经不存在时返回 409「codebase is no longer available」：上传型任务的 intake 已在终态结算时删除，没有原始快照可重建，不假装能从 bundle（只有结果分支）重跑。确定性演示的重试与创建一样受 `DETERMINISTIC_EXECUTOR` 开关约束。

CLI 同步三个入口：`--list-tasks`（`--status`/`--limit`/`--offset`，`status=listed`、0 退出）、`--cancel-task <id>`（summary 如实是 cancelled，仍非 0 退出）、`--retry-task <id>`（创建新任务并等到终态，带 `--codebase` 且 completed 时与普通跑任务一样写回结果分支；显式 `--push` 同样只在 completed 时推）。

附带修复本地开发机的骨架回归缺口：owner 锁原先只有 POSIX `fcntl`，Windows 开发机上任务库全链路（集成生命周期、双进程）直接导入失败。现按平台分流——POSIX 用 `flock`、Windows 用 `msvcrt` 字节锁，独占/非阻塞/关闭释放的语义不变，双进程测试在两种平台上都验证。发布锁的 Windows 分支原先在等锁进程上先写字节 0、撞已锁区域直接 PermissionError，改为先看文件大小再轮询抢锁。同轮还修了三个同类跨平台产品缺陷：沙箱镜像 pin 读取的 `O_NOFOLLOW`/`fchmod` 平台守卫（Windows 上原是直接 AttributeError，且无 `O_NOFOLLOW` 时显式查 `is_symlink()` 保住不跟随语义）、Generator 路径重映射不再只认宿主绝对路径（模型发出的 POSIX 绝对路径在 Windows 上会漏过重映射、指回原 codebase，正是缺陷 19 的同类问题）、intake 删除对只读 git 对象文件的可写重试（Windows 上删不掉对象文件会让已结算任务的副本残留）。测试侧子进程 helper 显式带 `PYTHONPATH`、symlink 权限不足的用例按既有模式 skip——这些是骨架缺口不是产品行为：Linux CI 不受影响。

未做：多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树、把钉改成 registry digest、向外部仓库推镜像、容器逃逸证明、intake 快照重建后重试、跨进程取消活进程任务、删除任务。

## M17

M16 的重试留下一个洞：CLI 上传型任务的 codebase 在 API 的 `.agentforge/intake/<token>/` 里，终态结算删掉副本后，原路径必然不存在，retry 只能 409——等于 CLI 场景下重试基本不可用。

现在创建任务时（执行开始前）就把 intake 的 HEAD 导成单引用 bundle，存在任务库旁的 `results/<task-id>.origin.bundle`，与结果 bundle 同卷同生命周期。快照只存一次：重复创建、运行中再进来都不覆盖它；导出用的临时引用 `agentforge/origin-<task-id>` 用完即删，不留在 intake 里。retry 时原路径还在就照旧复用；已经不在时从快照重建一份全新的 intake 副本（新 token、`main` 指向快照提交、工作树干净），再以它创建新任务——新任务同时给自己存快照，所以 retry 可以链式进行。重建找不到快照、快照损坏或不是恰好那一条引用时，仍然 409「codebase is no longer available」，不编造代码。直接本地路径型任务不做快照：它们的路径不归 intake 结算删，本来就能复用。快照在创建期失败只记警告、不阻断任务，只是那次任务以后无法这样重建。

终态结算语义不变：仍然删自己那份 intake；变的是删之前 HEAD 已经有一份独立副本，所以删除不再等于失去重试起点。`--import-task`、`GET /bundle`、`--push` 口径与 M16 完全一致，CLI 不需要新参数，`--retry-task` 对上传型任务现在能走到终态而非半路 409。

未做：多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树、把钉改成 registry digest、向外部仓库推镜像、容器逃逸证明、跨进程取消活进程任务、删除任务、快照保留期/配额清理（当前与结果 bundle 一样随任务库长期保留，体积受上传上限约束）。

## M18

`DELETE /api/v1/tasks/<id>` 删除一个任务及其全部留存物，语义按顺序分层：

- 不存在的 id 返回 404；`pending`/`running` 返回 409，拒绝理由是状态本身——先 `--cancel-task` 进入终态再删，不允许把正在跑的 worker 底下的文件抽走。重复删除第二次是 404（第一次 204）。
- 非 owner 进程在动任何东西之前就返回 503，只读进程删不了任务。
- 启用了 persistence 时，先在一个事务里删 Postgres 侧通道记录（contracts/evaluations/traces/scores 按子先父后、再 sprints、最后 task 行）；这一步失败返回 503，任务原样保留。没启用 persistence 就跳过这步——记录层本就没写过。
- 然后删本地留存物：任务库旁的 `<id>.bundle` 与 `<id>.origin.bundle`、以及这个任务自己那份还残留的 intake（正常终态结算已经删了它，这步是给结算失败留副本兜底的）。results 目录是符号链接时整单拒绝，不穿过链接删文件；符号链接的 bundle 文件只删链接本身。别的任务的 bundle 与 intake 不碰。
- 最后删 SQLite 任务行并清进程内缓存。本地留存删失败返回 500 且任务行保留，可直接重试删除（Postgres 侧此时已删干净，重试是幂等 no-op 后继续本地步骤）。

删除不可逆：completed 任务删掉后 results bundle 也没了，`--import-task` 与 `GET /bundle` 都不再可用——这正是删除的含义，但它只由显式 DELETE 触发，不自动发生在任何任务终态上。CLI 对应 `--delete-task <id>`，成功打印 `status=deleted` 并以 0 退出；任务不在终态时 API 的 409 原样透传为非 0 退出。鉴权与其它受保护路由一致，空/错密钥 401。

未做：多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树、把钉改成 registry digest、向外部仓库推镜像、容器逃逸证明、跨进程取消活进程任务、批量删除、快照保留期/配额清理。

## M19

任务库旁的 result/origin bundle 以前只增不减。现在有了保留期清理，触发点是启动时（`bind` 后）与每次创建任务时（与既有内存任务清理并列），扫描只做两件事：

- **过期**：任务已终态、且终态时间（`completed_at`）距今超过 `RESULT_BUNDLE_RETENTION_DAYS`（严格大于，恰好满期保留）。保留期默认 0 = 不过期——completed 任务的 bundle 可能是其结果分支的唯一副本，默认不贸然删，运维按量显式设置。
- **孤儿**：bundle 的名字里有合法 task id、文件存在、但任务库里没有对应行。它没有任何入口能再被服务到（bundle 下载与重试都经任务行），与年龄无关直接删。

永不删的边界同样明确：`pending`/`running` 任务的 bundle（origin bundle 在创建时就存在、此时还没有终态时间）、终态时间缺失的遗留行、名字不是 `<uuid>(.origin).bundle` 的外来文件。没有绑定任务库（内存模式）或非 owner 只读进程时扫描是 no-op——没有可信的名册就无法判定孤儿。results 目录不可信（符号链接）时整轮跳过。逐文件删除失败只计数记日志，不阻断启动或建任务。

未做：多 worker、UI、生产发布、自动 merge、默认 push、force-push、把结果 checkout 到工作树、把钉改成 registry digest、向外部仓库推镜像、容器逃逸证明、跨进程取消活进程任务、批量删除、按总容量配额清理、删除 PostgreSQL 侧通道的过期记录（那是另一套留存，默认随任务行删除一起走）。

## M20

清掉全套件最后一个 xfail：`AgentState` 只有 TypedDict、没有运行时验证（自评报告 P3）。定位后确认配置可配置性那组（temperature 已走配置）本来就通过，唯一 xfail 是这个验证问题——AGENTS.md 里那行「P3 配置可配置性 (xfail)」的标签挂错了问题。

解法不是把状态换成 Pydantic BaseModel：LangGraph 按 TypedDict 通道合并节点输出，换模型等于拆图的运行方式。保留 TypedDict，补一层 `validate_agent_state` 运行时验证（字段类型、Default-FAIL 合同状态二值、sprint 指针一致性、计数非负、plan 与 contract 的条目形状；缺键放行以兼容节点部分更新），并在图的 `_traced` 包装器里对每个节点产出、以及运行入口对初始状态强制执行——验证不通过抛 `ValueError`，不走 side-channel 静默吞。validation 文件里那条测试从「预期失败」改为断言验证机制真实拦得住坏状态。

未做：同上（多 worker/UI/生产发布等仍在范围外），以及按总量配额清理与 PostgreSQL 侧通道独立过期策略。

## M21

保留期之外再加总量配额：`RESULT_BUNDLE_MAX_TOTAL_BYTES`（默认 0 = 不限）封顶 `results/` 下 result/origin bundle 的总字节数，与 M19 同一个扫描周期、同一批触发点（启动与每次创建任务），且与保留期相互独立——保留期关着（默认）配额照样生效。

淘汰语义是按任务整体、不是按文件：扫描先按 M19 规则删掉孤儿与过期文件，剩余 bundle 总量超限时，从终态时间最旧的任务开始整组淘汰（它 result 与 origin 一起删），直到达标或没有可淘汰任务为止。按任务为单位是因为半删的任务看起来保留了、重试却会 409。终态时间并列时按 task id 排序，保证每次扫描淘汰顺序确定。`pending`/`running` 任务的 bundle 永不淘汰——origin bundle 在创建时就存在、此时还没有终态时间；如果仅受保护文件就超限，扫描记警告后停手，额度宁可超也不动在跑任务。配额只计算文件名形如 `<uuid>(.origin).bundle` 的文件，外来文件不计入、也不删。

未做：同上清单，以及 PostgreSQL 侧通道记录的独立过期策略、按量给单个任务 bundle 设单文件上限。

## M22

PostgreSQL 侧通道记录（trace/evaluations/sprints/contracts/scores 加 PG 任务行）有了独立过期清理：`PERSISTENCE_RETENTION_DAYS`（默认 0 = 永不删）设定后，终态超过保留期的任务记录被整组删除（复用任务删除的同序删除，一个事务）。到期判定看 **SQLite 任务行**的终态时间，不用 PG 行的时间戳——recorder 只在图正常结束时写 completed/failed，中断与取消的任务在 PG 里永远停在 pending，按 PG 时间判定会让它们的记录永不过期。SQLite 行本身与 bundle 不受此清理影响（归 M19 管），过期后任务查询照常、只是 trace 端点 404、eval 返回空。

触发点：启动时（PG 初始化成功后、与 bundle 扫描并列）与每次创建任务时；内存模式与非 owner 进程算不出到期名单、直接跳过；数据库不可达只记警告、记录留待下轮，绝不阻断启动或建任务（recorder 的既有原则）。默认关着时行为与从前完全一样。

未做：同上清单，单任务 bundle 单文件上限。

## M23

单文件上限补上最后一块拼图：`RESULT_BUNDLE_MAX_FILE_BYTES`（默认 0 = 不限，写死在导出层的 32 MiB 硬顶仍然有效）。语义分两层，且与总量配额刻意不同层——配额按任务成组淘汰，这个按**文件**：

- **落库时拒绝**：result bundle 与 origin 快照共用同一个存储咽喉点，超限 payload 不落盘。结果包被拒绝时任务照常终态、但 bundle 不可用，intake 原样留在盘上（结算既有失败路径）等运维处置；origin 被拒绝时 retry 回落到既有 409。恰好等于上限可存（严格大于才拒）。
- **清理时淘汰**：扫描把终态任务的已存超限文件删掉（统计新增 `oversized`），哪怕它还没到保留期、配额也没超——单文件上限就是要保证任何单个文件不长期躺在盘上；同任务的小文件不受牵连。`pending`/`running` 文件豁免：上限在任务运行中被调小时，不抽走它创建期存下的快照。

未做：同上清单。

## M24

批量删除落地在 `POST /api/v1/tasks/batch-delete`，与 M18 单任务删除共用同一条实现路径（单个端点内部抽成 `_delete_one_task`，批量只是逐个调用）：请求是 1–100 个 task_id 的列表，重复 id 只处理一次，处理顺序即请求顺序。响应恒为 200 的逐项结果：删掉的进 `deleted`，被拒的进 `failed` 并带与单删一致的 error_code（`not_found`/`not_terminal`/`persistence_unavailable`/`worker_busy`/`artifact_failed`），`total` 是去重后的条数。空列表、超 100 个、非法 uuid 才是 422。

事务边界说清楚：没有跨条目原子性。每条按单删顺序自成一个事务（PG 一事务先行提交，本地 artifacts 与行随后），前一条的失败不回滚、也不阻断后面——某条 PG 不可用或 artifacts 卡住只记它自己的失败行。所以批量删除适合当清理工具用：结果里剩下的就是需要逐个人工处置的那批（多半是先取消再删，或删不掉的残留）。单删的 204/404/409/500/503 映射跟批量共用同一份 outcome 码表，不会出现两个端点语义漂移。CLI 没有加批量入口，单任务 `--delete-task` 仍在，批量精确控制走 API。

未做：同上清单。

## 已知风险

- 任务库同一时间只有一个写进程。这是故意的限制，不是多 worker 执行。
- 确定性路径是演示。`completed` 只表示分支写完，不表示 PGE 验收通过。
- 发布用跨进程文件锁。锁在临时目录，按仓库路径分开。
- 进程在 git 提交或写出结果分支之后、把分支名写进 `result_branch` 之前退出时，任务是 `interrupted`（或已经收成 `failed` 但没记下分支）。如果这份 intake 上已经有 `refs/heads/agentforge/<task-id>`，结算会导出这一条并补记 `result_branch`，状态仍是 failed 或 interrupted，不能当成成功。只写在错误说明里、intake 上没有的名字不会被导出。已经记下但并不存在的名字不会改用期望名顶替。
- `executor` 持有 Docker socket。`api` 不挂 socket、不以 root 运行、镜像里没有 docker CLI。沙箱容器不挂 socket、不带宿主环境、无网络。执行端被攻破仍然等于宿主 Docker 权限；容器逃逸不在这条边界里被证明不可能。
- 沙箱钉是执行端卷上的本地 image ID，不是 registry digest。普通重启不会跟着 `SANDBOX_IMAGE` 标签走。有意重建镜像后要按 `docs/sandbox.md` 显式刷新，否则仍用旧 ID；旧 ID 被删掉时运行失败，不会悄悄改用新标签。
- 没有配置 `DEEPSEEK_API_KEY` 时真实模型 smoke 不会跑，job 报 "not run" 而不是通过。缺密钥时任务失败，不向用户要密钥，也不发起模型请求。
- 重试时原 `codebase_path` 已不存在的任务靠创建期的 origin 快照重建（M17）；没有快照（非 intake 路径已删、创建期快照失败、快照损坏）时仍 409，不假装能重建。bundle 留存现在受保留期、配额与单文件上限约束（M19/M21/M23）：默认都不限，设置 `RESULT_BUNDLE_RETENTION_DAYS`、`RESULT_BUNDLE_MAX_TOTAL_BYTES` 或 `RESULT_BUNDLE_MAX_FILE_BYTES` 后，过期的、被配额淘汰（最旧任务优先、整组删）的或超单文件上限的 bundle 会被删/拒存——设太激进会让老任务的 `--import-task` 与重试失去数据（超限结果包被拒存时 intake 原样保留在盘上，靠运维处置而非自动恢复）；取消也只对任务库 owner 进程有效，非 owner 进程返回 503。
- Windows 无 symlink 权限（WinError 1314）时相关安全用例在本地机 skip，Linux CI 照常执行；这不改变产品代码对 symlink 的拒绝逻辑。
- 删除任务跨 Postgres、本地文件、SQLite 三处不是一个原子事务：顺序是 Postgres 先删、本地留存次之、任务行最后。本地步骤失败时任务行还在、可重试删除，但此后 trace 端点会 404（记录已删）而任务本身还在，直到重试删完。
- 侧通道保留期（M22）到期后，trace/eval 端点对该任务分别返回 404/空列表，即使 SQLite 任务行与 bundle 还在——排查老任务时先确认保留期配置，别把"记录已按期清理"误读成任务丢失。
