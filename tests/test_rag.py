"""检索增强问答（rag.py）—— 离线单测，用临时库，不触网。

重点验四件事：
1. **论文元数据能变成可检索的语料**：题录 + 摘要都进 FTS5，重复入库幂等；
2. **中文短词能命中**：中文 2-gram 让"遥感""脑机"这种两个字的词搜得到，
   单字查询退回 LIKE 也不会空手而归；
3. **没命中就不调模型**：CRAG 式兜底，避免拿空上下文硬编；
4. **有命中时 Prompt 带编号和原文**：回答能追溯到具体片段。

用临时数据库，不碰 literature.db。
"""
import os

import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("FLASK_SECRET_KEY", "0123456789abcdef" * 4)
sys.path.insert(0, ROOT)
import paths  # noqa: E402,F401
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _writable_temp import temp_db_path  # noqa: E402

import database as db  # noqa: E402

db.DB_PATH = temp_db_path("_tmp_rag.db")
if os.path.exists(db.DB_PATH):
    os.remove(db.DB_PATH)
db.init_db()

import rag  # noqa: E402

R = []


def ok(name, cond, got=None):
    R.append((name, bool(cond), got))


PAPERS = [
    {
        "id": "openalex:W001",
        "source": "openalex",
        "sourceLabel": "OpenAlex",
        "title": "旋转不变性在遥感图像语义分割中的应用研究",
        "authors": ["张三", "李四"],
        "year": 2025,
        "venue": "遥感学报",
        "abstract": "针对遥感图像中目标方向多变的问题，本文提出一种旋转不变特征。"
                    "在遥感图像语义分割任务上，该方法显著优于基线模型。",
        "doi": "10.1000/abc",
        "citationCount": 12,
    },
    {
        "id": "crossref:10.2000/err",
        "source": "crossref",
        "sourceLabel": "Crossref",
        "title": "Error handling in distributed storage systems",
        "authors": ["Wang Wei"],
        "year": 2024,
        "venue": "IEEE Transactions",
        "abstract": "We study failure recovery. ERROR_CODE_4012 indicates a replica timeout. "
                    "The proposed retry policy reduces tail latency.",
        "tldr": "A retry policy for replica timeouts.",
    },
    {
        "id": "openalex:W003",
        "source": "openalex",
        "sourceLabel": "OpenAlex",
        "title": "图神经网络在脑机接口信号解码中的应用",
        "authors": ["王五"],
        "year": "未知",
        "abstract": "脑机接口的脑电信号噪声大，本文用图神经网络建模通道关系，"
                    "在运动想象任务上取得提升。癌症相关样本另行讨论。",
    },
]

# ── 1. 空库与入库 ────────────────────────────────────────────────
ok("空库统计为 0", rag.stats()["docs"] == 0 and rag.stats()["chunks"] == 0, rag.stats())

r1 = rag.ingest_papers(PAPERS)
ok("三篇全部入库", r1["ingested"] == 3, r1)
ok("题录块 + 摘要块都建了", r1["chunks_added"] >= 6, r1["chunks_added"])
ok("docs 计数正确", rag.stats()["docs"] == 3, rag.stats())

r2 = rag.ingest_papers(PAPERS)
ok("重复入库全部跳过", r2["ingested"] == 0 and r2["skipped"] == 3, r2)
ok("重复入库不新增 chunk", rag.stats()["chunks"] == r1["chunks_added"], rag.stats())

ok("空数组不报错", rag.ingest_papers([])["ingested"] == 0)
ok("非数组被拒绝", rag.ingest_papers({"id": "x"})["success"] is False)
ok("缺标题的条目跳过", rag.ingest_papers([{"authors": ["x"]}])["skipped"] == 1)

# ── 2. 检索：中文短词 / 英文编码 / 排序 / 兜底 ────────────────────
hits = rag.search("遥感", k=5)
ok("中文 2 字词能命中", hits and hits[0]["title"].startswith("旋转不变性"), hits[:1])
ok("命中带原文片段", "遥感图像" in hits[0]["text"], hits[0]["text"][:40])
ok("命中带题录元信息", hits[0]["meta"].get("authors") == ["张三", "李四"], hits[0]["meta"])

hits = rag.search("脑机", k=5)
ok("另一个 2 字词命中另一篇", hits and "图神经网络" in hits[0]["title"], hits[:1])

hits = rag.search("ERROR_CODE_4012", k=5)
ok("英文错误码能命中", hits and hits[0]["title"].startswith("Error handling"), hits[:1])

