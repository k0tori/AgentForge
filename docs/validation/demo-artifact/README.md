# demo 产物归档（2026-10-04 跑通的那一份）

**这不是手写的参考实现，是 PGE 循环真实跑出来的产物。** 原样拷贝自验证 fixture
`/tmp/af-v2/clean-toy`，未做任何修改。

| | |
|---|---|
| 运行记录 | [`../runs/convention-fix-pass-2026-10-04.json`](../runs/convention-fix-pass-2026-10-04.json) |
| 完整叙述 | [`../demo-passed.md`](../demo-passed.md) |
| 模型 | `deepseek-flash` |
| 结果 | `final_verdict = PASS`，Sprint 4/4，无重试，7 分 08 秒 / ¥0.94 |
| 独立验证 | `python -m pytest -q` → **45 passed**（基线 15，新增 30 个测试） |

## 与 `toy-repo/` 里那份产物的区别

`toy-repo/` 里归档的是 **2026-06** 的产物，它**只实现了 Tag CRUD，没有多对多关联**
（全仓搜 `Relationship` 零匹配）。本目录这一份是**完整的**：

- `src/models/note_tag_link.py` —— `NoteTagLink` 链接表
- `src/models/note.py` —— `tags: list[Tag] = Relationship(link_model=NoteTagLink, ...)`
- `src/models/tag.py` —— 反向 `notes: list["Note"] = Relationship(...)`
- 双向 `back_populates`，`sa_relationship_kwargs={"lazy": "selectin"}`

两份并存是有意的：**对比它们，就是对比"多对多没有被解决"和"被解决了"的差别。**

## 为什么这份产物值得单独看

它**逐条遵守**了 `CONVENTIONS.md` 第 8 节的 ORM 惯用法：

```
✓ src/models/tag.py             没有 from __future__ import annotations
✓ src/models/note.py            没有 from __future__ import annotations
✓ src/models/note_tag_link.py   没有 from __future__ import annotations
```

而第 8 节是 2026-10-04 才写下的 —— 在那之前，这条强制规范与 demo 任务互斥，
Generator 无论怎么写都会让 mapper 配置失败、整套测试一起红。
**Guide 层的修正直接反映在了产物上**，这是"约束系统决定产出"最直接的证据。

## 复现

```bash
cd docs/validation/demo-artifact
python -m pytest -q          # 需要 fastapi / sqlmodel / pytest 等依赖
```

或者按 [`../demo-passed.md`](../demo-passed.md) 的步骤重跑整个 PGE 任务。
