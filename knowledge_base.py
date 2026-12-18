"""知识库：上传文档、分块检索、回答时引用。

文档以副本保存在程序旁边的 knowledge_files/，索引在 knowledge_base.sqlite。
都不进 git。支持 Word、PDF、Excel 和 Markdown。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

KB_DB = "knowledge_base.sqlite"
KB_FILES = "knowledge_files"
ALLOWED_SUFFIX = {".docx", ".pdf", ".xlsx", ".md", ".markdown", ".txt"}
MAX_DOC_BYTES = 8_000_000
CHUNK_SIZE = 500
CHUNK_OVERLAP = 80
MAX_CHUNKS_PER_DOC = 400
MAX_SEARCH_HITS = 6


class KnowledgeError(Exception):
    pass


_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS documents ("
    "id TEXT PRIMARY KEY, name TEXT NOT NULL, filename TEXT NOT NULL, "
    "suffix TEXT NOT NULL, size INTEGER NOT NULL, content_hash TEXT NOT NULL, "
    "source TEXT NOT NULL, workspace_rel TEXT NOT NULL, "
    "chunk_count INTEGER NOT NULL, status TEXT NOT NULL, "
    "note TEXT NOT NULL, added_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS chunks ("
    "id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, ordinal INTEGER NOT NULL, "
    "text TEXT NOT NULL, FOREIGN KEY(doc_id) REFERENCES documents(id) ON DELETE CASCADE)",
    "CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id)",
)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _safe_filename(name: str) -> str:
    base = Path(name or "文档").name.strip() or "文档"
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base)
    return base[:120]


def _normalize_suffix(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if suffix == ".markdown":
        return ".md"
    return suffix


def _tokenize(text: str) -> list[str]:
    text = (text or "").lower()
    tokens: list[str] = []
    for word in re.findall(r"[a-z0-9_]+", text):
        if len(word) >= 2:
            tokens.append(word)
    # CJK unigrams and bigrams
    chars = re.findall(r"[\u4e00-\u9fff]", text)
    tokens.extend(chars)
    for i in range(len(chars) - 1):
        tokens.append(chars[i] + chars[i + 1])
    return tokens


# 这些二字词在办公材料里到处都有，单靠它们对上，不算找到了相关资料。
_WEAK_BIGRAMS = {
    "公司", "员工", "工作", "我们", "可以", "需要", "什么", "怎么", "如何",
    "是否", "请问", "要求", "不要", "文件", "一下", "这个", "那个", "以及",
    "或者", "没有", "不是", "进行", "相关", "资料", "文档", "知识", "识库",
    "回答", "原文", "引用", "写明", "名称", "问题", "内容", "一个", "一些",
}


def _bigrams(text: str) -> set[str]:
    text = (text or "").lower()
    out: set[str] = set()
    for word in re.findall(r"[a-z0-9_]+", text):
        if len(word) >= 2:
            out.add(word)
    chars = re.findall(r"[一-鿿]", text)
    for i in range(len(chars) - 1):
        out.add(chars[i] + chars[i + 1])
    return out


def _looks_related(query: str, text: str) -> bool:
    """只对上单个常用字，或者只对上「公司」这类泛词时，不算相关。"""
    q = _bigrams(query)
    if not q:
        chars = set(re.findall(r"[一-鿿]", (query or "").lower()))
        return bool(chars & set(re.findall(r"[一-鿿]", (text or "").lower())))
    matched = q & _bigrams(text)
    if not matched:
        return False
    return bool(matched - _WEAK_BIGRAMS)


def _chunk_text(text: str) -> list[str]:
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return []
    parts: list[str] = []
    # Prefer paragraph breaks
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", raw) if p.strip()]
    if not paragraphs:
        paragraphs = [raw]
    buf = ""
    for para in paragraphs:
        if len(para) <= CHUNK_SIZE:
            if buf and len(buf) + 1 + len(para) > CHUNK_SIZE:
                parts.append(buf)
                buf = para
            else:
                buf = f"{buf}\n{para}".strip() if buf else para
            continue
        if buf:
            parts.append(buf)
            buf = ""
        start = 0
        while start < len(para):
            end = min(len(para), start + CHUNK_SIZE)
            parts.append(para[start:end])
            if end >= len(para):
                break
            start = max(end - CHUNK_OVERLAP, start + 1)
    if buf:
        parts.append(buf)
    return parts[:MAX_CHUNKS_PER_DOC]


def extract_text(filename: str, data: bytes) -> str:
    suffix = _normalize_suffix(filename)
    if suffix not in ALLOWED_SUFFIX:
        raise KnowledgeError("只支持 Word（.docx）、PDF、Excel（.xlsx）和 Markdown。")
    if not data:
        raise KnowledgeError("文件是空的。")
    if len(data) > MAX_DOC_BYTES:
        raise KnowledgeError("文件超过 8MB，知识库不收。")
    if suffix in {".md", ".txt"}:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise KnowledgeError("Markdown / 文本需要是 UTF-8。") from exc
        if "\x00" in text:
            raise KnowledgeError("这不是文本文件。")
        return text.strip()
    import office_files

    # Write to a temp-like path via BytesIO-style describe
    try:
        text, _blocks, _note = office_files._describe_bytes(suffix, data)
    except office_files.OfficeError as exc:
        raise KnowledgeError(str(exc)) from exc
    except Exception as exc:
        raise KnowledgeError(f"读不出这份文件：{exc}") from exc
    if not (text or "").strip():
        raise KnowledgeError("这份文件里没有抽出文字。")
    return text.strip()


@dataclass
class KnowledgeBase:
    path: Path | None
    files_dir: Path | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    error: str = ""

    def open(self) -> None:
        if self.path is None:
            self._mem_docs: list[dict] = []
            self._mem_chunks: dict[str, list[dict]] = {}
            self.files_dir = None
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.files_dir is None:
                self.files_dir = self.path.parent / KB_FILES
            self.files_dir.mkdir(parents=True, exist_ok=True)
            with self._session() as conn:
                for stmt in _SCHEMA:
                    conn.execute(stmt)
                conn.execute("PRAGMA foreign_keys = ON")
        except (OSError, sqlite3.DatabaseError) as exc:
            self.error = f"知识库读不了：{exc}"

    def close(self) -> None:
        pass

    def _session(self):
        from contextlib import contextmanager

        @contextmanager
        def session():
            conn = sqlite3.connect(str(self.path), timeout=30)
            conn.execute("PRAGMA foreign_keys = ON")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        return session()

    def public(self) -> dict:
        with self._lock:
            docs = self._list_docs()
            return {
                "ok": True,
                "error": self.error,
                "documents": docs,
                "count": len(docs),
                "allowed": sorted(ALLOWED_SUFFIX - {".markdown"}),
            }

    def _list_docs(self) -> list[dict]:
        if self.path is None:
            return [dict(d) for d in getattr(self, "_mem_docs", [])]
        with self._session() as conn:
            rows = conn.execute(
                "SELECT id, name, filename, suffix, size, content_hash, source, workspace_rel, "
                "chunk_count, status, note, added_at, updated_at FROM documents ORDER BY rowid DESC"
            ).fetchall()
        return [self._row_to_doc(r) for r in rows]

    def _row_to_doc(self, r) -> dict:
        return {
            "id": r[0],
            "name": r[1],
            "filename": r[2],
            "suffix": r[3],
            "size": r[4],
            "content_hash": r[5],
            "source": r[6],
            "workspace_rel": r[7],
            "chunk_count": r[8],
            "status": r[9],
            "note": r[10],
            "added_at": r[11],
            "updated_at": r[12],
        }

    def get(self, doc_id: str) -> dict | None:
        doc_id = (doc_id or "").strip()
        with self._lock:
            for doc in self._list_docs():
                if doc["id"] == doc_id:
                    return doc
        return None

    def add_bytes(self, filename: str, data: bytes, display_name: str = "") -> dict:
        filename = _safe_filename(filename)
        suffix = _normalize_suffix(filename)
        if suffix not in ALLOWED_SUFFIX:
            raise KnowledgeError("只支持 Word（.docx）、PDF、Excel（.xlsx）和 Markdown。")
        text = extract_text(filename, data)
        digest = hashlib.sha256(data).hexdigest()
        name = (display_name or Path(filename).stem or "文档").strip()[:80]
        doc_id = uuid.uuid4().hex[:12]
        stored_name = f"{doc_id}_{filename}"
        chunks = _chunk_text(text)
        if not chunks:
            raise KnowledgeError("没有可索引的文字。")
        now = _now()
        doc = {
            "id": doc_id,
            "name": name,
            "filename": filename,
            "suffix": suffix,
            "size": len(data),
            "content_hash": digest,
            "source": "upload",
            "workspace_rel": "",
            "chunk_count": len(chunks),
            "status": "ready",
            "note": "",
            "added_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._persist_new(doc, stored_name, data, chunks)
        return doc

    def add_from_workspace(self, workspace: Path, rel: str, display_name: str = "") -> dict:
        import tools

        try:
            target = tools.resolve(workspace, rel)
        except tools.ToolError as exc:
            raise KnowledgeError(str(exc)) from exc
        if not target.is_file():
            raise KnowledgeError("工作区里没有这个文件。")
        suffix = _normalize_suffix(target.name)
        if suffix not in ALLOWED_SUFFIX:
            raise KnowledgeError("只支持 Word（.docx）、PDF、Excel（.xlsx）和 Markdown。")
        try:
            data = target.read_bytes()
        except OSError as exc:
            raise KnowledgeError(f"读不了这个文件：{exc}") from exc
        filename = _safe_filename(target.name)
        text = extract_text(filename, data)
        digest = hashlib.sha256(data).hexdigest()
        name = (display_name or Path(filename).stem or "文档").strip()[:80]
        doc_id = uuid.uuid4().hex[:12]
        stored_name = f"{doc_id}_{filename}"
        chunks = _chunk_text(text)
        if not chunks:
            raise KnowledgeError("没有可索引的文字。")
        now = _now()
        rel_posix = tools.relative(workspace, target)
        doc = {
            "id": doc_id,
            "name": name,
            "filename": filename,
            "suffix": suffix,
            "size": len(data),
            "content_hash": digest,
            "source": "workspace",
            "workspace_rel": rel_posix,
            "chunk_count": len(chunks),
            "status": "ready",
            "note": f"来自工作区 {rel_posix}",
            "added_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._persist_new(doc, stored_name, data, chunks)
        return doc

    def _persist_new(self, doc: dict, stored_name: str, data: bytes, chunks: list[str]) -> None:
        if self.path is None:
            self._mem_docs.insert(0, dict(doc))
            self._mem_chunks[doc["id"]] = [
                {"id": f"{doc['id']}-{i}", "doc_id": doc["id"], "ordinal": i, "text": chunk}
                for i, chunk in enumerate(chunks)
            ]
            return
        assert self.files_dir is not None
        target = self.files_dir / stored_name
        target.write_bytes(data)
        try:
            with self._session() as conn:
                conn.execute(
                    "INSERT INTO documents (id, name, filename, suffix, size, content_hash, source, "
                    "workspace_rel, chunk_count, status, note, added_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        doc["id"],
                        doc["name"],
                        doc["filename"],
                        doc["suffix"],
                        doc["size"],
                        doc["content_hash"],
                        doc["source"],
                        doc["workspace_rel"],
                        doc["chunk_count"],
                        doc["status"],
                        doc["note"],
                        doc["added_at"],
                        doc["updated_at"],
                    ),
                )
                for i, chunk in enumerate(chunks):
                    conn.execute(
                        "INSERT INTO chunks (id, doc_id, ordinal, text) VALUES (?,?,?,?)",
                        (f"{doc['id']}-{i}", doc["id"], i, chunk),
                    )
        except Exception:
            if target.exists():
                try:
                    target.unlink()
                except OSError:
                    pass
            raise

    def replace_bytes(self, doc_id: str, data: bytes, filename: str | None = None) -> dict:
        doc_id = (doc_id or "").strip()
        with self._lock:
            doc = next((d for d in self._list_docs() if d["id"] == doc_id), None)
            if not doc:
                raise KnowledgeError("没有这份知识库文档。")
            use_name = _safe_filename(filename or doc["filename"])
            suffix = _normalize_suffix(use_name)
            if suffix not in ALLOWED_SUFFIX:
                raise KnowledgeError("只支持 Word（.docx）、PDF、Excel（.xlsx）和 Markdown。")
            text = extract_text(use_name, data)
            digest = hashlib.sha256(data).hexdigest()
            chunks = _chunk_text(text)
            if not chunks:
                raise KnowledgeError("没有可索引的文字。")
            now = _now()
            stored_name = f"{doc_id}_{use_name}"
            old_stored = f"{doc_id}_{doc['filename']}"
            if self.path is None:
                doc.update(
                    {
                        "filename": use_name,
                        "suffix": suffix,
                        "size": len(data),
                        "content_hash": digest,
                        "chunk_count": len(chunks),
                        "status": "ready",
                        "source": "upload",
                        "workspace_rel": "",
                        "note": "上传替换",
                        "updated_at": now,
                    }
                )
                self._mem_chunks[doc_id] = [
                    {"id": f"{doc_id}-{i}", "doc_id": doc_id, "ordinal": i, "text": chunk}
                    for i, chunk in enumerate(chunks)
                ]
                return dict(doc)
            assert self.files_dir is not None
            target = self.files_dir / stored_name
            target.write_bytes(data)
            if old_stored != stored_name:
                old = self.files_dir / old_stored
                if old.exists() and old != target:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            with self._session() as conn:
                conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                conn.execute(
                    "UPDATE documents SET filename=?, suffix=?, size=?, content_hash=?, "
                    "chunk_count=?, status=?, source=?, workspace_rel=?, note=?, updated_at=? WHERE id=?",
                    (use_name, suffix, len(data), digest, len(chunks), "ready", "upload", "", "上传替换", now, doc_id),
                )
                for i, chunk in enumerate(chunks):
                    conn.execute(
                        "INSERT INTO chunks (id, doc_id, ordinal, text) VALUES (?,?,?,?)",
                        (f"{doc_id}-{i}", doc_id, i, chunk),
                    )
            refreshed = next(d for d in self._list_docs() if d["id"] == doc_id)
            return refreshed

    def delete(self, doc_id: str) -> None:
        doc_id = (doc_id or "").strip()
        with self._lock:
            doc = next((d for d in self._list_docs() if d["id"] == doc_id), None)
            if not doc:
                raise KnowledgeError("没有这份知识库文档。")
            if self.path is None:
                self._mem_docs = [d for d in self._mem_docs if d["id"] != doc_id]
                self._mem_chunks.pop(doc_id, None)
                return
            assert self.files_dir is not None
            with self._session() as conn:
                conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
            stored = self.files_dir / f"{doc_id}_{doc['filename']}"
            if stored.exists():
                try:
                    stored.unlink()
                except OSError:
                    pass

    def sync_workspace_docs(self, workspace: Path | None) -> list[dict]:
        """工作区来源的文档：文件变了就重建索引，没了就标成缺失。"""
        changed: list[dict] = []
        if workspace is None:
            return changed
        with self._lock:
            docs = [d for d in self._list_docs() if d.get("source") == "workspace" and d.get("workspace_rel")]
        for doc in docs:
            result = self._sync_one_workspace(doc, workspace)
            if result is not None:
                changed.append(result)
        return changed

    def _sync_one_workspace(self, doc: dict, workspace: Path) -> dict | None:
        import tools

        rel = doc.get("workspace_rel") or ""
        try:
            target = tools.resolve(workspace, rel)
        except tools.ToolError:
            return self._mark_status(doc["id"], "missing", "工作区里已经没有这个文件，检索时不会再用它。")
        if not target.is_file():
            return self._mark_status(doc["id"], "missing", "工作区里已经没有这个文件，检索时不会再用它。")
        try:
            data = target.read_bytes()
        except OSError as exc:
            return self._mark_status(doc["id"], "error", f"读不了工作区文件：{exc}")
        digest = hashlib.sha256(data).hexdigest()
        if digest == doc.get("content_hash") and doc.get("status") == "ready":
            return None
        try:
            updated = self.replace_bytes(doc["id"], data, filename=target.name)
        except KnowledgeError as exc:
            return self._mark_status(doc["id"], "error", str(exc))
        # keep workspace source after replace_bytes
        with self._lock:
            if self.path is None:
                for item in self._mem_docs:
                    if item["id"] == doc["id"]:
                        item["source"] = "workspace"
                        item["workspace_rel"] = rel
                        item["note"] = f"来自工作区 {rel}（已同步）"
                        item["status"] = "ready"
                        return dict(item)
            else:
                with self._session() as conn:
                    conn.execute(
                        "UPDATE documents SET source=?, workspace_rel=?, note=?, status=? WHERE id=?",
                        ("workspace", rel, f"来自工作区 {rel}（已同步）", "ready", doc["id"]),
                    )
                refreshed = next(d for d in self._list_docs() if d["id"] == doc["id"])
                return refreshed
        return updated

    def _mark_status(self, doc_id: str, status: str, note: str) -> dict:
        with self._lock:
            if self.path is None:
                for item in self._mem_docs:
                    if item["id"] == doc_id:
                        item["status"] = status
                        item["note"] = note
                        item["updated_at"] = _now()
                        if status == "missing":
                            self._mem_chunks[doc_id] = []
                            item["chunk_count"] = 0
                        return dict(item)
                raise KnowledgeError("没有这份知识库文档。")
            with self._session() as conn:
                if status == "missing":
                    conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                    conn.execute(
                        "UPDATE documents SET status=?, note=?, chunk_count=0, updated_at=? WHERE id=?",
                        (status, note, _now(), doc_id),
                    )
                else:
                    conn.execute(
                        "UPDATE documents SET status=?, note=?, updated_at=? WHERE id=?",
                        (status, note, _now(), doc_id),
                    )
            return next(d for d in self._list_docs() if d["id"] == doc_id)

    def search(self, query: str, top_k: int = MAX_SEARCH_HITS) -> list[dict]:
        query = (query or "").strip()
        if not query:
            raise KnowledgeError("先写要检索的内容。")
        q_tokens = _tokenize(query)
        if not q_tokens:
            raise KnowledgeError("检索词太短。")
        q_set = set(q_tokens)
        with self._lock:
            docs = {d["id"]: d for d in self._list_docs() if d.get("status") == "ready"}
            if self.path is None:
                pairs = []
                for doc_id, chunks in getattr(self, "_mem_chunks", {}).items():
                    if doc_id not in docs:
                        continue
                    for chunk in chunks:
                        pairs.append((docs[doc_id], chunk["ordinal"], chunk["text"]))
            else:
                with self._session() as conn:
                    rows = conn.execute(
                        "SELECT doc_id, ordinal, text FROM chunks ORDER BY doc_id, ordinal"
                    ).fetchall()
                pairs = []
                for doc_id, ordinal, text in rows:
                    doc = docs.get(doc_id)
                    if not doc:
                        continue
                    pairs.append((doc, ordinal, text))
        scored: list[tuple[float, dict]] = []
        for doc, ordinal, text in pairs:
            c_tokens = _tokenize(text)
            if not c_tokens:
                continue
            if not _looks_related(query, text):
                continue
            c_set = set(c_tokens)
            overlap = q_set & c_set
            if not overlap:
                continue
            score = len(overlap) / (len(q_set) ** 0.5)
            # slight boost if query substring appears
            if query.lower() in text.lower():
                score += 2.0
            scored.append(
                (
                    score,
                    {
                        "doc_id": doc["id"],
                        "doc_name": doc["name"],
                        "filename": doc["filename"],
                        "ordinal": ordinal,
                        "snippet": text[:400],
                        "score": round(score, 4),
                    },
                )
            )
        scored.sort(key=lambda item: (-item[0], item[1]["doc_name"], item[1]["ordinal"]))
        # diversify a bit: at most 3 chunks per doc
        out: list[dict] = []
        per_doc: dict[str, int] = {}
        for _score, hit in scored:
            count = per_doc.get(hit["doc_id"], 0)
            if count >= 3:
                continue
            per_doc[hit["doc_id"]] = count + 1
            out.append(hit)
            if len(out) >= max(1, min(top_k, 12)):
                break
        return out

    def format_search_result(self, hits: list[dict]) -> str:
        if not hits:
            return (
                "未找到相关资料。知识库里没有与这个问题匹配的片段。"
                "请明确告诉用户：未找到相关资料，不要编造引用或文档名。"
            )
        lines = [f"检索到 {len(hits)} 条相关片段。回答时请标注文档名，并引用下面的片段，不要编造。"]
        for i, hit in enumerate(hits, 1):
            lines.append(
                f"[{i}] 文档《{hit['doc_name']}》（文件 {hit['filename']}）片段#{hit['ordinal']}:\n{hit['snippet']}"
            )
        return "\n\n".join(lines)


def open_kb(install: Path, store_path: Path | None = None) -> KnowledgeBase:
    if store_path is not None:
        path = Path(store_path)
        files = path.parent / KB_FILES
    else:
        path = install / KB_DB
        files = install / KB_FILES
    kb = KnowledgeBase(path=path, files_dir=files)
    kb.open()
    return kb
