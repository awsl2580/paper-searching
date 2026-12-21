"""账号存储 —— MySQL `users` 表版（密码仍是 bcrypt 哈希，库里不存明文）。

## 为什么从 accounts.json 换成数据库

原来账号存在项目根的 JSON 文件里，好处是能直接打开看、备份只拷一个文件。
接入 MySQL 后，用户信息与收藏/会话/记忆统一落在一处，多实例部署也不会
再出现"两个进程同时 replace 同一个账号文件"的竞争。

## 对调用方保持兼容

`database.py` 里那一组 `register_user / login_user / ...` 仍然转发到本文件，
所以 `web/app.py`、测试脚本的调用不用动。`load()/save()/path()/set_path()`
也留着：迁移脚本和少数测试还在用，只是语义变成了"从数据库读整份 / 批量写回"。

## 并发

进程内用一把 `threading.Lock` 串行化"查重 → 插入"，跨进程靠 `username`
上的唯一索引（重复插入会抛 1062，这里翻译成"用户名已存在"）。
"""

import json
import os
import threading

import bcrypt

VERSION = 1

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_PATH = os.path.join(_HERE, "accounts.json")   # 迁移来源，不再参与运行时读写
_LOCK = threading.Lock()
_OVERRIDE = None


def path():
    """旧 JSON 账号文件的位置（迁移/兼容用）。"""
    if _OVERRIDE:
        return _OVERRIDE
    env = (os.environ.get("ACCOUNTS_FILE") or "").strip()
    if env:
        return env
    return _DEFAULT_PATH


def set_path(p):
    """兼容旧测试：现在只影响 path() 的返回值，不改变存储介质。"""
    global _OVERRIDE
    _OVERRIDE = p
    return p


def reset_path():
    global _OVERRIDE
    _OVERRIDE = None


def _db():
    # 延迟导入：database 顶部 import accounts，这里不能反过来在模块级 import
    import database
    return database.get_db()


def _now():
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _public(row):
    """对外只给这几个字段（不返回密码哈希）。"""
    if not row:
        return None
    return {
        "id": row.get("id"),
        "username": row.get("username"),
        "email": row.get("email") or "",
        "created_at": row.get("created_at"),
        "last_login_at": row.get("last_login_at"),
        "avatar": row.get("avatar") or "",
    }


# ── 兼容接口：整份读/写（迁移脚本与旧测试会用）────────────────

def load():
    """返回 {"version", "next_id", "users": [...]}（含密码哈希）。"""
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT id, username, password, email, avatar, created_at, last_login_at "
            "FROM users ORDER BY id").fetchall()
    finally:
        conn.close()
    users = [dict(r) for r in rows]
    next_id = (max([u.get("id") or 0 for u in users] or [0]) + 1)
    return {"version": VERSION, "next_id": next_id, "users": users}


def _empty():
    return {"version": VERSION, "next_id": 1, "users": []}


def save(data):
    """把整份结构写回 MySQL（按 id upsert）。返回写入的条数。"""
    if not isinstance(data, dict):
        return 0
    users = data.get("users") or []
    if not users:
        return 0
    conn = _db()
    written = 0
    try:
        for u in users:
            if not isinstance(u, dict) or not u.get("username"):
                continue
            conn.execute(
                "INSERT INTO users (id, username, password, email, avatar, created_at, last_login_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON DUPLICATE KEY UPDATE password = VALUES(password), "
                "                        email = VALUES(email), "
                "                        avatar = VALUES(avatar), "
                "                        last_login_at = VALUES(last_login_at)",
                (u.get("id"), u.get("username"), u.get("password") or "",
                 u.get("email") or "", u.get("avatar") or "",
                 u.get("created_at") or _now(), u.get("last_login_at")))
            written += 1
        conn.commit()
    finally:
        conn.close()
    return written


# ── 查询 ────────────────────────────────────────────────────

