"""把旧 SQLite `literature.db` 的数据搬到 MySQL。

## 什么时候用

项目从 SQLite 切到 MySQL 之后，老库里的收藏/会话/工作流/日志还在文件里。
本脚本一次性搬过去；可以重复执行（按主键 `INSERT IGNORE`，已存在就跳过）。

## 不做的事

* **不迁移 users**：账号由 `accounts.py` 从 `accounts.json` 导入（保留原 id，
  收藏/会话的 `user_id` 才能对上）。这里也搬一份旧 `users` 表做兜底，
  同样按 id/用户名忽略冲突。
* **不迁移 rag_fts**：那是 SQLite 的全文索引表，MySQL 用 `FULLTEXT` 重建。

用法：

    .venv\\Scripts\\python.exe scripts\\migrate_sqlite_to_mysql.py
"""

import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "core"))

import mysqldb as mdb  # noqa: E402

SQLITE_PATH = os.path.join(ROOT, "literature.db")

# 需要迁移的表与列（列名显式列出，避免两边顺序/多余列不一致）
TABLES = [
    ("users", ["id", "username", "password", "email", "avatar", "created_at", "last_login_at"]),
    ("search_history", ["id", "user_id", "query", "search_time", "results_count"]),
    ("favorites", ["id", "user_id", "paper_id", "paper_title", "authors", "year", "added_at"]),
    ("conversations", ["id", "user_id", "title", "created_at", "updated_at"]),
    ("conversation_messages",
     ["id", "conversation_id", "role", "content", "papers", "created_at"]),
    ("workflows", ["id", "user_id", "goal", "plan_json", "status", "context_json",
                   "report_md", "created_at", "updated_at"]),
    ("workflow_steps", ["id", "workflow_id", "step_key", "status", "detail", "error",
                        "updated_at"]),
    ("research_memory", ["id", "user_id", "scope", "kind", "text", "tags", "weight",
                         "ref", "hits", "fingerprint", "created_at", "updated_at"]),
    ("app_logs", ["id", "ts", "level", "module", "message", "user_id", "ip", "detail"]),
    ("rag_docs", ["id", "source_key", "title", "source", "year", "meta_json", "created_at"]),
    ("rag_chunks", ["id", "doc_id", "seq", "section", "text"]),
]

# VARCHAR 列宽：SQLite 不限长度，直接插会报 1406 Data too long
LIMITS = {
    ("users", "username"): 64, ("users", "email"): 255,
    ("favorites", "paper_id"): 191, ("favorites", "authors"): 500, ("favorites", "year"): 32,
    ("conversations", "title"): 255,
    ("conversation_messages", "role"): 32,
    ("workflows", "goal"): 300, ("workflows", "status"): 32,
    ("workflow_steps", "step_key"): 64, ("workflow_steps", "status"): 32,
    ("workflow_steps", "detail"): 500, ("workflow_steps", "error"): 500,
    ("research_memory", "scope"): 128, ("research_memory", "kind"): 32,
    ("research_memory", "tags"): 255, ("research_memory", "ref"): 255,
    ("research_memory", "fingerprint"): 64,
    ("app_logs", "ts"): 32, ("app_logs", "level"): 16,
    ("app_logs", "module"): 32, ("app_logs", "message"): 500, ("app_logs", "ip"): 64,
    ("rag_docs", "source_key"): 191, ("rag_docs", "source"): 64, ("rag_docs", "year"): 16,
    ("rag_chunks", "section"): 32,
}


def _fit(table, col, value):
    if value is None:
        return None
    limit = LIMITS.get((table, col))
    if limit and isinstance(value, str) and len(value) > limit:
        return value[:limit]
    return value


def _sqlite_tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def migrate():
    if not os.path.isfile(SQLITE_PATH):
        print("没有旧库：%s" % SQLITE_PATH)
        return 1

    src = sqlite3.connect(SQLITE_PATH)
    src.row_factory = sqlite3.Row
    existing = _sqlite_tables(src)
    dst = mdb.get_db()
    total_ok = total_skip = total_fail = 0
    try:
        dst.execute("SELECT 1")  # 连通性
        for table, cols in TABLES:
            if table not in existing:
                print("%-24s 旧库里没有，跳过" % table)
                continue
            rows = src.execute("SELECT * FROM %s" % table).fetchall()
            if not rows:
                print("%-24s 0 行" % table)
                continue
            sql = ("INSERT IGNORE INTO %s (%s) VALUES (%s)"
                   % (table, ", ".join(cols), ", ".join(["?"] * len(cols))))
            ok = skip = fail = 0
            for row in rows:
                d = dict(row)
                values = [_fit(table, c, d.get(c)) for c in cols]
                try:
                    cur = dst.execute(sql, values)
                    if cur.rowcount:
                        ok += 1
                    else:
                        skip += 1
                except Exception as e:  # noqa: BLE001 - 单行失败不该中断整表
                    fail += 1
                    if fail <= 3:
                        print("   ! %s 行失败：%s" % (table, "%s: %s" % (type(e).__name__, e)))
            dst.commit()
            total_ok += ok
            total_skip += skip
            total_fail += fail
            print("%-24s 旧 %d 行 → 新增 %d，已存在 %d，失败 %d"
                  % (table, len(rows), ok, skip, fail))
    finally:
        src.close()
        dst.close()

    print("\n合计：新增 %d，跳过 %d，失败 %d" % (total_ok, total_skip, total_fail))
    return 0 if total_fail == 0 else 2


if __name__ == "__main__":
    sys.exit(migrate())