hits = rag.search("遥感图像语义分割", k=5)
ok("更相关的一篇排在前面", hits[0]["title"].startswith("旋转不变性"), [h["title"] for h in hits])
ok("检索得分降序", all(hits[i]["score"] >= hits[i + 1]["score"]
                        for i in range(len(hits) - 1)),
   [h["score"] for h in hits])

hits = rag.search("癌症", k=5)
ok("未出现在题录的摘要内容也能被搜到", hits and "图神经网络" in hits[0]["title"], hits[:1])

hits = rag.search("癌", k=1)
ok("单字查询走 LIKE 兜底", hits and "癌症" in hits[0]["text"], hits[:1])

ok("空问题不检索", rag.search("   ") == [])


# ── 3. 问答：没命中不调模型 ──────────────────────────────────────
class FakeChat:
    def __init__(self, reply="答案。[1]"):
        self.reply = reply
        self.calls = 0
        self.messages = None

    def __call__(self, messages, **kwargs):
        self.calls += 1
        self.messages = messages
        return self.reply, ""


fake = FakeChat()
res = rag.ask("量子色动力学里的胶子禁闭", chat_fn=fake)
ok("没命中直接说资料不足", res["success"] is True and "不足以回答" in res["answer"], res)
ok("没命中不调模型", fake.calls == 0 and res["used_llm"] is False, fake.calls)

# ── 4. 问答：有命中时拼 Prompt ──────────────────────────────────
fake = FakeChat("遥感图像用旋转不变特征分割，效果优于基线。[1]")
res = rag.ask("遥感图像怎么分割", k=3, chat_fn=fake)
ok("有命中调用一次模型", fake.calls == 1, fake.calls)
ok("Prompt 带编号引用", "[1]" in fake.messages[-1]["content"], fake.messages[-1]["content"][:80])
ok("Prompt 带原始问题", "遥感图像怎么分割" in fake.messages[-1]["content"], True)
ok("Prompt 带片段原文", "遥感图像" in fake.messages[-1]["content"], True)
ok("回答原样返回", res["answer"].endswith("[1]"), res["answer"])
ok("返回命中片段给前端", 1 <= len(res["hits"]) <= 3, len(res["hits"]))

fake = FakeChat("")
res = rag.ask("遥感", chat_fn=fake)
ok("模型失败仍返回片段", res["success"] is False and res["hits"], res)

ok("空问题被拒绝", rag.ask("")["success"] is False)
ok("k 参数被夹到上限", len(rag.search("遥感", k=999)) <= rag.MAX_K)

# ── 5. 长摘要切块 ───────────────────────────────────────────────
long_text = "这是一句用于测试切块的中文句子，长度适中。" * 60
pieces = rag._split_text(long_text)
ok("长文本被切成多块", len(pieces) > 1, len(pieces))
ok("每块不超过上限", all(len(p) <= rag.CHUNK_SIZE for p in pieces),
   [len(p) for p in pieces])

# ── 6. 历史回填 ─────────────────────────────────────────────────
rag.clear()
ok("清空后为 0", rag.stats()["docs"] == 0, rag.stats())

conn = db.get_db()
conn.execute(
    "INSERT INTO conversation_messages(conversation_id, role, content, papers) "
    "VALUES (?, ?, ?, ?)",
    (1, "assistant", "历史回答", '[{"id": "s2:hist1", "title": "历史里的论文", '
                              '"abstract": "这篇论文讨论遥感影像分类。"}]'))
conn.execute(
    "INSERT INTO workflows(user_id, goal, context_json) VALUES (?, ?, ?)",
    (1, "测试目标", '{"papers": [{"id": "s2:hist2", "title": "工作流里的论文", '
                   '"abstract": "这篇讨论脑机接口。"}]}'))
conn.commit()
conn.close()

r3 = rag.ingest_history()
ok("历史对话+工作流里的论文被回填", r3["ingested"] == 2, r3)
ok("回填的论文可检索", "历史" in rag.search("遥感影像", k=1)[0]["title"],
   rag.search("遥感影像", k=1)[:1])
ok("回填幂等", rag.ingest_history()["ingested"] == 0)

# ── 7. 清理 ─────────────────────────────────────────────────────
ok("clear 返回删除的 chunk 数", rag.clear() >= 1)
ok("clear 后计数归零", rag.stats()["docs"] == 0 and rag.stats()["chunks"] == 0, rag.stats())

n_pass = sum(1 for _, c, _ in R if c)
for name, cond, got in R:
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  -> got: {got!r}"))
print(f"\n{n_pass}/{len(R)} checks passed")
sys.exit(0 if n_pass == len(R) else 1)