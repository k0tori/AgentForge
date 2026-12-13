# 提交一个可复查的代码任务

这条路径不调用大模型。它证明任务从 API 到独立分支的闭环，不证明模型写代码的质量。

## 准备

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
export DETERMINISTIC_EXECUTOR=1
```

`DETERMINISTIC_EXECUTOR` 默认关闭。打开之后，下面这条请求把你给出的文件内容提交到副本仓库的新分支。它不执行这段代码，也不跑 pytest/ruff，也不把 `SANDBOX_MODE` 改成 `host`。默认仍是 `docker`。在这个模式下，创建 sprint 工作区会调用执行端的 `prepare`，所以演示也要先有执行端。执行端没起来时这次创建失败，不会改在本机临时目录里做。`SANDBOX_MODE=host` 才会在当前进程里建工作区，那是单独打开的开发模式，不是默认。

任务记录在 SQLite，Compose 里是卷上的 `/var/lib/agentforge/tasks.sqlite`，并且只由一个进程持有写锁。`api` 按 Compose 配置会等 Postgres 健康检查通过才启动。启动第二个写进程时，后来的进程会拒绝成为执行者，不会把前一个进程还在跑的任务标成 interrupted。

## 启动

默认 `docker` 模式用 Compose。下面这一条命令会构建沙箱镜像并启动执行端和 API，不需要再加单独的 sandbox profile。API 容器里没有 Docker socket。工作区目录由执行端在宿主路径 `/var/lib/agentforge/workspaces` 上创建，容器内外是同一条路径。这一步不调用模型，这条演示也不跑 pytest/ruff，但执行端必须已经在听 Unix socket。

```bash
docker compose up -d --build
```

这条命令不带服务名。它会构建沙箱镜像，并带上 `postgres`、`redis`、一次性的 `sandbox`、`executor` 和 `api`。`sandbox` 以退出码 0 结束后镜像留在本地，不常驻，也不挂 Docker socket。依赖没成功时，后面的 `executor` / `api` 不会变成 ready。执行端的安装标识是当前 Compose 项目名。同一台机器上的另一套安装要用另一个项目名，否则两边重启会互相删掉沙箱容器。

受保护的 HTTP 路由需要 `X-API-Key`。没有设置 `API_KEY`，或者值为空，这些路由返回 401，不会放行。健康检查 `GET /api/v1/health` 不需要这个头，响应里也没有密钥。Compose 只在本地启动时注入 `agentforge-local-dev-key`；这个值不写进镜像。要换成本机自己的密钥，先设置非空的 `API_KEY` 再执行上面的命令。下面的 curl 用的就是这个本地值。

默认不会设置 `DETERMINISTIC_EXECUTOR`，所以演示请求会被拒绝。只在要跑下面这条演示时，用同一条不带服务名的命令显式打开，它会按新环境重建 API 容器：

```bash
DETERMINISTIC_EXECUTOR=1 docker compose up -d --build
```

在宿主机准备一份已经有提交的仓库。可以用 toy-repo 的副本。CLI 不会替你 `git init`，也不会改你正在编辑的工作树。

```bash
rm -rf /tmp/toy-copy
cp -a toy-repo /tmp/toy-copy
git -C /tmp/toy-copy init -b main
git -C /tmp/toy-copy -c user.email=you@example.com -c user.name=You add -A
git -C /tmp/toy-copy -c user.email=you@example.com -c user.name=You commit -m "demo baseline"

cat > /tmp/ping.py <<'EOF'
def ping() -> str:
    return "pong"
EOF

agentforge "Add a ping helper without a model" \
  --codebase /tmp/toy-copy \
  --api-url http://127.0.0.1:8000 \
  --api-key agentforge-local-dev-key \
  --change-path src/ping.py \
  --change-file /tmp/ping.py
