"""Vector index — 向量索引 (Phase 6).

Wraps ChromaDB for persistent vector storage and query. If chromadb is
not installed, falls back to an in-memory numpy cosine-similarity index
so the system remains usable (with a warning in the log).

Embedding generation:
- Primary: sentence-transformers with a local model (bge-small-zh-v1.5
  or similar). Model is downloaded once on first use.
- Fallback: character n-gram hashing (pure Python) — deterministic,
  offline, but weaker semantically. Never fabricates embeddings.

The fallback only changes *retrieval quality*, never data content.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from src.chunker.chunker import DocumentChunk
from src.core.config import get_config
from src.utils.logger import setup_logger

logger = setup_logger("cadkb.index.vector")


def stable_chunk_id(source_type: str, content: str) -> str:
    """确定性块 ID —— **只按内容哈希**（2026-11-14 修复，二次修订）。

    原实现 DocumentChunk.chunk_id 默认 uuid4()，每次"重建"都生成新 ID，
    upsert 无法覆盖只能追加 → 实测 652,721 块里只有 52,960 个唯一内容
    （重复约 12 倍），HNSW 索引膨胀到 1.4GB，冷启动加载 8~9 分钟。

    第一版修复把 drawing_id 也算进哈希（同图去重、跨图各存一份），
    实测仍有大量冗余：同一车间的多个日期版本（20250717/20250320/…）、
    多张图纸共用的标准说明，内容一字不差却各存一份向量。

    现改为只按 (source_type, content) 哈希：
    - 同一内容全局只存一份向量；
    - 出处全部记录在 metadata 的 drawing_ids（"|" 分隔）；
    - upsert 天然幂等，重复重建不再膨胀。
    """
    raw = "|".join([
        (source_type or "").strip(),
        (content or "").strip(),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:32]

# Embedding model names (HuggingFace). bge-small-zh is small & Chinese.
DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
FALLBACK_MODEL = "paraphrase-multilingual-MiniLM-L12-v2"  # smaller multilingual

# N-gram hashing dimensions for the pure-Python fallback
HASH_DIM = 512
NGRAM_N = 2

_chroma_available: bool | None = None
_embedder: Any | None = None
_embedder_backend: str | None = None

# 工程映射缓存（drawing_id -> project_id / file_id -> project_id，懒加载）
_proj_map: dict[str, str] | None = None


def _load_proj_map() -> dict[str, str]:
    """从 cadkb.db files 表加载 project_id 映射（key=drawing_id 或 file_id）。"""
    global _proj_map
    if _proj_map is not None:
        return _proj_map
    m: dict[str, str] = {}
    try:
        import sqlite3
        from src.core.config import get_config
        db_path = get_config().db_path
        if Path(db_path).exists():
            db = sqlite3.connect(str(db_path))
            try:
                c = db.cursor()
                for r in c.execute(
                    "SELECT drawing_id, project_id FROM files "
                    "WHERE drawing_id IS NOT NULL AND drawing_id != ''"
                ).fetchall():
                    m[r[0]] = (r[1] or "").strip()
                for r in c.execute(
                    "SELECT file_id, project_id FROM files"
                ).fetchall():
                    m[r[0]] = (r[1] or "").strip()
            finally:
                db.close()
    except Exception as e:
        logger.warning(f"加载 project_id 映射失败（向量索引不带工程标签）: {e}")
    _proj_map = m
    return _proj_map


def resolve_project_id(drawing_id: str, source_type: str = "") -> str:
    """按 drawing_id/file_id 解析工程 id（查 files 表），未命中返回空（平台级）。"""
    if not drawing_id:
        return ""
    # CAD 块用 drawing_id 映射；document 块 drawing_id 槽位存的就是 file_id，同样查
    return _load_proj_map().get(drawing_id, "")


def _check_chroma() -> bool:
    """Check whether chromadb is importable."""
    global _chroma_available
    if _chroma_available is None:
        try:
            import chromadb  # noqa: F401
            _chroma_available = True
        except ImportError:
            _chroma_available = False
    return _chroma_available


class NGramEmbedder:
    """Pure-Python character n-gram hashing embedder (fallback)."""

    dim = HASH_DIM

    def __init__(self) -> None:
        logger.warning(
            "使用 N-Gram 哈希向量（降级方案）。"
            "安装 chromadb + sentence-transformers 后可升级为语义向量。"
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * HASH_DIM
        chars = text.lower()
        for i in range(len(chars) - NGRAM_N + 1):
            gram = chars[i : i + NGRAM_N]
            h = int(hashlib.md5(gram.encode("utf-8")).hexdigest(), 16)
            vec[h % HASH_DIM] += 1.0
        # Normalize
        norm = sum(v * v for v in vec) ** 0.5
        if norm > 0:
            vec = [v / norm for v in vec]
        return vec


def _get_embedder():
    """Get (lazily) the best available embedder."""
    global _embedder, _embedder_backend
    if _embedder is not None:
        return _embedder

    # Try sentence-transformers first
    try:
        from sentence_transformers import SentenceTransformer
        _embedder = SentenceTransformer(DEFAULT_MODEL)
        _embedder_backend = "sentence-transformers"
        logger.info(f"Embedding 模型已加载: {DEFAULT_MODEL}")
        return _embedder
    except Exception as e:
        logger.warning(f"sentence-transformers 加载失败: {e}")

    # Fallback: n-gram hashing
    _embedder = NGramEmbedder()
    _embedder_backend = "ngram"
    return _embedder


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a list of texts into vectors.

    Returns list of float lists. Empty/whitespace texts yield zero vectors.
    """
    if not texts:
        return []
    emb = _get_embedder()
    try:
        if _embedder_backend == "sentence-transformers":
            vecs = emb.encode(texts, normalize_embeddings=True, show_progress_bar=False)
            return [list(map(float, v)) for v in vecs]
        return emb.embed(texts)
    except Exception as e:
        logger.error(f"Embedding 生成失败: {e}")
        return [[0.0] * HASH_DIM for _ in texts]


