"""数据库操作模块 —— MySQL 版（用户、搜索历史、收藏、会话、工作流、记忆）。

## 从 SQLite 切到 MySQL 的取舍

* 表结构集中在 `mysqldb._SCHEMA`，本文件只做业务 SQL；
* 占位符仍写 `?`，由 `mysqldb` 统一转成 `%s`，所以下面几十条 SQL 不用改风格；
* SQLite 的 `strftime('%Y-%m-%d %H:%M:%f','now')` 换成 MySQL 的 `NOW(6)`，
  毫秒精度保留（会话列表按 updated_at 排序依赖它）；
* `ON CONFLICT ... DO UPDATE` 换成 `ON DUPLICATE KEY UPDATE`；
* 不再有 `literature.db`：`DB_PATH` 只作为"旧库文件在哪"的兼容引用保留，
  数据迁移脚本（scripts/migrate_sqlite_to_mysql.py）还会用到它。

账号（users）仍然通过 `accounts.py` 的公开函数读写 —— 这个文件只做转发，
调用方（web/app.py、tests）不用改。
"""

import json
import os

import accounts
import mysqldb as mdb

# 旧 SQLite 库的位置。现在不参与运行时读写，仅迁移脚本与老测试会用。
DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "literature.db")

_INIT_DONE = False
_READY_CACHE = None


def get_db():
    """获取数据库连接（调用方负责 close）。"""
    return mdb.get_db()


def is_initialized():
    """库是否可用：init_db() 跑过，或 users 表已存在。结果会缓存。"""
    global _READY_CACHE
    if _INIT_DONE:
        return True
    if _READY_CACHE is None:
        try:
            _READY_CACHE = mdb.table_exists("users")
        except Exception:  # noqa: BLE001 - 连不上就当没初始化
            _READY_CACHE = False
    return bool(_READY_CACHE)


def init_db():
    """初始化数据库表（幂等）。"""
    global _INIT_DONE, _READY_CACHE
    count = mdb.init_schema()
    _INIT_DONE = True
    _READY_CACHE = True
    print("✅ 数据库初始化完成！（MySQL，%d 张表）" % count)


# ---------- 用户相关（转发 accounts，实现在 accounts.py 的 MySQL 版本） ----------

def register_user(username, password, email=""):
    return accounts.register_user(username, password, email)


def login_user(username, password):
    return accounts.login_user(username, password)


def get_user_by_id(user_id):
    return accounts.get_user_by_id(user_id)


def verify_password(user_id, password):
    return accounts.verify_password(user_id, password)


def update_username(user_id, new_username):
    return accounts.update_username(user_id, new_username)


def update_password(user_id, new_password):
    return accounts.update_password(user_id, new_password)


def update_avatar(user_id, data_url):
    return accounts.update_avatar(user_id, data_url)


def get_user_by_username(username):
    return accounts.get_user_by_username(username)


def user_exists(username):
    return accounts.user_exists(username)


def list_users(limit=50):
    return accounts.list_users(limit)


def count_users():
    return accounts.count_users()


# ---------- 搜索历史 ----------

def save_search_history(user_id, query, results_count=0):
    """保存搜索历史"""
    if not user_id:
        return

    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO search_history (user_id, query, results_count) VALUES (?, ?, ?)",
            (user_id, query, results_count))
        conn.commit()
    finally:
        conn.close()


def get_search_history(user_id, limit=20):
    """获取用户的搜索历史"""
    if not user_id:
        return []

    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT id, query, search_time, results_count FROM search_history "
            "WHERE user_id = ? ORDER BY search_time DESC LIMIT ?",
            (user_id, limit)).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def clear_search_history(user_id):
    """清空搜索历史"""
    if not user_id:
        return

    conn = get_db()
    try:
        conn.execute("DELETE FROM search_history WHERE user_id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()


# ---------- 收藏 ----------

def add_favorite(user_id, paper_id, paper_title, authors="", year=""):
    """添加收藏。已收藏返回 False。"""
    if not user_id or not paper_id:
        return False

    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO favorites (user_id, paper_id, paper_title, authors, year) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, paper_id, paper_title, authors, year))
        conn.commit()
        return True
    except mdb.IntegrityError:
        conn.rollback()
        return False
    finally:
        conn.close()