```

`agentforge` 是上面这个 API 的客户端。它只读取你点名的那个仓库，打包后用 `X-API-Key` 上传。API 把副本放在自己的 `.agentforge/intake/<token>/` 下面再跑任务。任务进入终态后，只删这一份 token。结果分支会先存成 bundle，写在任务库旁边：本地默认是 `.agentforge/results/<task-id>.bundle`，Compose 里是 `/var/lib/agentforge/results/<task-id>.bundle`，和 `tasks.sqlite` 同一个卷。已完成任务一直如此。失败、中断或取消的任务如果已经记下 `result_branch`，并且这条分支就在该任务自己的 intake 上，也按同样的规则先存 bundle 再删副本。记下的名字并不存在时，不用期望名顶替，不存 bundle，只删这份 intake。只有 `result_branch` 缺失或为空时，才看这份 intake 上是否已经有 `refs/heads/agentforge/<task-id>`。引用在，就导出这一条并补记 `result_branch`，状态仍是 `failed`、`interrupted` 或 `cancelled`；引用不在，就不存 bundle，也不补记。不会从错误说明里编造分支名，也不扫别的 token。这样一份 bundle 仍然不是验收通过。所以 `--import-task` 和 `GET /api/v1/tasks/<id>/bundle` 在副本删掉之后，以及 API 容器重建之后，仍然拿到已经存下来的那一条分支；没有 bundle 时 `GET` 是 404。普通跑任务只在 `completed` 时把分支自动写进你的仓库。`--import-task` 也可以写入失败、中断或取消任务的这份引用，但不 checkout，不改工作树，不移动 HEAD，命令仍以非 0 退出，summary 里的状态和错误保持原样。`--push` 只在 `completed` 时推送。Compose 不会把 `$HOME` 或整个宿主家目录挂进 API。API 仍然没有 Docker socket，CLI 也不会把 socket 交回去。

没带密钥、密钥错了，或者 API 没起来，命令以非 0 退出，输出里的 `status` 是 `failed`。空的 `API_KEY` 不会改走本进程。默认 `--executor` 是 `deterministic`。服务器上的 `DETERMINISTIC_EXECUTOR` 仍然默认关闭，所以上面那条带 `DETERMINISTIC_EXECUTOR=1` 的 compose 命令才打得开演示。这条演示不需要 `DEEPSEEK_API_KEY`。

仓库里不能有符号链接。压缩后超过 8 MiB，或展开后超过 32 MiB，会拒绝。没有 HEAD 也会拒绝，并且不会自动做 baseline。

请求字段在 HTTP 里仍是 `intent`。API 收到的 `codebase.path` 是它自己 `.agentforge/intake/` 下的真实目录，不是你宿主机上的路径，也不是镜像里的 `/app/toy-repo`。

同一个 `idempotency_key` 配上完全相同的请求会返回原来的任务。键相同但 intent、路径或文件内容不同，返回 409，不会去改第二个文件。

## 查询

```bash
curl -s http://127.0.0.1:8000/api/v1/tasks/<task_id> \
  -H 'X-API-Key: agentforge-local-dev-key'
```

演示做完时 `status` 为 `completed`，`result.demo_completed` 为 true，`result.acceptance` 为 `not_run`，`result.final_verdict` 为 null。这表示文件已经出现在分支上，传感器没有跑，**不是** PGE 的 PASS。`result.result_branch` 是分支名，`result.code_diff` 是 diff。

不用记任务 id 也能查：`GET /api/v1/tasks/` 是最新在前的列表，可按 `status` 过滤、`limit`/`offset` 分页（默认 50 条、上限 200），`total` 是过滤后总数，行里不嵌完整 `result`。CLI 对应 `--list-tasks`（可带 `--status`/`--limit`/`--offset`，以 0 退出）。取消在跑的任务用 `POST /api/v1/tasks/<id>/cancel`（CLI `--cancel-task <id>`）：它进入终态 `cancelled`，`error_code` 是 `task_cancelled`、`acceptance` 是 `cancelled`、`final_verdict` 是 `FAIL`，**不是成功**，CLI 仍非 0 退出；对已终态任务重复取消只是返回原状态。取消只对持有任务库的进程有效，非 owner 进程返回 503。重试用 `POST /api/v1/tasks/<id>/retry`（CLI `--retry-task <id>`，等新任务到终态）：只接受 `failed`/`interrupted`/`cancelled`，新建任务并复用原 intent、codebase 路径和已保存的 options。上传型任务的 intake 已在终态结算时删掉也没关系：创建任务时已经把 intake 的 HEAD 存成任务库旁的 origin 快照 bundle，重试时据此重建一份新的 intake 副本再跑，可以链式重试；只有本地路径被删且没有快照（或快照损坏）时才返回 409，不会假装能从已删副本重建。

删除一个不再需要的任务用 `DELETE /api/v1/tasks/<id>`（CLI `--delete-task <id>`，成功 `status=deleted`、0 退出）：只接受终态任务，`pending`/`running` 返回 409，要先取消；不存在或已删返回 404。删除会带走任务行、Postgres 侧的 trace/eval 记录、任务库旁的结果与 origin bundle、以及它自己那份残留的 intake，别的任务的文件不碰。删除不可逆——完成后 `--import-task` 与 `GET /bundle` 都不再可用。一次删一批用 `POST /api/v1/tasks/batch-delete`，请求体是 1–100 个 `task_ids`（重复的只处理一次）：响应恒为 200，`deleted` 是删掉的 id，`failed` 逐项给出拒绝原因（`not_found`/`not_terminal`/`persistence_unavailable`/`worker_busy`/`artifact_failed`），没有跨条目原子性——每条独立成败，已删的不回滚，被拒的多半要先取消再删。bundle 本身的留存也可配：`RESULT_BUNDLE_RETENTION_DAYS`（默认 0，永不过期）设为天数后，启动时与新建任务时的扫描会删掉终态时间超过保留期的 result/origin bundle，以及没有任何对应任务行、已经无从服务的孤儿 bundle；运行中的任务与目录里的外来文件不会被碰。总量还有第二道闸：`RESULT_BUNDLE_MAX_TOTAL_BYTES`（默认 0 不限）封顶这些 bundle 的总字节，超限时按终态时间从最旧任务开始成组淘汰（同一任务的 result 与 origin 一起删），运行中任务的 bundle 永不淘汰。还有单文件上限 `RESULT_BUNDLE_MAX_FILE_BYTES`（默认 0 不限）：超限的 bundle 落库时直接拒存（intake 留在盘上待人工处置，origin 被拒则该任务之后无法靠快照重试），已经存下的超限文件会在扫描时被单独删掉（只删超限那一个文件，运行中任务豁免）。Postgres 侧通道记录（trace/eval）另有 `PERSISTENCE_RETENTION_DAYS`（默认 0 不删）：设为天数后，终态超过保留期的任务记录会在启动与新建任务时整组删除——到期判定用本地任务行的终态时间，任务行与 bundle 不受影响，只是 trace 返回 404、eval 返回空；数据库不可达时清理只记警告，不阻断启动或建任务。

成功时 CLI 把同一条 `result_branch` 写进 `--codebase` 的本地分支，不 checkout。默认不 push。工作树不变，`src/ping.py` 不会出现在工作区里，HEAD 也不变。查看提交：

```bash
git -C /tmp/toy-copy rev-parse HEAD
git -C /tmp/toy-copy show <result_branch>:src/ping.py
```

如果本地已经有同名分支，且它不是同一个提交、也不能快进到这个结果，命令以非 0 退出，`error_code` 为 `result_branch_conflict`，那个本地引用保持原样。空密钥或错密钥同样非 0 退出，并且不会写下 `refs/heads/agentforge/`，也不会 push。

要把它交给自己的远端时，再显式加上 `--push`。这不是默认行为。它只推 `refs/heads/agentforge/<task-id>` 这一条，使用非强制快进，不带 `--force`。远端还没有这条分支时会新建。远端已有同名分支且不能快进时，命令以非 0 退出，`error_code` 为 `result_branch_push_rejected`，远端引用保持原样，本地刚写下的结果分支也保持原样。默认远端是 `origin`，可以用 `--remote` 换成另一个远端名或 `file://` 地址。本地写入失败时不会继续 push。`--import-task --push` 走同一条推送。

