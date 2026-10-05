# Toy-Repo 编码规范

> 本文件是 AgentForge 的 Guide 层核心文件。
> Planner 读取它来理解项目模式，Evaluator 的风格评审 Sensor 对照它判断代码合规性。

---

## 1. 命名规范

| 元素 | 规范 | 示例 |
|------|------|------|
| Python 变量/函数/模块 | snake_case | `get_user_by_id` |
| Python 类 | PascalCase | `UserCreate` |
| 数据库表名 | snake_case, 复数 | `users`, `notes` |
| 数据库列名 | snake_case | `created_at`, `owner_id` |
| JSON 字段 | camelCase（由 Pydantic alias 配置） | `createdAt` |
| 路由路径 | kebab-case | `/api/v1/users/{user_id}` |

## 2. 分层架构

每个资源严格遵循四层结构：

```
models/   → SQLModel 数据库模型（table=True）
schemas/  → Pydantic 请求/响应模型（不绑定数据库）
services/ → 业务逻辑层（纯 async 函数，接收 AsyncSession）
routers/  → FastAPI 路由层（只做 HTTP 映射，调用 service）
```

**规则**：
- Router 不直接操作数据库，只调用 Service
- Service 不返回 Response 对象，返回 ORM 模型或 None
- Schema 不继承 SQLModel，保持纯 Pydantic

## 3. 错误处理

使用自定义异常类，由全局异常处理器映射到 HTTP 状态码：

| 异常类 | HTTP 状态码 | 场景 |
|--------|------------|------|
| `NotFoundError` | 404 | 资源不存在 |
| `ConflictError` | 409 | 唯一约束冲突（重复用户名等） |
| `ValidationError` | 422 | 业务规则校验失败 |

**禁止**在 Service 层直接 `raise HTTPException`——统一抛自定义异常，由 `main.py` 注册的 handler 转换。

## 4. 数据库会话管理

- 使用 SQLAlchemy async session
- 通过 FastAPI Depends 注入：`Annotated[AsyncSession, Depends(get_db)]`
- Service 函数接收 `session: AsyncSession` 作为第一个参数
- 事务由 session 自动管理，Service 层不手动 commit/rollback

## 5. 测试规范

- 测试文件放在 `tests/` 目录，命名 `test_{resource}.py`
- 共享 fixture 放在 `tests/conftest.py`
- 使用 `pytest.mark.parametrize` 覆盖边界 case
- 异步测试使用 `pytest-asyncio`，`asyncio_mode = "auto"`
- 每个资源至少覆盖：创建成功、查询成功、更新成功、删除成功、不存在时的错误、唯一约束冲突

### 5.1 自己刚写的测试挂了，先怀疑测试，不要先改实现

**这是本项目实际踩得最多的一条。** 连续两次真实运行的最终失败，
都不是实现坏了，而是**刚写下的断言本身是错的**：

- `assert isinstance(column.type, String)` —— SQLModel 用的是 `AutoString`，
  它**包装** `String` 而不是继承它，这个断言**永远为 False**（见 §8.4）
- 把 `RelationshipProperty` 对象集合直接和字符串比较
- 在 SQLAlchemy 原生 `AsyncSession` 上调 `exec()`

这些情况下改 `src/` 只会把**本来正确**的实现改坏，然后把剩下的预算烧在不存在的问题上。

**判断顺序：**

1. 先读那条断言本身 —— 它断言的东西，框架**真的保证**吗？
   把断言里的值打出来看一眼（`type(x)`、`repr(x)`），不要凭印象。
2. 确认断言无误之后，才去改 `src/`。
3. **绝对不要**为了让套件变绿而删测试、`skip` 测试、或把断言放宽到不检查任何东西 ——
   一个"通过但什么都不验"的套件比红的更糟。

### 5.2 测试必须真的覆盖本次实现的功能

套件全绿**不等于**功能可用。出现过一次：产物 71 个测试全过，
但多对多关系**根本没被任何测试碰到**，`configure_mappers()` 实际是失败的。

写完之后自查：本次新增的每个功能点，有哪个测试**会因为它坏掉而变红**？
如果一个都指不出来，那就是没测。

## 6. 类型注解

- 所有函数参数和返回值必须有类型注解
- 使用 `from __future__ import annotations` 启用延迟求值
- Optional 字段使用 `X | None`，不使用 `Optional[X]`

> **例外：声明了 `Relationship` 的模型模块不使用 `from __future__ import annotations`。**
> 原因见第 8 节 —— 在当前依赖版本下，未来注解会让关系映射（mapper）配置失败，
> 而 mapper 配置是全局的，会导致**整个测试套件一起变红**。

## 7. 文件组织

- 每个资源一个文件（不合并多个资源到同一文件）
- `__init__.py` 保持为空或仅做 re-export
- 配置使用 Pydantic Settings，从环境变量加载