def user_exists(username):
    name = (username or "").strip()
    if not name:
        return False
    conn = _db()
    try:
        return conn.execute("SELECT 1 FROM users WHERE username = ?",
                            (name,)).fetchone() is not None
    finally:
        conn.close()


def get_user_by_username(username):
    name = (username or "").strip()
    if not name:
        return None
    conn = _db()
    try:
        row = conn.execute(
            "SELECT id, username, email, created_at, last_login_at, avatar "
            "FROM users WHERE username = ?", (name,)).fetchone()
    finally:
        conn.close()
    return _public(row)


def get_user_raw(username):
    """带密码哈希的内部记录（只给 login/verify 用）。"""
    name = (username or "").strip()
    if not name:
        return None
    conn = _db()
    try:
        row = conn.execute(
            "SELECT id, username, password, email, avatar, created_at, last_login_at "
            "FROM users WHERE username = ?", (name,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def get_user_by_id(user_id):
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    conn = _db()
    try:
        row = conn.execute(
            "SELECT id, username, email, created_at, last_login_at, avatar "
            "FROM users WHERE id = ?", (uid,)).fetchone()
    finally:
        conn.close()
    return _public(row)


def list_users(limit=50):
    """只给用户名与时间，按"最近登录/创建"倒序。"""
    try:
        limit = max(1, min(500, int(limit or 50)))
    except (TypeError, ValueError):
        limit = 50
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT username, created_at, last_login_at FROM users "
            "ORDER BY COALESCE(last_login_at, created_at) DESC, id DESC LIMIT ?",
            (limit,)).fetchall()
    finally:
        conn.close()
    return [{"username": r["username"], "created_at": r["created_at"],
             "last_login_at": r["last_login_at"]} for r in rows]


def count_users():
    conn = _db()
    try:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        conn.close()


# ── 写入 ────────────────────────────────────────────────────

def register_user(username, password, email=""):
    """注册。用户名重名返回 (False, 原因)。"""
    import mysqldb as mdb

    username = (username or "").strip()
    password = password or ""
    if not username or not password:
        return False, "用户名和密码不能为空"
    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    with _LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO users (username, password, email, avatar) VALUES (?, ?, ?, ?)",
                (username, hashed, (email or "").strip(), ""))
            conn.commit()
            return True, "注册成功"
        except mdb.IntegrityError as e:
            conn.rollback()
            if mdb.is_duplicate(e):
                return False, "用户名已存在"
            raise
        finally:
            conn.close()


def login_user(username, password):
    """校验密码并记录登录时间。成功返回 {id, username}。"""
    username = (username or "").strip()
    if not username or not password:
        return None
    with _LOCK:
        raw = get_user_raw(username)
        if not raw:
            return None
        try:
            if not bcrypt.checkpw(password.encode("utf-8"),
                                  (raw.get("password") or "").encode("utf-8")):
                return None
        except Exception:  # noqa: BLE001 - 哈希损坏当作登录失败
            return None
        conn = _db()
        try:
            conn.execute("UPDATE users SET last_login_at = NOW(6) WHERE id = ?",
                         (raw.get("id"),))
            conn.commit()
        finally:
            conn.close()
        return {"id": raw.get("id"), "username": raw.get("username")}


def verify_password(user_id, password):
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    conn = _db()
    try:
        row = conn.execute("SELECT password FROM users WHERE id = ?", (uid,)).fetchone()
    finally:
        conn.close()
    if not row:
        return False
    try:
        return bcrypt.checkpw((password or "").encode("utf-8"),
                              (row["password"] or "").encode("utf-8"))
    except Exception:  # noqa: BLE001
        return False


def update_username(user_id, new_username):
    import mysqldb as mdb

    new_username = (new_username or "").strip()
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False, "用户不存在"
    if not new_username:
        return False, "用户名不能为空"
    with _LOCK:
        conn = _db()
        try:
            if not conn.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone():
                return False, "用户不存在"
            conn.execute("UPDATE users SET username = ? WHERE id = ?", (new_username, uid))
            conn.commit()
            return True, "用户名已更新"
        except mdb.IntegrityError as e:
            conn.rollback()
            if mdb.is_duplicate(e):
                return False, "用户名已存在"
            raise
        finally:
            conn.close()