def remove_favorite(user_id, paper_id):
    """取消收藏"""
    if not user_id or not paper_id:
        return

    conn = get_db()
    try:
        conn.execute("DELETE FROM favorites WHERE user_id = ? AND paper_id = ?",
                     (user_id, paper_id))
        conn.commit()
    finally:
        conn.close()


def get_favorites(user_id):
    """获取用户收藏列表"""
    if not user_id:
        return []

    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT id, paper_id, paper_title, authors, year, added_at FROM favorites "
            "WHERE user_id = ? ORDER BY added_at DESC", (user_id,)).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def is_favorited(user_id, paper_id):
    """检查是否已收藏"""
    if not user_id or not paper_id:
        return False

    conn = get_db()
    try:
        result = conn.execute(
            "SELECT id FROM favorites WHERE user_id = ? AND paper_id = ?",
            (user_id, paper_id)).fetchone()
    finally:
        conn.close()
    return result is not None


# ---------- 会话（对话记录） ----------

def create_conversation(user_id, title="新对话"):
    """新建一个会话，返回会话 id"""
    if not user_id:
        return None

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO conversations (user_id, title, created_at, updated_at) "
            "VALUES (?, ?, NOW(6), NOW(6))",
            (user_id, (title or "新对话")[:50]))
        conversation_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    return conversation_id


def append_message(user_id, conversation_id, role, content, papers=None):
    """向会话追加一条消息；会话不存在或不属于该用户时返回 False"""
    if not user_id or not conversation_id:
        return False

    papers_json = None
    if papers:
        try:
            papers_json = json.dumps(papers, ensure_ascii=False)
        except (TypeError, ValueError):
            papers_json = None

    conn = get_db()
    try:
        if not conn.execute(
                "SELECT id FROM conversations WHERE id = ? AND user_id = ?",
                (conversation_id, user_id)).fetchone():
            return False
        conn.execute(
            "INSERT INTO conversation_messages (conversation_id, role, content, papers, created_at) "
            "VALUES (?, ?, ?, ?, NOW(6))",
            (conversation_id, role, content, papers_json))
        conn.execute(
            "UPDATE conversations SET updated_at = NOW(6) WHERE id = ?",
            (conversation_id,))
        conn.commit()
        return True
    finally:
        conn.close()


def get_conversations(user_id, limit=50):
    """会话列表，带消息条数，按最近更新倒序；空会话（0 条消息）不返回"""
    if not user_id:
        return []

    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT c.id, c.title, c.created_at, c.updated_at, "
            "       (SELECT COUNT(*) FROM conversation_messages m "
            "        WHERE m.conversation_id = c.id) AS message_count "
            "FROM conversations c WHERE c.user_id = ? "
            "ORDER BY c.updated_at DESC, c.id DESC LIMIT ?",
            (user_id, limit)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows if r["message_count"] > 0]


