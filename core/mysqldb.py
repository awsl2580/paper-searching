"""MySQL 访问层：把 pymysql 包成项目一直在用的 sqlite3 调用风格。

## 为什么还要一层包装

项目里 8 个模块、几十处 `conn.execute(sql, params)` 全是 SQLite 写法
（`?` 占位符、`row["col"]`、`cursor.lastrowid`、`dict(row)`）。全面改成
pymysql 的 `%s` + DictCursor 既容易漏，也会让"换数据库"这件事扩散到每个文件。
这里只做四件事，业务代码基本不用动：

1. `?` → `%s`（pymysql 的参数风格）；
2. `Row` 同时支持 `row["col"]` / `row[0]` / `dict(row)`；
3. Connection 提供 `execute / cursor / commit / close`，Cursor 提供
   `fetchone / fetchall / lastrowid / rowcount`；
4. 把 MySQL 返回的 `datetime` / `Decimal` 转成字符串 / float —— SQLite 时代
   `created_at` 是字符串，前端与 `dict(row)` 都按字符串处理，不转会让
   接口时间格式突然变成 HTTP-date。

## 表结构

DDL 全部集中在本文件的 `_SCHEMA`，用 MySQL 语法写：

* `TEXT` 承担正文（`MEDIUMTEXT`），短字段用 `VARCHAR` —— MySQL 的 TEXT
  不能直接做唯一索引，`username` / `paper_id` / `source_key` 必须是
  `VARCHAR + UNIQUE`；
* 不再建外键：SQLite 版本里也没有真正启用 FK 强制，归属校验一直由业务
  代码（`user_id = ?`）负责，去掉 FK 反而让迁移插入顺序不受约束；
* `rag_chunks.text` 上建 `FULLTEXT ... WITH PARSER ngram`，默认
  `ngram_token_size=2`，正好对应原来手工实现的 2-gram 中文分词。

连接配置从项目根 `.env` → `.env.local` 读（`MYSQL_HOST/PORT/USER/PASSWORD/DATABASE`），
后者覆盖前者；不依赖 dotenv，脚本单独跑也能用。
"""

from __future__ import annotations

import datetime as _dt
import decimal
import os

import pymysql

# ── 配置 ─────────────────────────────────────────────────────

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ENV_LOADED = False


