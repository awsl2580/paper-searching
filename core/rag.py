"""检索增强问答（一期）—— 让「已检索到的论文元数据」变成能回答问题的知识库。

链路：

    离线：论文 → 题录块 + 摘要块 → MySQL FULLTEXT(ngram，默认 2-gram)
    在线：问题 → MATCH ... AGAINST 排序 → 拼 Prompt → DeepSeek → 带引用回答

三个取舍：

* **不做向量**：DeepSeek 只提供 chat/completions，没有 embeddings 接口，所以一期
  先用关键词检索把链路跑通。二期在 `search()` 旁边加一路向量召回，用 RRF 融合
  即可，表结构不用改。
* **用 MySQL 自带 ngram 分词**：原来 SQLite 版本手工把中文切成 2-gram 存进 FTS5；
  MySQL 的 `FULLTEXT ... WITH PARSER ngram` 默认 `ngram_token_size=2`，与原来的
  切法一致，索引由数据库维护，业务层不用再存 `text_tok`。单字查询（`癌`）在
  ngram 下没有 token，继续退回 `LIKE` 扫描。
* **没命中就不调模型**：直接回答"资料不足"。这就是 CRAG 的兜底分支，省一次调用，
  也避免模型拿空上下文硬编。

论文元数据来自 providers/ 的统一结构（见 providers/base.py 的 PAPER_KEYS），
已经存在 conversation_messages.papers 和 workflows.context_json 里的那些，
可以用 `ingest_history()` 一次性回填。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading

import database as db

CHUNK_SIZE = 450
CHUNK_OVERLAP = 60
DEFAULT_K = 5
MAX_K = 20
PER_DOC_LIMIT = 2

NO_HIT_ANSWER = "现有资料不足以回答这个问题（知识库里没有检索到相关文献）。"

SYSTEM_PROMPT = """你是科研文献检索助手。回答必须遵守：
1. 只依据给定的检索片段作答，不得引入片段之外的知识；
2. 每个结论后面用 [编号] 标注它来自哪一段；
3. 片段不足以回答时，直接说“现有资料不足以回答这个问题”，不要猜测或编造；
4. 用简体中文，条理清晰，不要复述整段原文。"""

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-./+]*")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_SENT_RE = re.compile(r"(?<=[。！？；!?;\n])")


def ensure_schema():
    """建表（幂等）。MySQL 的 DDL 集中在 mysqldb，这里只保证表在。"""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        import mysqldb as mdb
        if not mdb.table_exists("rag_chunks"):
            mdb.init_schema()
        _SCHEMA_READY = True


# ═══════════════════════════════════════════════════════════════
#  分词（只用于查询侧判断与二期扩展；索引由 MySQL ngram 负责）
# ═══════════════════════════════════════════════════════════════

def tokenize(text, dedupe=False):
    """中文 2-gram + 英文/数字原词。"""
    text = text or ""
    out = []
    for w in _WORD_RE.findall(text):
        out.append(w.lower())
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    if dedupe:
        return list(dict.fromkeys(out))
    return out


# ═══════════════════════════════════════════════════════════════
#  切块
# ═══════════════════════════════════════════════════════════════

def _split_text(text, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    """按句末标点聚合到 size 字，相邻块重叠 overlap 字。"""
    text = re.sub(r"[ \t]+", " ", (text or "").strip())
    if not text:
        return []
    if len(text) <= size:
        return [text]
    out, buf = [], ""
    for part in _SENT_RE.split(text):
        if not part:
            continue
        if len(buf) + len(part) <= size:
            buf += part
            continue
        if buf.strip():
            out.append(buf.strip())
            buf = buf[-overlap:] if overlap else ""
        while len(part) > size:
            out.append(part[:size].strip())
            part = part[size - overlap:]
        buf += part
    if buf.strip():
        out.append(buf.strip())
    return [x for x in out if x]


def _paper_meta(paper):
    authors = paper.get("authors") or []
    if isinstance(authors, str):
        authors = [authors]
    year = paper.get("year")
    return {
        "id": str(paper.get("id") or ""),
        "title": str(paper.get("title") or "").strip(),
        "authors": [str(a).strip() for a in authors if str(a).strip()],
        "year": "" if year in (None, "") else str(year),
        "source": str(paper.get("source") or ""),
        "sourceLabel": str(paper.get("sourceLabel") or paper.get("source") or ""),
        "venue": str(paper.get("venue") or paper.get("journal") or ""),
        "url": str(paper.get("url") or ""),
        "doi": str(paper.get("doi") or ""),
        "citationCount": paper.get("citationCount"),
    }


def _paper_blocks(paper):
    """一篇论文 → [(section, 正文)]。题录和摘要分成两块：
    标题检索命中题录块，正文检索命中摘要块，互不稀释。
    """
    meta = _paper_meta(paper)
    head = "《%s》\n作者：%s\n年份：%s｜来源：%s｜期刊/会议：%s" % (
        meta["title"] or "（无标题）",
        "、".join(meta["authors"]) or "未知作者",
        meta["year"] or "未知",
        meta["sourceLabel"] or "未知来源",
        meta["venue"] or "未标注",
    )
    blocks = [("题录", head)]
    abstract = str(paper.get("abstract") or "").strip()
    if abstract and "暂无摘要" not in abstract and abstract.lower() not in ("no abstract", "none"):
        blocks.append(("摘要", abstract))
    tldr = str(paper.get("tldr") or "").strip()
    if tldr and tldr not in abstract:
        blocks.append(("一句话摘要", tldr))
    return blocks


def _source_key(paper):
    pid = str(paper.get("id") or "").strip()
    if pid:
        return pid
    title = str(paper.get("title") or "").strip()
    if not title:
        return ""
    raw = "%s|%s" % (title, paper.get("year") or "")
    return "sha1:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


# ═══════════════════════════════════════════════════════════════
#  写入
# ═══════════════════════════════════════════════════════════════

def ingest_papers(papers, refresh=False):
    """论文元数据入库（按 id 幂等）。返回入库统计。"""
    ensure_schema()
    if not isinstance(papers, (list, tuple)):
        return {"success": False, "error": "papers 必须是数组"}

    conn = db.get_db()
    ingested = skipped = chunks_added = 0
    try:
        cur = conn.cursor()
        for paper in papers:
            if not isinstance(paper, dict):
                continue
            key = _source_key(paper)
            if not key:
                skipped += 1
                continue
            row = cur.execute("SELECT id FROM rag_docs WHERE source_key = ?", (key,)).fetchone()
            if row and not refresh:
                skipped += 1
                continue
            if row:
                doc_id = row[0]
                cur.execute("DELETE FROM rag_chunks WHERE doc_id = ?", (doc_id,))
                cur.execute("DELETE FROM rag_docs WHERE id = ?", (doc_id,))

            meta = _paper_meta(paper)
            cur.execute(
                "INSERT INTO rag_docs(source_key, title, source, year, meta_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (key, meta["title"], meta["source"], meta["year"],
                 json.dumps(meta, ensure_ascii=False)))
            doc_id = cur.lastrowid
            seq = 0
            for section, body in _paper_blocks(paper):
                for piece in _split_text(body):
                    if not piece.strip():
                        continue
                    cur.execute(
                        "INSERT INTO rag_chunks(doc_id, seq, section, text) "
                        "VALUES (?, ?, ?, ?)",
                        (doc_id, seq, section, piece))
                    seq += 1
                    chunks_added += 1
            ingested += 1
        conn.commit()
    finally:
        conn.close()

    return {"success": True, "ingested": ingested, "skipped": skipped,
            "chunks_added": chunks_added, **_counts()}


def _load_paper_list(raw):
    if isinstance(raw, list):
        return [p for p in raw if isinstance(p, dict)]
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return []
        return _load_paper_list(data)
    if isinstance(raw, dict):
        for key in ("papers", "results", "items"):
            if key in raw:
                return _load_paper_list(raw.get(key))
    return []


def ingest_history():
    """把历史对话和工作流里已经检索到的论文一次性回填进知识库。"""
    ensure_schema()
    papers = []
    conn = db.get_db()
    try:
        rows = conn.execute(
            "SELECT papers FROM conversation_messages "
            "WHERE papers IS NOT NULL AND papers != ''").fetchall()
        for row in rows:
            papers.extend(_load_paper_list(row[0]))
        rows = conn.execute(
            "SELECT context_json FROM workflows "
            "WHERE context_json IS NOT NULL AND context_json != ''").fetchall()
        for row in rows:
            papers.extend(_load_paper_list(row[0]))
    finally:
        conn.close()
    return ingest_papers(papers)


# ═══════════════════════════════════════════════════════════════
#  检索
# ═══════════════════════════════════════════════════════════════

# MySQL 的 MATCH 必须与 FULLTEXT 索引的列完全一致；
# ngram parser 会把查询串和正文都按 2 字符切，中文两字词可直接命中。
_HIT_SQL = (
    "SELECT c.id AS chunk_id, c.doc_id, c.section, c.text, "
    "       d.title, d.source, d.year, d.meta_json, "
    "       MATCH(c.text) AGAINST(%s IN NATURAL LANGUAGE MODE) AS score "
    "FROM rag_chunks c JOIN rag_docs d ON d.id = c.doc_id "
    "WHERE MATCH(c.text) AGAINST(%s IN NATURAL LANGUAGE MODE) "
    "ORDER BY score DESC, c.id ASC LIMIT %s"
)

_LIKE_SQL = (
    "SELECT c.id AS chunk_id, c.doc_id, c.section, c.text, "
    "       d.title, d.source, d.year, d.meta_json, 0.0 AS score "
    "FROM rag_chunks c JOIN rag_docs d ON d.id = c.doc_id "
    "WHERE c.text LIKE %s OR d.title LIKE %s ORDER BY c.id ASC LIMIT %s"
)


def _like_fallback(conn, query, limit):
    """问题里只剩单字（`癌`）时 ngram 没有可匹配的 token，退回 LIKE 扫描。
    几千个 chunk 的量级这样扫一次是毫秒级的。
    """
    needle = re.sub(r"[%_\\\s]+", "", query or "")[:12]
    if not needle:
        return []
    like = "%" + needle + "%"
    return conn.execute(_LIKE_SQL, (like, like, limit)).fetchall()


def search(query, k=DEFAULT_K):
    """全文检索。返回命中片段列表，同一篇论文最多占 PER_DOC_LIMIT 条。"""
    ensure_schema()
    query = (query or "").strip()
    if not query:
        return []
    try:
        k = int(k or DEFAULT_K)
    except (TypeError, ValueError):
        k = DEFAULT_K
    k = max(1, min(k, MAX_K))

    conn = db.get_db()
    try:
        rows = conn.execute(_HIT_SQL, (query, query, k * 5)).fetchall()
        if not rows:
            rows = _like_fallback(conn, query, k * 5)
    finally:
        conn.close()

    hits, per_doc = [], {}
    for row in rows:
        doc_id = row["doc_id"]
        if per_doc.get(doc_id, 0) >= PER_DOC_LIMIT:
            continue
        per_doc[doc_id] = per_doc.get(doc_id, 0) + 1
        try:
            meta = json.loads(row["meta_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        hits.append({
            "chunk_id": row["chunk_id"],
            "doc_id": doc_id,
            "title": row["title"],
            "section": row["section"],
            "text": row["text"],
            "source": row["source"],
            "year": row["year"],
            "score": round(float(row["score"] or 0.0), 4),
            "meta": meta,
        })
        if len(hits) >= k:
            break
    return hits


def _cite(index, hit):
    meta = hit.get("meta") or {}
    who = "、".join(meta.get("authors") or []) or "未知作者"
    year = str(meta.get("year") or "")
    tag = "，".join(x for x in (who, year) if x)
    return "[%d] 《%s》（%s）\n%s" % (index, hit.get("title") or "（无标题）", tag, hit["text"])


# ═══════════════════════════════════════════════════════════════
#  问答
# ═══════════════════════════════════════════════════════════════

def ask(query, k=DEFAULT_K, chat_fn=None):
    """检索 + 生成。没命中不调模型；模型失败时仍把片段返回给调用方。"""
    query = (query or "").strip()
    if not query:
        return {"success": False, "error": "问题不能为空"}

    hits = search(query, k=k)
    if not hits:
        return {"success": True, "answer": NO_HIT_ANSWER, "hits": [],
                "used_llm": False}

    if chat_fn is None:
        import llm
        if not llm.available():
            return {"success": False, "error": "未配置 DeepSeek API Key，检索片段已附上。",
                    "answer": "", "hits": hits, "used_llm": False}
        chat_fn = llm.chat

    context = "\n\n".join(_cite(i + 1, h) for i, h in enumerate(hits))
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "检索片段：\n%s\n\n问题：%s" % (context, query)},
    ]
    text, _reasoning = chat_fn(messages, kind="fast", max_tokens=1024, temperature=0.2)
    if not (text or "").strip():
        return {"success": False, "error": "模型调用失败，检索片段已附上，可先查看原文。",
                "answer": "", "hits": hits, "used_llm": True}
    return {"success": True, "answer": text.strip(), "hits": hits, "used_llm": True}


# ═══════════════════════════════════════════════════════════════
#  统计与清理
# ═══════════════════════════════════════════════════════════════

def _counts():
    conn = db.get_db()
    try:
        docs = conn.execute("SELECT COUNT(*) FROM rag_docs").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
        latest = conn.execute("SELECT MAX(created_at) FROM rag_docs").fetchone()[0]
    finally:
        conn.close()
    return {"docs": docs, "chunks": chunks, "latest": latest}


def stats():
    ensure_schema()
    return _counts()


def clear():
    ensure_schema()
    conn = db.get_db()
    try:
        removed = conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
        conn.execute("DELETE FROM rag_chunks")
        conn.execute("DELETE FROM rag_docs")
        conn.commit()
    finally:
        conn.close()
    return removed