class VectorIndex:
    """Vector index over document chunks."""

    def __init__(self, persist_dir: str | Path | None = None):
        config = get_config()
        self.persist_dir = Path(
            persist_dir or config.embeddings_dir
        )
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self._collection = None
        self._client = None
        self._chunks: dict[str, DocumentChunk] = {}  # chunk_id -> chunk
        self._vectors: dict[str, list[float]] = {}  # chunk_id -> vector

    @property
    def backend(self) -> str:
        if _check_chroma():
            return "chroma"
        return "memory"

    def _ensure_collection(self):
        """Lazily open the Chroma collection (if available)."""
        if self._collection is not None:
            return
        if not _check_chroma():
            return
        try:
            import chromadb
            self._client = chromadb.PersistentClient(path=str(self.persist_dir))
            self._collection = self._client.get_or_create_collection(
                name="cadkb_chunks",
                metadata={"hnsw:space": "cosine"},
            )
        except Exception as e:
            logger.warning(f"Chroma 初始化失败，使用内存索引: {e}")
            self._collection = None

    def clear_all(self) -> bool:
        """彻底清空索引：删除 chroma 集合 + 清本地缓存（2026-11-14 修复）。

        原 rebuild 用 `if vi._collection is not None` 判断是否删除集合，
        但 _collection 是懒加载、初始为 None → 删除被静默跳过，
        "重建"退化为在旧索引上追加副本（uuid4 随机 ID 无法覆盖）。
        本方法先建立连接再删，杜绝该缺陷。

        Returns:
            True 表示集合已删除，False 表示仅清空了内存索引。
        """
        self._chunks.clear()
        self._vectors.clear()
        if not _check_chroma():
            logger.warning("chromadb 不可用，仅清空内存索引")
            return False
        try:
            # 只建 client，不 get_or_create_collection —— 避免为了删除而
            # 先把整个 HNSW 索引读进内存（十几万块时会白等几分钟）
            import chromadb
            if self._client is None:
                self._client = chromadb.PersistentClient(path=str(self.persist_dir))
            self._client.delete_collection("cadkb_chunks")
            logger.info("已删除旧集合 cadkb_chunks（下次写入时重建）")
            return True
        except Exception as e:
            logger.warning(f"删除集合失败: {e}")
            return False
        finally:
            self._collection = None

    # ── indexing ────────────────────────────────────────────────────

    def index_chunks(
        self,
        chunks: list[DocumentChunk],
        drawings_map: dict[str, list[str]] | None = None,
    ) -> int:
        """Embed and store chunks.

        Args:
            chunks: 待写入的块。
            drawings_map: 可选，{content_id: [drawing_id, ...]} 预合并的出处清单
                （rebuild 阶段已做过跨图去重，直接传入可省一次元数据回读）。

        Returns:
            实际写入（去重后）的块数。
        """
        if not chunks:
            return 0

        # ── 内容级去重 + 收集出处（2026-11-14）──────────────────────
        uniq: dict[str, DocumentChunk] = {}
        drawings: dict[str, list[str]] = {}
        for c in chunks:
            cid = stable_chunk_id(c.source_type, c.content)
            if cid not in uniq:
                uniq[cid] = c
                drawings[cid] = []
            if drawings_map and cid in drawings_map:
                for d in drawings_map[cid]:
                    d = (d or "").strip()
                    if d and d not in drawings[cid]:
                        drawings[cid].append(d)
            d = (c.drawing_id or "").strip()
            if d and d not in drawings[cid]:
                drawings[cid].append(d)

        ids = list(uniq.keys())
        chunks = [uniq[i] for i in ids]

        self._ensure_collection()

        # 已存在块：把旧出处合并进来（增量导入时不丢历史图纸）
        if self._collection is not None and ids:
            try:
                GET_BATCH = 2000
                for i in range(0, len(ids), GET_BATCH):
                    res = self._collection.get(
                        ids=ids[i:i + GET_BATCH], include=["metadatas"])
                    for mid, meta in zip(res.get("ids") or [],
                                         res.get("metadatas") or []):
                        meta = meta or {}
                        old = str(meta.get("drawing_ids")
                                  or meta.get("drawing_id") or "")
                        lst = drawings.setdefault(mid, [])
                        for d in old.split("|"):
                            d = d.strip()
                            if d and d not in lst:
                                lst.append(d)
            except Exception as e:
                logger.warning(f"读取已有块元数据失败（跳过出处合并）: {e}")

        texts = [c.content for c in chunks]
        vectors = embed_texts(texts)

        # Keep local copies for memory fallback
        for cid, c, vec in zip(ids, chunks, vectors):
            self._chunks[cid] = c
            self._vectors[cid] = vec

        if self._collection is not None:
            def _build_meta(cid: str, c: Any) -> dict:
                meta = {
                    "drawing_id": c.drawing_id,
                    # 跨图重复只存一份向量，出处全部记在这里
                    "drawing_ids": "|".join(drawings.get(cid, [c.drawing_id])[:30]),
                    "source_type": c.source_type,
                    "entity_id": c.entity_id,
                    "handle": c.handle or "",
                    "layer": c.layer or "",
                    "layout": c.layout or "",
                    # 工程标签（P1）：按 files 表反查；未命中=平台级
                    "project_id": resolve_project_id(c.drawing_id, c.source_type),
                }
                # 块自带元数据（文档块的 file_name/file_type/chunk_index 等）
                for k, v in (c.metadata or {}).items():
                    if k in meta:
                        continue
                    if isinstance(v, (str, int, float, bool)):
                        meta[k] = v
                return meta

            try:
                # chromadb 单次 upsert 有 batch 上限（默认 5000 左右），分批写入
                BATCH = 2000
                for i in range(0, len(chunks), BATCH):
                    batch = chunks[i:i + BATCH]
                    batch_ids = ids[i:i + BATCH]
                    self._collection.upsert(
                        ids=batch_ids,
                        embeddings=vectors[i:i + BATCH],
                        documents=[c.content for c in batch],
                        metadatas=[_build_meta(cid, c)
                                   for cid, c in zip(batch_ids, batch)],
                    )
            except Exception as e:
                logger.warning(f"Chroma upsert 失败，仅内存索引: {e}")
        logger.info(f"向量索引: 已索引 {len(chunks)} 个块 (backend={self.backend})")
        return len(chunks)

    def delete_drawing(self, drawing_id: str) -> int:
        """把某张图纸的出处从索引里摘掉（2026-11-14 改为"出处感知"）。

        内容级去重后，一段文本可能同时属于多张图纸。这里不能整块删除：
        - 若块还属于其他图纸 → 只把本图纸从 drawing_ids 里移除；
        - 若已无其他出处 → 才真正删除该块。

        Returns:
            真正删除的块数（仅更新出处的块不计入）。
        """
        self._ensure_collection()
        if self._collection is None:
            removed = [cid for cid, c in self._chunks.items()
                       if c.drawing_id == drawing_id]
            for cid in removed:
                self._chunks.pop(cid, None)
                self._vectors.pop(cid, None)
            return len(removed)

        to_delete: list[str] = []
        to_update_ids: list[str] = []
        to_update_meta: list[dict] = []
        try:
            res = self._collection.get(
                where={"drawing_id": drawing_id}, include=["metadatas"])
            for cid, meta in zip(res.get("ids") or [],
                                 res.get("metadatas") or []):
                meta = meta or {}
                merged = [d for d in str(meta.get("drawing_ids")
                                         or meta.get("drawing_id") or "").split("|")
                          if d and d != drawing_id]
                if merged:
                    new_meta = dict(meta)
                    new_meta["drawing_id"] = merged[0]
                    new_meta["drawing_ids"] = "|".join(merged[:30])
                    to_update_ids.append(cid)
                    to_update_meta.append(new_meta)
                else:
                    to_delete.append(cid)
        except Exception as e:
            logger.warning(f"查询待删块失败: {e}")
            return 0

        if to_delete:
            try:
                self._collection.delete(ids=to_delete)
            except Exception as e:
                logger.warning(f"Chroma delete 失败: {e}")
        if to_update_ids:
            try:
                self._collection.update(ids=to_update_ids,
                                        metadatas=to_update_meta)
            except Exception as e:
                logger.warning(f"Chroma update 失败: {e}")

        for cid in to_delete:
            self._chunks.pop(cid, None)
            self._vectors.pop(cid, None)
        return len(to_delete)

    # ── query ───────────────────────────────────────────────────────

    def query(
        self,
        query_text: str,
        top_k: int = 10,
        where: dict | None = None,
    ) -> list[dict]:
        """Vector similarity search.

        Returns:
            List of dicts: {chunk_id, content, drawing_id, source_type,
            handle, layer, score, metadata}.
        """
        self._ensure_collection()
        vec = embed_texts([query_text])[0]

        if self._collection is not None:
            try:
                res = self._collection.query(
                    query_embeddings=[vec],
                    n_results=top_k,
                    where=where,
                )
                ids = res["ids"][0]
                distances = res["distances"][0]
                documents = res["documents"][0]
                metadatas = res["metadatas"][0]
                out = []
                for i, cid in enumerate(ids):
                    m = metadatas[i] or {}
                    out.append({
                        "chunk_id": cid,
                        "content": documents[i] if i < len(documents) else "",
                        "drawing_id": m.get("drawing_id", ""),
                        "source_type": m.get("source_type", ""),
                        "handle": m.get("handle", ""),
                        "layer": m.get("layer", ""),
                        "score": round(float(1 - distances[i]), 4),
                        "metadata": m,
                    })
                return out
            except Exception as e:
                logger.warning(f"Chroma query 失败，使用内存索引: {e}")

        # Memory fallback: cosine similarity over stored vectors
        import math

        results = []
        for cid, v in self._vectors.items():
            c = self._chunks[cid]
            if not _match_where(c, where):
                continue
            sim = _cosine(vec, v)
            results.append({
                "chunk_id": cid,
                "content": c.content,
                "drawing_id": c.drawing_id,
                "source_type": c.source_type,
                "handle": c.handle or "",
                "layer": c.layer or "",
                "score": round(sim, 4),
                "metadata": {"source_type": c.source_type},
            })
        results.sort(key=lambda r: r["score"], reverse=True)
        return results[:top_k]

    def query_project(
        self,
        query_text: str,
        top_k: int = 10,
        project_id: str = "",
        where: dict | None = None,
    ) -> list[dict]:
        """工程隔离向量查询（P1）：平台级 + 本工程 两次等值查询合并。

        规避 Chroma 1.5.9 bug：$in/$or 列表含空字符串 "" 时非空值全部丢失。
        改为 project_id 等值查询两次（本工程 / 平台级空串）合并去重。
        project_id 空 = 平台级查询（不隔离）。
        """
        if not project_id:
            return self.query(query_text, top_k=top_k, where=where)
        n = max(top_k * 2, 20)
        w_proj = self._compose_where(where, "project_id", project_id)
        w_plat = self._compose_where(where, "project_id", "")
        # 工程级结果轻度加权（×1.15）：避免平台级大库挤占工程资料，同时不严重扭曲排序
        proj_results = [
            {**r, "score": round(r.get("score", 0) * 1.15, 4)}
            for r in self.query(query_text, top_k=n, where=w_proj)
        ]
        plat_results = self.query(query_text, top_k=n, where=w_plat)
        merged = proj_results + plat_results
        seen: set[str] = set()
        out: list[dict] = []
        for r in merged:
            cid = r.get("chunk_id")
            if cid in seen:
                continue
            seen.add(cid)
            out.append(r)
        out.sort(key=lambda x: x.get("score", 0), reverse=True)
        return out[:top_k]

    @staticmethod
    def _compose_where(where: dict | None, field: str, value) -> dict:
        """把等值条件合并进既有 where（无 where 时直接等值）。"""
        if not where:
            return {field: value}
        return {"$and": [where, {field: value}]}

    def count(self) -> int:
        self._ensure_collection()
        if self._collection is not None:
            try:
                return self._collection.count()
            except Exception:
                pass
        return len(self._chunks)


