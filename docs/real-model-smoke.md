# 真实模型 smoke

真实模型 smoke 只回答一个问题：**在已经配置好凭据的机器上，PGE 循环能不能真的跑起来。**

它不回答"模型写出来的代码好不好"，也不参与确定性闭环。

## 它只在已有凭据时跑

闸门在 `tests/e2e/conftest.py`：

- 凭据已经存在（环境变量或 `.env` 里的 `DEEPSEEK_API_KEY`）→ 收集并运行。
- 没有凭据 → 整个 `tests/e2e` 目录 `skip`，理由写明 `no DEEPSEEK_API_KEY is present`。

闸门**不**向用户要密钥，不写 `.env`，不改用别的模型。判断只有一处：
`src/config.py` 的 `has_model_credential()`，它同时被
`src/workflow/preflight.py::require_pge_ready()` 使用，所以"没有密钥"在两条路径上是同一个定义。

## 它和确定性闭环是两件事

| | 确定性闭环 | 真实模型 smoke |
|---|---|---|
| 入口 | `agentforge --executor deterministic` | `pytest tests/e2e -m real_model` |
| 调模型 | 否 | 是，真实消耗 token |
| `acceptance` | `not_run` | 由 PGE 评估产生 |
| 报告位置 | `test` / `sandbox` / `stack` job | 独立 job `real-model-smoke` |

CI 里它是**单独的 job**。没有 secret 时这个 job 不会变绿成"通过"：它只往 step summary
写一行"not run"，并明确写上这不是 pass。

## 怎么跑

```bash
pytest tests/e2e -m real_model -v --timeout=600
```

`real_model` 标记已注册在 `pyproject.toml`。这些测试同时带 `integration`，所以
`pytest -m "not integration"` 永远不会收集到付费调用。

## 缺凭据时 PGE 任务本身怎么表现

闸门只管 smoke。普通任务没有密钥时不会跳过，而是失败：
`status=failed`、`error_code=missing_model_config`、`final_verdict=FAIL`、
`acceptance=failed`。这条路径由 `tests/integration/test_pge_failures.py` 覆盖。

## 余额不足是独立错误码

provider 返回 HTTP 402 时，任务是 `error_code=model_insufficient_balance`，不是
`model_failed`。它不重试解决不了，也不该被读成"模型请求失败"——账户付不起，
和凭据、网络、模型本身都无关。判定只看数字状态码（异常上或 `.response` 上），
不读响应体，所以 `request_id` 和凭据都不会进日志或落库的错误字段。

## 已知限制

- `final_verdict` 两个方向都不可单独采信（见 `AGENTS.md`）。smoke 跑通之后，结论仍然要来自
  独立跑一次产物测试。
- 沙箱默认是 `docker`。在没有 Docker 的机器上，真实模型 smoke 需要显式 `SANDBOX_MODE=host`，
  否则 `require_pge_ready()` 会以 `sandbox_unavailable` 失败 —— 这是设计如此，不退回宿主执行。