发布要求副本已经是有提交的 Git 仓库。没有自己的 `.git`，或者还没有 HEAD，会在 `git init`、`add`、`commit`、`worktree` 之前拒绝，不会自动建仓库或 baseline。

结果分支从那个 HEAD 开始。任务相对种子快照改过的路径会整文件放上去：如果那个文件在种子里已经带有未提交的修改，分支上的文件是「脏内容 + 这次修改」，不是只含任务补丁。任务没碰到的脏文件仍只留在工作区，不会进分支，也不会被删掉。`.github` 这类没改到的已跟踪隐藏目录留在 HEAD 版本上。

`.env`、私钥、`credentials.json` 这类路径名不会被新加进分支，已跟踪的同类文件也不会被悄悄删掉。普通文件正文里的秘密不在这份名单里，发布不扫描文件内容。Git LFS、clean/smudge filter，以及把符号链接改成另一种链接，都不支持；配了 filter 会在检出前拒绝，因为 `core.hooksPath` 挡不住 filter。

还没创建提交或分支时，拒绝会说明没有 commit、也没有新分支。如果临时分支已经写出来之后才失败，错误会写出这条分支的名字，并说明它留着复查、不是验收结果。

持有写锁的进程退出后，再启动的进程仍能查到已完成结果。退出时还在 `pending` 或 `running` 的任务会变成 `interrupted`。如果 git 分支已经写出来、数据库还没记成 completed，状态也是 `interrupted`，`demo_completed` 不会变成 true，这条分支不能当成验收通过。若当时已经把分支名写进 `result_branch`，并且分支还在该任务自己的 intake 上，重建后 `GET /bundle` 仍能导出这一份，`--import-task` 可以把它写进另一个仓库的引用，但不会把它收成 completed。若当时还没写下 `result_branch`，但这份 intake 上已经有 `refs/heads/agentforge/<task-id>`，结算会导出这一条并补记 `result_branch`，状态仍是 `interrupted`，不能当成验收通过。只出现在错误说明里、intake 上并没有这条引用的名字不会被导出，也不会被写进 `result_branch`。另一个还活着的进程不会被这次启动收成 interrupted。

真实模型任务不要设置 `executor`（默认 `pge`）。它需要已有的 `DEEPSEEK_API_KEY`，以及 compose 里的执行端和本地沙箱镜像。当前环境没有这份密钥，所以模型质量仍是未验证项。API 容器不挂 Docker socket，也不带 docker CLI；只有执行端持有 socket。沙箱容器本身不挂 socket。