def _load_papers_json(raw):
    """把库里存的 papers JSON 解回 list；坏数据一律当空。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def get_conversation_messages(user_id, conversation_id):
    """读取某个会话的全部消息（校验归属），返回 (会话信息, 消息列表)"""
    if not user_id or not conversation_id:
        return None, []

    conn = get_db()
    try:
        conversation = conn.execute(
            "SELECT id, title, created_at, updated_at FROM conversations "
            "WHERE id = ? AND user_id = ?", (conversation_id, user_id)).fetchone()
        if not conversation:
            return None, []
        rows = conn.execute(
            "SELECT id, role, content, papers, created_at FROM conversation_messages "
            "WHERE conversation_id = ? ORDER BY id", (conversation_id,)).fetchall()
    finally:
        conn.close()

    messages = []
    for row in rows:
        item = dict(row)
        item["papers"] = _load_papers_json(item.pop("papers", None))
        messages.append(item)
    return dict(conversation), messages


def delete_conversation(user_id, conversation_id):
    """删除会话及其消息"""
    if not user_id or not conversation_id:
        return False

    conn = get_db()
    try:
        if not conn.execute(
                "SELECT id FROM conversations WHERE id = ? AND user_id = ?",
                (conversation_id, user_id)).fetchone():
            return False
        conn.execute("DELETE FROM conversation_messages WHERE conversation_id = ?",
                     (conversation_id,))
        conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        conn.commit()
        return True
    finally:
        conn.close()


def clear_conversations(user_id):
    """清空该用户的全部会话"""
    if not user_id:
        return

    conn = get_db()
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM conversations WHERE user_id = ?", (user_id,)).fetchall()]
        for cid in ids:
            conn.execute("DELETE FROM conversation_messages WHERE conversation_id = ?", (cid,))
        conn.execute("DELETE FROM conversations WHERE user_id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()


# ---------- 科研工作流 ----------

def create_workflow(user_id, goal, plan):
    """新建工作流，返回 id。plan 是规划出来的字典。"""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO workflows (user_id, goal, plan_json, status) VALUES (?, ?, ?, ?)",
            (user_id, (goal or "")[:300],
             json.dumps(plan, ensure_ascii=False), "pending"))
        wid = cur.lastrowid
        conn.commit()
        return wid
    finally:
        conn.close()


def update_workflow_status(workflow_id, status):
    conn = get_db()
    try:
        conn.execute(
            "UPDATE workflows SET status = ?, updated_at = NOW(6) WHERE id = ?",
            (status, workflow_id))
        conn.commit()
    finally:
        conn.close()


def set_workflow_step(workflow_id, step_key, status, detail="", error=""):
    """写一步的状态。同一步重复写就是更新（UNIQUE(workflow_id, step_key)）。"""
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO workflow_steps (workflow_id, step_key, status, detail, error) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON DUPLICATE KEY UPDATE status = VALUES(status), "
            "                        detail = VALUES(detail), "
            "                        error = VALUES(error), "
            "                        updated_at = NOW(6)",
            (workflow_id, step_key, status, (detail or "")[:500], (error or "")[:500]))
        conn.commit()
    finally:
        conn.close()


def save_workflow_result(workflow_id, context, report_md):
    """把工作流上下文（含 papers/统计/综述）和最终报告存下来，支持恢复。"""
    conn = get_db()
    try:
        conn.execute(
            "UPDATE workflows SET context_json = ?, report_md = ?, updated_at = NOW(6) "
            "WHERE id = ?",
            (json.dumps(context, ensure_ascii=False, default=str), report_md or "",
             workflow_id))
        conn.commit()
    finally:
        conn.close()


def get_workflow(workflow_id, user_id=None):
    """读取工作流（含步骤状态）。传 user_id 时校验归属。"""
    conn = get_db()
    try:
        if user_id is None:
            row = conn.execute("SELECT * FROM workflows WHERE id = ?",
                               (workflow_id,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM workflows WHERE id = ? AND user_id = ?",
                               (workflow_id, user_id)).fetchone()
        if not row:
            return None
        wf = dict(row)
        for k in ("plan_json", "context_json"):
            try:
                wf[k.replace("_json", "")] = json.loads(wf.get(k) or "{}")
            except Exception:  # noqa: BLE001
                wf[k.replace("_json", "")] = {}
        steps = conn.execute(
            "SELECT step_key, status, detail, error, updated_at FROM workflow_steps "
            "WHERE workflow_id = ?", (workflow_id,)).fetchall()
    finally:
        conn.close()

    wf["steps"] = {r["step_key"]: dict(r) for r in steps}
    return wf


def get_workflows(user_id, limit=20):
    """工作流列表（摘要视图）。"""
    if not user_id:
        return []
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT id, goal, status, created_at, updated_at FROM workflows "
            "WHERE user_id = ? ORDER BY updated_at DESC LIMIT ?",
            (user_id, limit)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def delete_workflow(workflow_id, user_id=None):
    conn = get_db()
    try:
        if user_id is None:
            found = conn.execute("SELECT id FROM workflows WHERE id = ?",
                                 (workflow_id,)).fetchone()
        else:
            found = conn.execute("SELECT id FROM workflows WHERE id = ? AND user_id = ?",
                                 (workflow_id, user_id)).fetchone()
        if not found:
            return False
        conn.execute("DELETE FROM workflow_steps WHERE workflow_id = ?", (workflow_id,))
        conn.execute("DELETE FROM workflows WHERE id = ?", (workflow_id,))
        conn.commit()
        return True
    finally:
        conn.close()