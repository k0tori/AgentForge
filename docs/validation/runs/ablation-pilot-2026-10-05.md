# C3 消融实验

- 时间：2026-10-05T08:33:32.293326+00:00
- 模型：deepseek-flash
- 每组运行次数：**1**
- 意图：Add a Tag resource following existing patterns, with Note-Tag many-to-many relationship

## 基线（未改动的 fixture）

- 自身测试通过：`True`（passed=15, failed=0, exit=0）
- 已有多对多：`False`（应为 False）

## 各 arm 结果

> `suite_passes` 单独看会骗人：一个**不写测试**的 arm 会继承基线的绿套件。
> 所以它旁边始终列着 `tests_added`。

| arm | 测试通过 | 新增测试 | 多对多 | mapper | 规范 | lint | 达标 | 平均 ¥ |
|---|---|---|---|---|---|---|---|---|
| `bare` | 1/1 | 0.0 | 0/1 | 1/1 | 0/1 | 1/1 | 0/1 | 0.1423 |
| `guides` | 1/1 | 32.0 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 0.6066 |
| `full` | 1/1 | 55.0 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 2.2988 |

`mapper` = 产物模型的 `configure_mappers()` 能否成功（在子进程里实跑）。
`达标` = 多对多存在 ∧ mapper 未失败 ∧ 套件绿。

## 明细

- **bare #0** suite_passes=True (p=15 f=0 exit=0) tests_added=0 many_to_many=False mappers_ok=True conventions_ok=None lint=0 verdict=PASS_WITH_WARNINGS sprint=1/1 writes=0 ¥0.1423
- **guides #0** suite_passes=True (p=50 f=0 exit=0) tests_added=32 many_to_many=True mappers_ok=True conventions_ok=True lint=0 verdict=FAIL sprint=4/5 writes=0 ¥0.6066
- **full #0** suite_passes=True (p=71 f=0 exit=0) tests_added=55 many_to_many=True mappers_ok=True conventions_ok=True lint=0 verdict=FAIL sprint=5/5 writes=0 ¥2.2988
