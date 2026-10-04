"""Executable check for the many-to-many ORM rules in toy-repo/CONVENTIONS.md.

Why this file exists
--------------------
`toy-repo/pyproject.toml` pins `sqlmodel>=0.0.14`, which resolves to 0.0.47.
Under that version, **two** conditions must hold for a many-to-many relationship
to configure at all — and one of them directly contradicts the project's own
mandatory type-annotation convention:

===============================================  ==========================================
写法                                              结果（实测）
===============================================  ==========================================
Core ``Table(...)`` 作 ``link_model``             ❌ 类定义时 ``TypeError``
``SQLModel(table=True)`` 链接类 + **无**未来注解   ✅ 通过
``SQLModel(table=True)`` 链接类 + ``from __future__`` ❌ mapper 配置失败
``Mapped[list[T]]`` + 未来注解                     ❌ mapper 配置失败
===============================================  ==========================================

CONVENTIONS.md 第 6 条要求**所有**模块使用 ``from __future__ import annotations``。
模型模块一旦同时声明 ``Relationship``，mapper 配置就会失败 —— 而 mapper 配置是全局的，
**整套测试会一起变红**。Generator 在 2026-10-04 反复踩这个坑，自己写了
``test_debug_mappers.py`` 排查也没找到原因。

所以约定写成：链接表用 ``SQLModel`` 类，且声明 ``Relationship`` 的模型模块
**豁免**未来注解要求。本文件把这两条钉住，避免规范悄悄失效。

失败变体放在**子进程**里验证：一个配置失败的 mapper 会留在全局 registry 中，
让之后任何 ``configure_mappers()`` 都失败，污染同进程的其他测试。
"""

import subprocess
import sys
import uuid

from sqlalchemy.orm import configure_mappers
from sqlmodel import Field, Relationship, SQLModel

# 注意：本模块**故意不**使用 `from __future__ import annotations`。
# 这正是被测约定的一半 —— 下面的模型就是"可用写法"的活样本。

class ConvTag(SQLModel, table=True):
    """Reference model — the 'many' side."""

    __tablename__ = "conv_tags"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, max_length=50)


class ConvNoteTagLink(SQLModel, table=True):
    """The documented link-table idiom: a SQLModel class, not a Core Table."""

    __tablename__ = "conv_note_tags"

    note_id: uuid.UUID = Field(foreign_key="conv_notes.id", primary_key=True)
    tag_id: int = Field(foreign_key="conv_tags.id", primary_key=True)


class ConvNote(SQLModel, table=True):
    __tablename__ = "conv_notes"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    title: str = Field(max_length=200)
    tags: list[ConvTag] = Relationship(link_model=ConvNoteTagLink)


def test_documented_pattern_configures():
    """链接表用 SQLModel 类 + 模型模块不用未来注解 → 可用。"""
    configure_mappers()

    assert "tags" in ConvNote.__mapper__.relationships


def _run_in_subprocess(source: str) -> subprocess.CompletedProcess[str]:
    """执行一段模型模块源码，返回结果（隔离进程，避免污染全局 mapper registry）。"""
    return subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


_PROLOGUE = """
import uuid

from sqlalchemy.orm import configure_mappers
from sqlmodel import {imports}

"""

_LINK_CLASS = """
class Tag(SQLModel, table=True):
    __tablename__ = "{prefix}_tags"
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, max_length=50)


class NoteTagLink(SQLModel, table=True):
    __tablename__ = "{prefix}_note_tags"
    note_id: uuid.UUID = Field(foreign_key="{prefix}_notes.id", primary_key=True)
    tag_id: int = Field(foreign_key="{prefix}_tags.id", primary_key=True)


class Note(SQLModel, table=True):
    __tablename__ = "{prefix}_notes"
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    tags: {annotation} = Relationship(link_model=NoteTagLink)


configure_mappers()
print("CONFIGURED")
"""

_CORE_TABLE = """
class Tag(SQLModel, table=True):
    __tablename__ = "{prefix}_tags"
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, max_length=50)


LinkTable = Table(
    "{prefix}_note_tags",
    SQLModel.metadata,
    Column("note_id", ForeignKey("{prefix}_notes.id"), primary_key=True),
    Column("tag_id", ForeignKey("{prefix}_tags.id"), primary_key=True),
)


class Note(SQLModel, table=True):
    __tablename__ = "{prefix}_notes"
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    tags: list[Tag] = Relationship(link_model=LinkTable)


configure_mappers()
print("CONFIGURED")
"""


def test_future_annotations_break_relationship_resolution():
    """项目原本强制的未来注解，正是让 mapper 配置失败的原因。

    这是本文件存在的核心理由：CONVENTIONS.md 第 6 条与 demo 任务互斥，
    所以第 8 节必须给出豁免。
    """
    source = (
        "from __future__ import annotations\n"
        + _PROLOGUE.format(imports="Field, Relationship, SQLModel")
        + _LINK_CLASS.format(prefix="fa", annotation="list[Tag]")
    )

    result = _run_in_subprocess(source)

    assert result.returncode != 0, "预期配置失败，但它通过了 —— 约定可能已过期"
    assert "InvalidRequestError" in result.stderr
    assert "list[Tag]" in result.stderr


def test_core_table_as_link_model_is_rejected():
    """Core Table 作 link_model 在任何注解风格下都不可用（类定义时就抛）。"""
    source = (
        _PROLOGUE.format(imports="Column, Field, ForeignKey, Relationship, SQLModel, Table")
        + _CORE_TABLE.format(prefix="ct")
    )

    result = _run_in_subprocess(source)

    assert result.returncode != 0
    assert "Boolean value of this clause is not defined" in result.stderr


def test_no_future_annotations_is_the_working_combination():
    """反向确认：去掉未来注解后，同一份模型源码能配置成功。"""
    source = (
        _PROLOGUE.format(imports="Field, Relationship, SQLModel")
        + _LINK_CLASS.format(prefix="nofa", annotation="list[Tag]")
    )

    result = _run_in_subprocess(source)

    assert result.returncode == 0, result.stderr
    assert "CONFIGURED" in result.stdout


def test_string_annotation_also_configures():
    """手写字符串注解是**可用**的 —— 它与未来注解并不等价。

    2026-10-04 的一次真实运行里，Evaluator 把 mapper 失败归因为
    ``tag.py`` 里的 ``list["Note"]``（"the deferred string annotation …
    the exact failure mode CONVENTIONS 8.2 warns about"）。实测这个归因是错的：
    同模块的手写字符串注解照样配置成功，SQLAlchemy 会按类名在 mapper registry
    里解析它。把这条钉住，免得下次再往这个方向排查。
    """
    source = (
        _PROLOGUE.format(imports="Field, Relationship, SQLModel")
        + _LINK_CLASS.format(prefix="sa", annotation='list["Tag"]')
    )

    result = _run_in_subprocess(source)

    assert result.returncode == 0, result.stderr
    assert "CONFIGURED" in result.stdout