def update_password(user_id, new_password):
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False, "用户不存在"
    hashed = bcrypt.hashpw((new_password or "").encode("utf-8"),
                           bcrypt.gensalt()).decode("utf-8")
    with _LOCK:
        conn = _db()
        try:
            if not conn.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone():
                return False, "用户不存在"
            conn.execute("UPDATE users SET password = ? WHERE id = ?", (hashed, uid))
            conn.commit()
            return True, "密码已更新"
        finally:
            conn.close()


def update_avatar(user_id, data_url):
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False, "用户不存在"
    with _LOCK:
        conn = _db()
        try:
            if not conn.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone():
                return False, "用户不存在"
            conn.execute("UPDATE users SET avatar = ? WHERE id = ?",
                         ((data_url or "").strip(), uid))
            conn.commit()
            return True, "头像已更新"
        finally:
            conn.close()


# ── 迁移 ────────────────────────────────────────────────────
# 两个来源都支持：
#   1) 旧 SQLite 的 users 表（migrate_from_db）
#   2) 旧的 accounts.json（import_from_json）
# 两者都用"用户名重复就跳过"，可以反复执行。

def migrate_from_db(db_path=None):
    """把旧 literature.db 的 users 搬进 MySQL。返回 {"migrated": n, ...}。"""
    db_path = db_path or _DEFAULT_PATH.replace("accounts.json", "literature.db")
    if not db_path or not os.path.isfile(db_path):
        return {"migrated": 0, "skipped": True, "reason": "没有旧数据库"}
    try:
        import sqlite3
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM users").fetchall()
        except sqlite3.OperationalError:
            return {"migrated": 0, "skipped": True, "reason": "旧库里没有 users 表"}
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        return {"migrated": 0, "skipped": True, "reason": "%s: %s" % (type(e).__name__, e)}

    data = {"version": VERSION, "next_id": 1, "users": []}
    for r in rows:
        d = dict(r)
        data["users"].append({
            "id": d.get("id"), "username": d.get("username"),
            "password": d.get("password") or "", "email": d.get("email") or "",
            "avatar": d.get("avatar") or "", "created_at": d.get("created_at"),
            "last_login_at": d.get("last_login_at"),
        })
    return {"migrated": _insert_missing(data["users"]), "skipped": False, "reason": ""}


def import_from_json(json_path=None):
    """把旧 accounts.json 搬进 MySQL（用户名重复跳过）。"""
    json_path = json_path or path()
    if not os.path.isfile(json_path):
        return {"migrated": 0, "skipped": True, "reason": "没有 accounts.json"}
    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001
        return {"migrated": 0, "skipped": True, "reason": "读取失败：%s" % e}
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, list):
        return {"migrated": 0, "skipped": True, "reason": "结构不对"}
    return {"migrated": _insert_missing(users), "skipped": False, "reason": ""}


def _insert_missing(users):
    """按用户名去重后插入；保留原 id 以延续收藏/会话的 user_id 关联。"""
    import mysqldb as mdb

    written = 0
    conn = _db()
    try:
        for u in users:
            if not isinstance(u, dict) or not u.get("username"):
                continue
            exists = conn.execute("SELECT 1 FROM users WHERE username = ?",
                                  (u.get("username"),)).fetchone()
            if exists:
                continue
            try:
                conn.execute(
                    "INSERT INTO users (id, username, password, email, avatar, created_at, last_login_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (u.get("id"), u.get("username"), u.get("password") or "",
                     u.get("email") or "", u.get("avatar") or "",
                     u.get("created_at") or _now(), u.get("last_login_at")))
                written += 1
            except mdb.IntegrityError:
                # id 或用户名撞车：这次跳过，不让一条坏记录毁掉整个迁移
                continue
        conn.commit()
    finally:
        conn.close()
    return written