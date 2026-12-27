"""Measure bilingual top-five retrieval on toy-repo with the configured local embedding model.

Run from the project root with python -m scripts.measure_retrieval. This scores
normalized vectors directly, without updating a running service's database.
"""
from __future__ import annotations

import json
from pathlib import Path

from src.config import settings
from src.retrieval.chunking import chunk_directory, split_markdown_sections
from src.retrieval.embeddings import embedding_generator

ROOT = Path(__file__).resolve().parents[1] / "toy-repo"

# English and Chinese share the same expected (path, symbol or heading).
CASES = (
    ("src/services/user.py", "hash_password", "Hash a user password", "如何对用户密码进行哈希处理"),
    ("src/services/tag.py", "delete_tag", "Delete a tag by its ID", "按编号删除标签"),
    ("src/services/note.py", "create_note", "Create a note and save it to the database", "创建笔记并保存到数据库"),
    ("src/exceptions.py", "register_exception_handlers", "Register FastAPI exception handlers", "注册异常处理器"),
    ("src/services/note.py", "get_note", "Look up a note by ID", "根据编号获取一条笔记"),
    ("src/routers/user.py", "list_users", "Paginated user list endpoint", "分页查询用户列表的接口"),
    ("src/schemas/note.py", "NoteRead", "Schema for a note read response", "读取笔记时返回的数据结构"),
    ("src/database.py", "get_db", "Provide an async database session for requests", "为请求提供异步数据库会话"),
    ("src/services/tag.py", "update_tag", "Update a tag in the database", "更新数据库里的标签"),
    ("CONVENTIONS.md", "4. 数据库会话管理", "Transaction and session management rules", "数据库会话管理规范"),
    ("CONVENTIONS.md", "8.1 链接表必须是 `SQLModel` 类，不能是 Core `Table`",
     "Requirements for SQLModel link tables", "多对多关联的链接表必须用什么类型"),
    ("CONVENTIONS.md", "5.2 测试必须真的覆盖本次实现的功能",
     "Which changes must regression tests cover?", "测试必须覆盖哪些新功能"),
)

# These require information beyond just the symbol or the section title.
BEHAVIOR_CASES = (
    ("src/services/tag.py", "get_all", "Return all tags without pagination", "不分页返回全部标签"),
    ("src/services/user.py", "create_user", "Reject duplicate email during signup", "注册时拒绝已存在的邮箱"),
    ("src/models/note.py", "Note", "Which table has a foreign key to its owner?", "哪个表有指向所有者的外键"),
    ("src/models/tag.py", "Tag", "Tag name unique constraint and maximum length", "标签名唯一约束和长度限制"),
    ("CONVENTIONS.md", "2. 分层架构", "May a router directly access the database?", "路由能直接操作数据库吗"),
    ("CONVENTIONS.md", "3. 错误处理", "Which exception maps to HTTP 409?", "哪种异常对应 HTTP 409"),
)


def corpus() -> list[tuple[str, str, str]]:
    chunks = chunk_directory(str(ROOT))
    cases = [(Path(c.file_path).as_posix(), c.chunk_name, c.content) for c in chunks]
    sections = split_markdown_sections((ROOT / "CONVENTIONS.md").read_text(encoding="utf-8"))
    cases.extend(("CONVENTIONS.md", heading, body) for heading, body in sections)
    return cases


def evaluate() -> dict:
    items = corpus()
    targets = [(path, name) for path, name, _ in items]
    cases = CASES + BEHAVIOR_CASES
    missing = [(path, name) for path, name, *_ in cases if (path, name) not in targets]
    if missing:
        raise ValueError(f"Fixture has changed. Review missing targets: {missing}")
    vectors = embedding_generator.generate_index_embeddings(items)
    if len(vectors) != len(items):
        raise ValueError("Missing corpus embeddings")
    scores = {}
    for language, column in (("en", 2), ("zh", 3)):
        ranks = {}
        for case in cases:
            query = embedding_generator.generate_embedding(case[column])
            # All vectors are normalized by EmbeddingGenerator, so the dot
            # product has exactly the same ordering as pgvector cosine similarity.
            similarity = [sum(a * b for a, b in zip(query, v, strict=True)) for v in vectors]
            ranked = sorted(range(len(items)), key=similarity.__getitem__, reverse=True)
            rank = next(i for i, idx in enumerate(ranked, 1) if targets[idx] == case[:2])
            ranks[case[1]] = rank
        scores[language] = {
            "hit_at_1": sum(r == 1 for r in ranks.values()),
            "hit_at_5": sum(r <= 5 for r in ranks.values()),
            "ranks": ranks,
        }
    return {
        "model": settings.EMBEDDING_MODEL,
        "use_symbols": settings.EMBEDDING_USE_SYMBOLS,
        "chunks": len(items),
        "cases_per_language": len(cases),
        "scores": scores,
    }


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
