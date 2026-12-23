"""Point every test's temp artifacts at a writable directory.

Why this helper exists: the suites default to writing `_tmp_*.db` next to
themselves, i.e. inside `AIagent2/AIagent1/tests/`. That path is not writable
under the current DSH workspace grant, so every suite failed with
`sqlite3.OperationalError: unable to open database file` -- a sandbox/permission
problem, not a code problem.

Resolution order, first writable wins:
  1. WF_TEST_TMP                （run_all.py 会设成工作区的 .dsh_testtmp）
  2. TMPDIR / TEMP              （DSH 给每次作业建的临时目录）
  3. 目录自身                   （正常机器上就是这么用的，行为不变）

Import this at the TOP of a test file, before overriding `db.DB_PATH`:
    from _writable_temp import temp_db_path
    db.DB_PATH = temp_db_path("smoke.db")
"""
import os
import sqlite3
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))


def _usable(d):
    """这个目录能不能真的建库？能就返回它。"""
    if not d:
        return None
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, "_probe.db")
        conn = sqlite3.connect(probe)
        conn.execute("CREATE TABLE t(a)")
        conn.commit()
        conn.close()
        os.remove(probe)
        return d
    except Exception:
        return None


def temp_dir():
    for cand in (os.environ.get("WF_TEST_TMP"),
                 os.environ.get("TMPDIR"),
                 os.environ.get("TEMP"),
                 tempfile.gettempdir(),
                 _HERE):
        got = _usable(cand)
        if got:
            return got
    raise RuntimeError("找不到任何可写目录来放测试用的临时数据库")


def temp_db_path(name):
    """返回一个可写的 _tmp_*.db 绝对路径（存在则先删掉，保证干净）。"""
    p = os.path.join(temp_dir(), name)
    if os.path.exists(p):
        os.remove(p)
    return p


def isolate_accounts(name="_test_accounts.json"):
    """把账号文件（accounts.json）指到临时目录。

    直接 `python tests/xxx.py` 跑单个用例时，run_all 设的 WF_TEST_TMP 并不存在，
    于是 accounts.py 会退回项目根目录 —— 用例里注册的 smoke/tester 就会写进
    你真实的账号文件（本项目已经被这么污染过一次）。
    所以在模块导入时就把 ACCOUNTS_FILE 钉到临时目录。
    """
    if os.environ.get("ACCOUNTS_FILE"):
        return os.environ["ACCOUNTS_FILE"]
    p = os.path.join(temp_dir(), name)
    os.environ["ACCOUNTS_FILE"] = p
    return p


def temp_file_path(name):
    p = os.path.join(temp_dir(), name)
    if os.path.exists(p):
        os.remove(p)
    return p


# 导入即生效：任何一个用例只要 import 了本模块，账号文件就不会落到项目根目录。
isolate_accounts()


# ── 测试数据库隔离（v6 换 MySQL 后新增）───────────────────────────
#
# 以前 SQLite 每个用例用 temp_db_path() 各拿一个文件，天然隔离。
# 换成 MySQL 之后所有用例都连同一个库：账号、会话、RAG chunk 全串在一起，
# 全量跑时 test_local_accounts 的"注册成功"会因为别的用例留了同名账号而挂
# （报 用户名已存在）。所以：
#   * 测试只允许用 ai4s_test，绝不写业务库 ai4s；
#   * 每个测试进程启动时把这个库清空（DROP 所有表，等用例自己 init_db）。

TEST_DATABASE = os.environ.get("MYSQL_TEST_DATABASE") or "ai4s_test"


def _use_test_database():
    """把 MYSQL_DATABASE 钉到 ai4s_test。

    必须在 import mysqldb / database 之前设置好 —— mysqldb.load_env() 只在
    os.environ 里没有这个键时才去读 .env，已存在的环境变量优先。
    """
    os.environ["MYSQL_DATABASE"] = TEST_DATABASE


def reset_test_database():
    """清空测试库里的所有表（只对 *_test 库生效，防止误删业务数据）。"""
    if not TEST_DATABASE.endswith("_test"):
        return False
    try:
        import mysqldb
    except Exception:
        return False
    try:
        conn = mysqldb.get_db()
    except Exception as e:  # 库还没建？用它自己的权限建一个
        if "1049" not in str(e) and "Unknown database" not in str(e):
            return False
        try:
            import pymysql
            cfg = dict(mysqldb.config())
            cfg.pop("database", None)
            raw = pymysql.connect(**cfg)
            try:
                with raw.cursor() as cur:
                    cur.execute("CREATE DATABASE IF NOT EXISTS `%s` "
                                "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci" % TEST_DATABASE)
                raw.commit()
            finally:
                raw.close()
            conn = mysqldb.get_db()
        except Exception:
            return False
    try:
        rows = conn.execute(
            "SELECT table_name AS t FROM information_schema.tables "
            "WHERE table_schema = DATABASE()").fetchall()
        conn.execute("SET FOREIGN_KEY_CHECKS = 0")
        for r in rows:
            name = str(r[0]).replace("`", "")
            conn.execute("DROP TABLE IF EXISTS `%s`" % name)
        conn.execute("SET FOREIGN_KEY_CHECKS = 1")
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


_use_test_database()
reset_test_database()