def _match_where(chunk: "DocumentChunk", where: dict | None) -> bool:
    """内存兜底检索的 where 匹配（支持 $and / 等值 / project_id $in）。

    覆盖字段：drawing_id / source_type / project_id（后两者含反查）。
    """
    if not where:
        return True
    if "$and" in where:
        return all(_match_where(chunk, w) for w in where["$and"])
    for k, v in where.items():
        if k == "drawing_id":
            val = chunk.drawing_id
        elif k == "source_type":
            val = chunk.source_type
        elif k == "project_id":
            val = resolve_project_id(chunk.drawing_id, chunk.source_type)
        else:
            val = getattr(chunk, k, "") or ""
        if isinstance(v, dict) and "$in" in v:
            if val not in v["$in"]:
                return False
        elif val != v:
            return False
    return True


def _cosine(a: list[float], b: list[float]) -> float:
    import math

    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


# ---------------------------------------------------------------------------
# 进程内单例（2026-11-13 修复内存泄漏）
# ---------------------------------------------------------------------------
# 背景：VectorIndex.__init__ 每次都新建 chromadb.PersistentClient，
# 而 chroma 会把整份 HNSW 索引（本库约 1.4GB）映射进进程内存且不主动释放。
# 导入链路里 importer 每处理一个文件就 VectorIndex() 一次（删除旧向量 + 写新向量），
# 监听器连续跑两天累积到 10GB 级，并把系统物理内存压到不足 2GB；
# 同时多个 client 并发打开同一 chroma 目录 → sqlite 写锁互抢 → 8100 检索卡死。
#
# 现在统一走 get_vector_index()：同一 persist_dir 在进程内只创建一次。
# ---------------------------------------------------------------------------
_VI_CACHE: dict[str, "VectorIndex"] = {}
_VI_LOCK = threading.Lock()


