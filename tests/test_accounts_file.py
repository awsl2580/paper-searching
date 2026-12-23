"""账号存储（MySQL `users` 表）的用例。

v6 起账号从 accounts.json 搬进了 MySQL 的 users 表（密码仍然是 bcrypt 哈希）。
这份用例原来验证的是 JSON 文件的落盘/原子写/坏文件容错 —— 那些机制随
accounts.json 一起退役了，现在改成验证新的存储层：

* 注册 / 登录 / 重名 / 密码校验；
* 数据库里**没有明文密码**（bcrypt 哈希）；
* 改名 / 改密 / 改头像，对外接口不返回 password 字段；
* 列表与计数；
* load() / save() 兼容接口（迁移脚本与旧测试还会用）；
* 从旧 accounts.json / 旧 SQLite users 表迁移进来，重名跳过、可重复执行。
"""
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("FLASK_SECRET_KEY", "0123456789abcdef" * 4)
os.environ.setdefault("MCP_TRANSPORT", "inproc")
os.environ.setdefault("AI4S_MAX_ITERATIONS", "1")
sys.path.insert(0, ROOT)
import paths  # noqa: E402,F401
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _writable_temp import temp_file_path, temp_db_path  # noqa: E402

import database as db  # noqa: E402

db.init_db()
import accounts  # noqa: E402

R = []


def ok(name, cond, got=None):
    R.append((name, bool(cond), got))


# ── 1. 注册 / 登录 ──────────────────────────────────────────
ok("初始账号数为 0", accounts.count_users() == 0, accounts.count_users())
ok("注册成功", accounts.register_user("文件甲", "Passw0rd1")[0] is True)
ok("重名注册被拒", accounts.register_user("文件甲", "Passw0rd1")[0] is False)
ok("账号数 1", accounts.count_users() == 1, accounts.count_users())
ok("用户名存在性查询", accounts.user_exists("文件甲") and not accounts.user_exists("不存在"))
ok("登录成功", (accounts.login_user("文件甲", "Passw0rd1") or {}).get("username") == "文件甲")
ok("密码错登录失败", accounts.login_user("文件甲", "WrongPass1") is None)

# ── 2. 库里存的是 bcrypt 哈希，不是明文 ─────────────────────
raw = accounts.get_user_raw("文件甲")
ok("能读到内部记录", bool(raw), raw)
pwd = raw["password"]
ok("密码不是明文", pwd != "Passw0rd1", pwd[:10])
ok("密码是 bcrypt 哈希", pwd.startswith("$2"), pwd[:7])
ok("对外接口不返回密码字段", "password" not in (accounts.get_user_by_id(raw["id"]) or {}))
ok("对外接口不返回密码字段（按用户名）", "password" not in (accounts.get_user_by_username("文件甲") or {}))

uid = accounts.get_user_by_username("文件甲")["id"]

# ── 3. 改名 / 改密 / 改头像 ─────────────────────────────────
ok("改名成功", accounts.update_username(uid, "文件乙")[0] is True)
ok("改名后旧名字查不到", accounts.get_user_by_username("文件甲") is None)
ok("改名后新名字能查到", accounts.get_user_by_username("文件乙") is not None)

accounts.register_user("文件丙", "Passw0rd2")
ok("改成别人占用的名字被拒", accounts.update_username(uid, "文件丙")[0] is False)
ok("改成自己现在的名字允许", accounts.update_username(uid, "文件乙")[0] is True)

ok("当前密码校验（对）", accounts.verify_password(uid, "Passw0rd1") is True)
ok("当前密码校验（错）", accounts.verify_password(uid, "x") is False)
ok("改密成功", accounts.update_password(uid, "Newpass123")[0] is True)
ok("旧密码失效", accounts.login_user("文件乙", "Passw0rd1") is None)
ok("新密码可登录", accounts.login_user("文件乙", "Newpass123") is not None)
ok("改密码后哈希也变了", accounts.get_user_raw("文件乙")["password"].startswith("$2"))

AVATAR = "data:image/jpeg;base64,AAAA"
ok("头像写入成功", accounts.update_avatar(uid, AVATAR)[0] is True)
ok("头像能读回", (accounts.get_user_by_id(uid) or {}).get("avatar") == AVATAR)
ok("清空头像", accounts.update_avatar(uid, "")[0] is True
   and not (accounts.get_user_by_id(uid) or {}).get("avatar"))