def load_env():
    """读项目根 `.env` → `.env.local`（后者覆盖前者；不覆盖已有的环境变量）。

    原来只读 `.env` —— 可其它配置（env_boot / envconfig）都是 `.env.local`
    优先级更高。把 MYSQL_* 写进 `.env.local` 时别的模块认、这里不认，
    排查起来非常迷惑。现在按同一套顺序读，系统环境变量仍然最优先。
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    prior = set(os.environ)          # 进程里本来就有的，不覆盖
    values = {}
    for name in (".env", ".env.local"):   # 后读的 .env.local 覆盖 .env
        path = os.path.join(_ROOT, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    key = key.strip()
                    if key:
                        values[key] = value.strip()
        except OSError:
            pass
    for key, value in values.items():
        if key not in prior:
            os.environ[key] = value


def config():
    load_env()
    return {
        "host": os.getenv("MYSQL_HOST") or "127.0.0.1",
        "port": int(os.getenv("MYSQL_PORT") or "3306"),
        "user": os.getenv("MYSQL_USER") or "ai4s",
        "password": os.getenv("MYSQL_PASSWORD") or "",
        "database": os.getenv("MYSQL_DATABASE") or "ai4s",
        "charset": "utf8mb4",
        "connect_timeout": 5,
        "read_timeout": 60,
        "write_timeout": 60,
        "autocommit": False,
    }


# 错误类型：业务代码里 except sqlite3.IntegrityError 之类要换成本文件的别名
OperationalError = pymysql.err.OperationalError
IntegrityError = pymysql.err.IntegrityError
ProgrammingError = pymysql.err.ProgrammingError


def is_duplicate(exc):
    """是不是唯一键冲突（MySQL 1062）。"""
    return isinstance(exc, IntegrityError) and exc.args and exc.args[0] == 1062


# ── Row / Cursor / Connection ────────────────────────────────

def _norm(value):
    """把 MySQL 的类型转成 SQLite 时代前端习惯的类型。"""
    if isinstance(value, _dt.datetime):
        if value.microsecond:
            return value.strftime("%Y-%m-%d %H:%M:%S.") + ("%06d" % value.microsecond)[:3]
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, _dt.date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, _dt.timedelta):
        return str(value)
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return value


class Row:
    """兼容 sqlite3.Row：支持 row["key"]、row[0]、dict(row)、keys()。

    列名查找对大小写不敏感：MySQL 的 information_schema 返回
    `TABLE_NAME` 这种大写列名，而业务代码习惯写小写键。
    """

    __slots__ = ("_d", "_v", "_low")

    def __init__(self, mapping):
        self._d = {k: _norm(v) for k, v in mapping.items()}
        self._v = list(self._d.values())
        self._low = {k.lower(): v for k, v in self._d.items()}

    def __getitem__(self, key):
        if isinstance(key, str):
            if key in self._d:
                return self._d[key]
            low = self._low.get(key.lower())
            if low is not None:
                return low
            raise KeyError(key)
        return self._v[key]

    def __iter__(self):
        return iter(self._v)

    def __len__(self):
        return len(self._v)

    def __contains__(self, key):
        return key in self._d

    def keys(self):
        return self._d.keys()

    def values(self):
        return self._d.values()

    def items(self):
        return self._d.items()

    def get(self, key, default=None):
        return self._d.get(key, default)

    def __repr__(self):
        return "Row(%r)" % (self._d,)


def _q(sql):
    """把 SQLite 的 ? 占位符换成 pymysql 的 %s。"""
    return sql.replace("?", "%s")


class Cursor:
    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=None):
        if params is None:
            self._cur.execute(_q(sql))
        else:
            self._cur.execute(_q(sql), params)
        return self

    def executemany(self, sql, seq):
        self._cur.executemany(_q(sql), seq)
        return self

    def fetchone(self):
        row = self._cur.fetchone()
        return Row(row) if row is not None else None

    def fetchall(self):
        return [Row(r) for r in self._cur.fetchall()]

    def __iter__(self):
        # sqlite3 的 cursor 本身可迭代，项目里有 `for row in conn.execute(...)`
        # 这种写法（runlog.stats / prune），这里补上同样的语义。
        return iter(self.fetchall())

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    @property
    def rowcount(self):
        return self._cur.rowcount

    def close(self):
        try:
            self._cur.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class Connection:
    def __init__(self):
        self._conn = pymysql.connect(**config())
        self._closed = False

    # sqlite3 风格的便捷方法（项目里 conn.execute(...) 用得很多）
    def execute(self, sql, params=None):
        cur = self._conn.cursor(pymysql.cursors.DictCursor)
        wrapped = Cursor(cur)
        return wrapped.execute(sql, params)

    def executemany(self, sql, seq):
        cur = self._conn.cursor(pymysql.cursors.DictCursor)
        return Cursor(cur).executemany(sql, seq)

    def cursor(self):
        return Cursor(self._conn.cursor(pymysql.cursors.DictCursor))

    def executescript(self, script):
        """按分号拆分执行（DDL 脚本用）。"""
        for stmt in (script or "").split(";"):
            stmt = stmt.strip()
            if stmt:
                self.execute(stmt)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            try:
                self.commit()
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                self.rollback()
            except Exception:  # noqa: BLE001
                pass
        self.close()
        return False


def get_db():
    """新建一条连接（与原来 get_db() 的语义一致，调用方负责 close）。"""
    return Connection()


def ping():
    """连通性检查；失败返回 (False, 原因)。"""
    try:
        conn = get_db()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, "%s: %s" % (type(e).__name__, e)


# ── 表结构 ───────────────────────────────────────────────────

_DDL_USERS = """
CREATE TABLE IF NOT EXISTS users (
    id BIGINT NOT NULL AUTO_INCREMENT,
    username VARCHAR(64) NOT NULL,
    password VARCHAR(255) NOT NULL,
    email VARCHAR(255) DEFAULT '',
    avatar MEDIUMTEXT,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    last_login_at DATETIME(6) NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uk_users_username (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_SEARCH = """
CREATE TABLE IF NOT EXISTS search_history (
    id BIGINT NOT NULL AUTO_INCREMENT,
    user_id BIGINT NOT NULL,
    query TEXT NOT NULL,
    search_time DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    results_count INT DEFAULT 0,
    PRIMARY KEY (id),
    KEY idx_search_user (user_id, search_time)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_FAVORITES = """
CREATE TABLE IF NOT EXISTS favorites (
    id BIGINT NOT NULL AUTO_INCREMENT,
    user_id BIGINT NOT NULL,
    paper_id VARCHAR(191) NOT NULL,
    paper_title TEXT NOT NULL,
    authors VARCHAR(500) DEFAULT '',
    year VARCHAR(32) DEFAULT '',
    added_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    UNIQUE KEY uk_fav_user_paper (user_id, paper_id),
    KEY idx_fav_user (user_id, added_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_CONVERSATIONS = """
CREATE TABLE IF NOT EXISTS conversations (
    id BIGINT NOT NULL AUTO_INCREMENT,
    user_id BIGINT NOT NULL,
    title VARCHAR(255) NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    KEY idx_conv_user (user_id, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_MESSAGES = """
CREATE TABLE IF NOT EXISTS conversation_messages (
    id BIGINT NOT NULL AUTO_INCREMENT,
    conversation_id BIGINT NOT NULL,
    role VARCHAR(32) NOT NULL,
    content MEDIUMTEXT NOT NULL,
    papers MEDIUMTEXT,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    KEY idx_msg_conv (conversation_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_WORKFLOWS = """
CREATE TABLE IF NOT EXISTS workflows (
    id BIGINT NOT NULL AUTO_INCREMENT,
    user_id BIGINT,
    goal VARCHAR(300) NOT NULL,
    plan_json MEDIUMTEXT,
    status VARCHAR(32) DEFAULT 'pending',
    context_json MEDIUMTEXT,
    report_md MEDIUMTEXT,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    KEY idx_wf_user (user_id, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_STEPS = """
CREATE TABLE IF NOT EXISTS workflow_steps (
    id BIGINT NOT NULL AUTO_INCREMENT,
    workflow_id BIGINT NOT NULL,
    step_key VARCHAR(64) NOT NULL,
    status VARCHAR(32) DEFAULT 'pending',
    detail VARCHAR(500),
    error VARCHAR(500),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    UNIQUE KEY uk_step_wf_key (workflow_id, step_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_MEMORY = """
CREATE TABLE IF NOT EXISTS research_memory (
    id BIGINT NOT NULL AUTO_INCREMENT,
    user_id BIGINT,
    scope VARCHAR(128) NOT NULL DEFAULT '',
    kind VARCHAR(32) NOT NULL DEFAULT 'note',
    text MEDIUMTEXT NOT NULL,
    tags VARCHAR(255) DEFAULT '',
    weight DOUBLE DEFAULT 1.0,
    ref VARCHAR(255) DEFAULT '',
    hits INT DEFAULT 0,
    fingerprint VARCHAR(64) DEFAULT '',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    KEY idx_memory_user (user_id, scope),
    KEY idx_memory_fp (fingerprint)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_LOGS = """
CREATE TABLE IF NOT EXISTS app_logs (
    id BIGINT NOT NULL AUTO_INCREMENT,
    ts VARCHAR(32) NOT NULL,
    level VARCHAR(16) NOT NULL,
    module VARCHAR(32) NOT NULL,
    message VARCHAR(500) NOT NULL,
    user_id BIGINT,
    ip VARCHAR(64),
    detail MEDIUMTEXT,
    PRIMARY KEY (id),
    KEY idx_app_logs_ts (ts),
    KEY idx_app_logs_level (level, ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_RAG_DOCS = """
CREATE TABLE IF NOT EXISTS rag_docs (
    id BIGINT NOT NULL AUTO_INCREMENT,
    source_key VARCHAR(191) NOT NULL,
    title TEXT,
    source VARCHAR(64) DEFAULT '',
    year VARCHAR(16) DEFAULT '',
    meta_json MEDIUMTEXT,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    UNIQUE KEY uk_rag_source (source_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_DDL_RAG_CHUNKS = """
CREATE TABLE IF NOT EXISTS rag_chunks (
    id BIGINT NOT NULL AUTO_INCREMENT,
    doc_id BIGINT NOT NULL,
    seq INT DEFAULT 0,
    section VARCHAR(32) DEFAULT '',
    text MEDIUMTEXT NOT NULL,
    PRIMARY KEY (id),
    KEY idx_rag_chunk_doc (doc_id),
    FULLTEXT KEY ft_rag_text (text) WITH PARSER ngram
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""

_SCHEMA = [
    _DDL_USERS, _DDL_SEARCH, _DDL_FAVORITES, _DDL_CONVERSATIONS, _DDL_MESSAGES,
    _DDL_WORKFLOWS, _DDL_STEPS, _DDL_MEMORY, _DDL_LOGS, _DDL_RAG_DOCS, _DDL_RAG_CHUNKS,
]


def init_schema():
    """建表（幂等）。返回建了几个 DDL。"""
    conn = get_db()
    try:
        for ddl in _SCHEMA:
            conn.execute(ddl)
        conn.commit()
    finally:
        conn.close()
    return len(_SCHEMA)


def table_exists(name):
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = ?", (name,)).fetchone()
    finally:
        conn.close()
    return row is not None