def get_vector_index(persist_dir: str | Path | None = None) -> "VectorIndex":
    """获取进程内共享的 VectorIndex（按 persist_dir 缓存，线程安全）。

    与直接 `VectorIndex()` 的区别：不会重复打开 chroma 目录、
    不会重复映射 HNSW 索引，从而避免内存累积与写锁争抢。
    """
    config = get_config()
    target = Path(persist_dir or config.embeddings_dir).resolve()
    key = str(target).lower()
    with _VI_LOCK:
        vi = _VI_CACHE.get(key)
        if vi is None:
            vi = VectorIndex(target)
            _VI_CACHE[key] = vi
            logger.info(f"向量索引实例已创建（进程内复用）: {key}")
        return vi


def vector_index_loaded() -> "VectorIndex | None":
    """取已创建的实例；尚未创建则返回 None —— **不会触发加载**。

    供 /api/status 这类健康检查使用：避免统计接口顺带把 1.4GB 索引
    拽进内存（那会让状态页卡 8~9 分钟，看起来像服务挂了）。
    """
    with _VI_LOCK:
        for vi in _VI_CACHE.values():
            return vi
    return None


# ---------------------------------------------------------------------------
# 向量入库长度门槛（2026-11-14 索引瘦身）
# ---------------------------------------------------------------------------
# 体检结论（65.3 万块）：79.8% 的块内容 ≤8 字，平均仅 8.8 字，抽样是
#   GL12-1 / %%C140X5 / 5.750 / gc111 / DN25 / CD / 003 这类图纸碎片
#   （位号、尺寸、CAD 格式符、块名噪声）。
# 这类碎片：语义价值≈0，却占了 1.4GB 索引的八成体积，把冷启动拖到 8~9 分钟。
# 它们的关键词检索能力由 texts_fts（124 万行）/ attributes_fts（23.6 万行）完整覆盖，
# 因此向量库不再收录，只留真正有语义的块（>8 字）。
# 需要恢复旧行为时置 CADKB_VECTOR_MIN_CHARS=0。
MIN_VECTOR_CHUNK_CHARS = int(os.environ.get("CADKB_VECTOR_MIN_CHARS", "8"))


def filter_embeddable_chunks(chunks, min_chars: int | None = None):
    """过滤掉过短的块，只保留值得向量化的内容。

    返回 (保留列表, 丢弃数)。min_chars 为 0 或负数时不丢任何块。
    """
    if not chunks:
        return [], 0
    limit = MIN_VECTOR_CHUNK_CHARS if min_chars is None else min_chars
    if limit <= 0:
        return list(chunks), 0
    kept = [c for c in chunks if len((c.content or "").strip()) >= limit]
    return kept, len(chunks) - len(kept)