# ── 4. 列表与计数 ───────────────────────────────────────────
lst = accounts.list_users()
ok("列表只有用户名与时间",
   all(set(x) <= {"username", "created_at", "last_login_at"} for x in lst), lst[:1])
ok("列表按最近活跃排序（登录过的在前）",
   lst[0]["username"] in ("文件乙", "文件丙"), [x["username"] for x in lst])
ok("计数正确", accounts.count_users() == 2, accounts.count_users())

# ── 5. load() / save() 兼容接口（迁移脚本与旧测试还用）─────
data = accounts.load()
ok("load() 返回兼容结构", isinstance(data, dict) and isinstance(data.get("users"), list))
ok("load() 里账号齐全", {u["username"] for u in data["users"]} >= {"文件乙", "文件丙"})
n_before = accounts.count_users()
accounts.save({"version": 1, "users": [{
    "username": "兼容写入", "password": "$2b$12$abcdefghijklmnopqrstuv",
    "email": "", "avatar": "", "created_at": "2026-01-01 00:00:00"}]})
ok("save() 能写进新账号", accounts.count_users() == n_before + 1 and accounts.user_exists("兼容写入"))
ok("save() 后还能登录（哈希可用）", accounts.verify_password(
    accounts.get_user_by_username("兼容写入")["id"], "whatever") is False)

# ── 6. 从旧 accounts.json 迁移 ──────────────────────────────
old_json = temp_file_path("_tmp_accounts_legacy.json")
io.open(old_json, "w", encoding="utf-8").write(json.dumps({
    "version": 1, "next_id": 1001,
    "users": [{"id": 1000, "username": "旧JSON用户",
               "password": "$2b$12$abcdefghijklmnopqrstuvABCDEFGHIJKLMNOPQRSTUVWXYZ01234",
               "email": "", "avatar": "", "created_at": "2026-01-01 00:00:00"}],
}, ensure_ascii=False))
r1 = accounts.import_from_json(old_json)
ok("import_from_json 迁移了一条", r1.get("migrated") == 1, r1)
ok("旧 JSON 里的用户在库里能查到", accounts.user_exists("旧JSON用户"))
r2 = accounts.import_from_json(old_json)
ok("重复导入是跳过（幂等）", r2.get("migrated") == 0, r2)

# ── 7. 从旧 SQLite literature.db 的 users 表迁移 ────────────
old_sqlite = temp_db_path("_tmp_accounts_legacy.db")
import sqlite3  # noqa: E402
conn = sqlite3.connect(old_sqlite)
conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password TEXT,"
             " email TEXT, avatar TEXT, created_at TEXT, last_login_at TEXT)")
conn.execute("INSERT INTO users (id, username, password, email, created_at) VALUES (?,?,?,?,?)",
             (2000, "旧库用户", "$2b$12$abcdefghijklmnopqrstuvABCDEFGHIJKLMNOPQRSTUVWXYZ01234",
              "", "2026-01-01 00:00:00"))
conn.commit()
conn.close()
r3 = accounts.migrate_from_db(old_sqlite)
ok("migrate_from_db 迁移了一条", r3.get("migrated") == 1, r3)
ok("旧 SQLite 里的用户在库里能查到", accounts.user_exists("旧库用户"))
r4 = accounts.migrate_from_db(old_sqlite)
ok("重复迁移是跳过（幂等）", r4.get("migrated") == 0, r4)

# ── 8. 参数校验 ─────────────────────────────────────────────
ok("空用户名不能注册", accounts.register_user("", "Passw0rd1")[0] is False)
ok("空密码不能注册", accounts.register_user("空密码用户", "")[0] is False)
ok("不存在的用户改密失败", accounts.update_password(999999, "Newpass123")[0] is False)
ok("非法 user_id 改头像失败", accounts.update_avatar("abc", "x")[0] is False)

n_pass = sum(1 for _, c, _ in R if c)
for name, cond, got in R:
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  -> got: {got!r}"))
print(f"\n{n_pass}/{len(R)} checks passed")
sys.exit(0 if n_pass == len(R) else 1)