## 8. ORM 惯用法（多对多关联）

本项目用 **SQLModel**。声明多对多关联时必须同时满足下面两条，缺一不可。

### 8.1 链接表必须是 `SQLModel` 类，不能是 Core `Table`

```python
# ✓ 正确
class NoteTagLink(SQLModel, table=True):
    __tablename__ = "note_tags"
    note_id: uuid.UUID = Field(foreign_key="notes.id", primary_key=True)
    tag_id: int = Field(foreign_key="tags.id", primary_key=True)
```

```python
# ✗ 错误 —— 类定义时即抛 TypeError
NoteTagLink = Table(
    "note_tags", SQLModel.metadata,
    Column("note_id", ForeignKey("notes.id"), primary_key=True),
    Column("tag_id", ForeignKey("tags.id"), primary_key=True),
)
```

### 8.2 声明了 `Relationship` 的模型模块**不要**用 `from __future__ import annotations`

```python
# ✓ 正确 —— 该模块开头没有 future import
import uuid

from sqlmodel import Field, Relationship, SQLModel

from .tag import Tag
from .note_tag_link import NoteTagLink


class Note(SQLModel, table=True):
    __tablename__ = "notes"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    title: str = Field(max_length=200)
    tags: list[Tag] = Relationship(link_model=NoteTagLink)
```

一旦该模块带上 `from __future__ import annotations`，注解会变成字符串，
SQLModel 无法解析 `list[Tag]`，mapper 配置报：

```
InvalidRequestError: ... expression "relationship('list[Tag]')" seems to be using
a generic class as the argument to relationship()
```

注意：**手写字符串注解是另一回事，它是可用的。**

```python
tags: list["Tag"] = Relationship(link_model=NoteTagLink)   # ✓ 可以
```

SQLAlchemy 会按类名在 mapper registry 里解析这个字符串。2026-10-04 实测：
同模块与跨模块的手写字符串注解都能通过 `configure_mappers()`。
**看起来等价，实际不等价** —— 失败的是未来注解，不是字符串本身。
所以不要用"手写字符串"来规避本条规定，那没有必要，也没有用。

如果要检查这条约定，**请解析 AST，不要对源码做子串匹配**。注释里出现这句话
（比如解释本约定的注释）会让子串匹配误报 —— 2026-10-04 的一次运行里，
Generator 正因为这个写出了永远失败的断言：

```python
assert "from __future__ import annotations" not in source   # ✗ 会被注释误伤
```

### 8.3 为什么这两条这么严格

mapper 配置是**全局**的：任何一处失败，`configure_mappers()` 会对所有 mapper 抛错，
于是**整个测试套件一起红** —— 表现为大量与本次改动无关的用例失败（user / note / tag 全挂），
非常容易被误判成"环境坏了"而不是"模型写法错了"。

`sa_relationship_kwargs`（例如 `{"lazy": "selectin"}`）与上述正确写法**兼容**，
用不用它不影响能否配置成功。

> 这两条有**可执行检查**，但它是 **AgentForge 仓库自身**的检查
> （`AgentForge/tests/unit/test_toy_repo_conventions.py`），**不属于本仓库**。
> 本仓库**不需要、也不应该创建同名文件** —— 2026-10-04 的一次真实运行里，
> Generator 读到这句话后在本仓库里建了这个文件，写了 4 个有 bug 的断言，
> 于是"测试必须通过"这条强制标准失败，整个 Sprint 被判 FAIL，
> 而真正的多对多实现其实是正确的。详见 `docs/validation/postgres-persistence.md`。
>
> 换依赖版本时若该检查失败，说明本节约定已过期，需要连同检查一起修订。

### 8.4 断言列类型时，别假设 `String`

SQLModel 把 `str` 字段映射成 **`AutoString`**，而 `AutoString` 是一个
`TypeDecorator`，**包装**了 `sqlalchemy.String` —— 它**不是** `String` 的子类。

```python
column = Tag.__table__.c.name

assert isinstance(column.type, String)        # ✗ 永远为 False
assert isinstance(column.type.impl, String)   # ✓ 真正的底层类型
assert column.type.length == 50               # ✓ 更稳：直接断言属性
```

实测（sqlmodel 0.0.47）：

```
isinstance(AutoString(), String)       = False
isinstance(AutoString().impl, String)  = True
```

这条是 2026-10-05 的一次真实运行踩出来的：Generator 写的
`tests/test_tag.py::test_tag_name_is_unique_string` 用第一种写法，
于是**实现完全正确、测试却永远红**，"测试必须通过"这条标准让整个 Sprint 判 FAIL。

**推荐直接断言属性**（`length` / `unique` / `nullable`）—— 它不依赖 SQLModel
内部用哪种类型类，换版本也不会假红。
