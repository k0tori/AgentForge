# demo 跑通了（2026-10-04）

> 原始数据：`docs/validation/runs/convention-fix-pass-2026-10-04.json`
> 模型：`deepseek-flash`　任务：`Add a Tag resource following existing patterns,
> with Note-Tag many-to-many relationship`

---

## 结果

```
final_verdict   = PASS
sprint          = 4 / 4
retry_count     = 0
replan_count    = 1
error           = None
cost            = ¥0.9437   (7 分 08 秒 / 849,622 tokens)
```

**产物是真的**（这一课贯穿了整个 2026-10-04：`final_verdict` 不能单独作为依据）：

```
/tmp/af-v2/clean-toy/
  src/models/note_tag_link.py   ← 链接表，SQLModel 类
  src/models/note.py            ← tags: list[Tag] = Relationship(link_model=NoteTagLink, ...)
  src/models/tag.py             ← notes: list["Note"] = Relationship(link_model=NoteTagLink, ...)
  src/schemas/{tag,note}.py
  src/services/{tag,note}.py
  src/routers/{tag,note}.py

python -m pytest -q  →  45 passed   (基线是 15，新增 30 个测试)
```

**这是这个 demo 第一次真正跑通。** 此前归档在 `toy-repo/` 的产物只实现了 Tag CRUD，
没有多对多；多对多那部分从未被解决过。

---

## 产物遵守了刚写下的约定

```
✓ src/models/tag.py             未使用未来注解
✓ src/models/note.py            未使用未来注解
✓ src/models/note_tag_link.py   未使用未来注解
```

```python
# src/models/note_tag_link.py —— 正是 CONVENTIONS.md 第 8.1 节的写法
class NoteTagLink(SQLModel, table=True):
    __tablename__ = "note_tags"
    note_id: uuid.UUID = Field(foreign_key="notes.id", primary_key=True)
    tag_id: int = Field(foreign_key="tags.id", primary_key=True)
```

```python
# src/models/note.py —— 正是第 8.2 节的写法（模块开头没有 future import）
from sqlmodel import Field, Relationship, SQLModel
from src.models.note_tag_link import NoteTagLink
from src.models.tag import Tag

class Note(SQLModel, table=True):
    ...
    tags: list[Tag] = Relationship(
        back_populates="notes",
        link_model=NoteTagLink,
        sa_relationship_kwargs={"lazy": "selectin"},
    )
```

Generator 读懂了规范并照做。Guide 层的修正直接反映在了产物上。

---

## 值得单独说的一点：最后一个 Sprint 是"零写入"通过的

```
generator_stuck = True
writes_completed = 0
loop_stop_reason = iteration_budget
```

最后一次尝试**一个文件都没写**，却被判 PASS —— 因为前面几个 Sprint 已经把工作 merge 进
codebase，最后一个 Sprint 的验收标准由**已存在**的代码满足。

放在 2026-10-04 早些时候，这正是会**假失败**的场景：diff 为空 → Evaluator 说"文件不存在"
→ Default-FAIL 卡死。现在它从 `=== CURRENT FILES ===` 的当前状态里核验，
正确地判了 PASS。缺陷 16 的修复在这里得到了最好的证明。

---

## 这一路修了什么（按因果链）

| # | 修复 | 没有它会发生什么 |
|---|---|---|
| 1 | **缺陷 14** retry 只读死循环 | Generator 第 3 次重试时连要修的文件都读不了，永远 0 写入 |
| 2 | **缺陷 15** 合同缺"能不能跑" | 结构对但跑不起来的代码会被判 PASS 并 merge |
| 3 | **缺陷 1** 多 Sprint 推进 | Planner 拆 5 个 Sprint，Generator 只做第 1 个，后面的标准永不满足 |
| 4 | **缺陷 12** diff 截断 | 11,896 字符的 diff 只看得到 8,000，被截掉的被说成"不存在" |
| 5 | **缺陷 16** replan 回滚 + 当前状态 | replan 在已完成的 codebase 上重跑；零 diff 无法被验证 |
| 6 | **方案 A** 修正互斥的强制规范 | mapper 配置失败 → 整套测试一起红 → 多对多永远做不出来 |
| 7 | Sensor 返回失败用例名 | Evaluator 只能报"1 个测试失败"，Generator 无从下手 |

第 6 条是最后一块拼图，也是**唯一不在 Harness 层的一块**：它暴露的是
**项目自己的规范与自己的 demo 任务互斥**。

---

## 与历次运行对比

| 运行 | 到达 Sprint | verdict | codebase 状态 |
|---|---|---|---|
| 修复前（批次 4-prime 之前） | 1（永远） | FAIL | 无产物 |
| 批次 4-prime | 1 | FAIL | 无产物 |
| 批次 4b | 3（阶段一 4） | FAIL | 34 passed |
| 批次 4c（缺陷 16） | 4 | FAIL | 23 passed |
| 方案 A（规范修正） | 1 | FAIL | 干净（回滚生效） |
| **方案 A + Sensor 粒度** | **4 / 4** | **PASS** | **45 passed** |

---

## 复现

```bash
git -C <repo> archive a18576d toy-repo | tar -x -C /tmp/af-v2
mv /tmp/af-v2/toy-repo /tmp/af-v2/clean-toy
for f in user note; do
  git -C <repo> show HEAD:toy-repo/src/models/$f.py > /tmp/af-v2/clean-toy/src/models/$f.py
done
cp <repo>/toy-repo/CONVENTIONS.md /tmp/af-v2/clean-toy/CONVENTIONS.md   # 修正后的规范
python scripts/run_demo.py --codebase /tmp/af-v2/clean-toy --out /tmp/af-v2/out/r.json

cd /tmp/af-v2/clean-toy && python -m pytest -q    # 独立验证产物，不要只信 verdict
```

> **注意**：`final_verdict` 两个方向都不可单独采信。2026-10-04 出现过
> "PASS 但代码跑不起来"（缺陷 15），也出现过 "FAIL 但产物可用"（批次 4b）。
> 结论必须来自**独立跑一次产物测试**。
