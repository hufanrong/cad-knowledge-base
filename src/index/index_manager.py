"""Index manager — 索引管理 (Phase 6).

Provides rebuild/clear operations for the vector index, scanning all
drawings in the database and re-embedding their chunks.
"""

from __future__ import annotations

import re

from src.database.connection import get_session
from src.database.repositories import DrawingRepository
from src.index.vector_index import (
    MIN_VECTOR_CHUNK_CHARS,
    VectorIndex,
    filter_embeddable_chunks,
    get_vector_index,
)
from src.utils.logger import setup_logger

logger = setup_logger("cadkb.index.manager")

# ── 文档向量参数（2026-11-14 新增）──────────────────────────────────
# bge-small-zh-v1.5 的 max_seq_length=512 token，中文约 1 字≈1 token，
# 块长超过 ~500 字会被模型静默截断，因此上限压在 480 字。
DOC_CHUNK_SIZE = 480
DOC_CHUNK_OVERLAP = 80
DOC_MIN_CONTENT_CHARS = 200
# 只向量化"文字型"文档：excel 是表格灌水（占比 46%），image 是 OCR 噪声
DOC_SOURCE_TYPES = ("pdf", "word", "project")
# 浏览器保存的网页垃圾（导航/登录页），字数大但无信息量
DOC_SKIP_TITLE_KEYWORDS = ("智汇物流系统首页", "供应商门户")

_BOUNDARY = set("\n。！？；.!?;:：")


def _split_document(text: str, size: int = DOC_CHUNK_SIZE,
                   overlap: int = DOC_CHUNK_OVERLAP) -> list[str]:
    """把长正文切成带重叠的块，尽量落在句读/换行处，避免拦腰截断。"""
    if not text:
        return []
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    n = len(text)
    if n <= size:
        return [text]

    out: list[str] = []
    start = 0
    while start < n:
        end = min(start + size, n)
        if end < n:
            cut = -1
            # 优先向后找边界（最多再延伸 20 字凑完整句子，
            # 上限压在 500 字内，避免超 bge-small-zh 的 512 token 被静默截断）
            for i in range(end, min(end + 20, start + 500, n)):
                if text[i] in _BOUNDARY:
                    cut = i + 1
                    break
            if cut == -1:
                # 否则在前一窗口的 60% 之后向前找
                for i in range(end - 1, int(start + size * 0.6), -1):
                    if text[i] in _BOUNDARY:
                        cut = i + 1
                        break
            if cut != -1:
                end = cut
        piece = text[start:end].strip()
        if piece:
            out.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return out


def _chunks_from_documents(session) -> tuple[list, int, int]:
    """从 document_contents 生成文档块（source_type="document"）。

    Returns:
        (块列表, 跳过篇数, 覆盖篇数)
    """
    from src.chunker.chunker import DocumentChunk
    from sqlalchemy import text as _sql_text

    params = {f"st{i}": st for i, st in enumerate(DOC_SOURCE_TYPES)}
    params["min_chars"] = DOC_MIN_CONTENT_CHARS
    placeholders = ",".join(f":st{i}" for i in range(len(DOC_SOURCE_TYPES)))
    rows = session.execute(
        _sql_text(
            f"SELECT d.file_id, d.source_type, d.title, d.content, f.original_name "
            f"FROM document_contents d LEFT JOIN files f ON f.file_id = d.file_id "
            f"WHERE d.source_type IN ({placeholders}) "
            f"AND d.content IS NOT NULL AND LENGTH(d.content) > :min_chars"
        ),
        params,
    ).fetchall()

    chunks: list[DocumentChunk] = []
    skipped = 0
    used = 0
    for file_id, src_type, title, content, original_name in rows:
        name = (title or "").strip() or (original_name or "").strip()
        if any(k in (title or "") for k in DOC_SKIP_TITLE_KEYWORDS):
            skipped += 1
            continue
        pieces = _split_document(content or "")
        if not pieces:
            skipped += 1
            continue
        used += 1
        for idx, piece in enumerate(pieces):
            chunks.append(DocumentChunk(
                drawing_id=file_id,           # 文档块用 file_id 占 drawing_id 槽位
                source_type="document",
                content=piece,
                metadata={
                    "file_name": name[:180],
                    "file_type": src_type or "",
                    "chunk_index": idx,
                },
            ))
    return chunks, skipped, used


def rebuild_vector_index(clear_first: bool = True) -> int:
    """Rebuild the vector index from all drawings in the database.

    Reads persisted texts/attributes/title fields/equipment/dimensions
    from the database (no re-parsing of source files needed).

    Args:
        clear_first: If True, wipe the whole index before rebuilding.

    Returns:
        Number of chunks indexed.
    """
    from src.chunker.chunker import DocumentChunk

    vi = get_vector_index()

    if clear_first:
        # 2026-11-14 修复：原代码用 `if vi._collection is not None` 判断，
        # 而 _collection 懒加载初始为 None → 删除被静默跳过，重建变成追加副本。
        vi.clear_all()

    session = get_session()
    repo = DrawingRepository(session)
    drawings = repo.list_drawings(limit=10000)
    session.close()

    # ── 阶段一：全量读取 + 短块过滤 + 跨图去重（不嵌入，纯内存归并）──
    # 同一段文本常出现在同车间的多个日期版本里，逐图 index_chunks 会重复嵌入，
    # 实测 749 张图逐张写入要 2 小时以上且产出 20 万+ 冗余块。
    from src.index.vector_index import stable_chunk_id

    bucket: dict[str, dict] = {}
    dropped_short = 0
    dropped_dup = 0
    scanned = 0
    for d in drawings:
        try:
            chunks = _chunks_from_db(repo, d.drawing_id, d.file_name)
        except Exception as e:
            logger.error(f"读取失败 {d.file_name}: {e}")
            continue
        if not chunks:
            continue
        scanned += 1
        kept, cut = filter_embeddable_chunks(chunks)
        dropped_short += cut
        for c in kept:
            cid = stable_chunk_id(c.source_type, c.content)
            item = bucket.get(cid)
            if item is None:
                bucket[cid] = {"chunk": c, "drawings": [d.drawing_id]}
            else:
                dropped_dup += 1
                if d.drawing_id not in item["drawings"]:
                    item["drawings"].append(d.drawing_id)

    logger.info(
        f"阶段一(图纸)完成: 扫描 {scanned} 张图, 短块丢弃 {dropped_short}, "
        f"跨图重复合并 {dropped_dup}, 唯一块 {len(bucket)}")

    # ── 阶段一之二：文档正文并入（pdf/word/project，2026-11-14 新增）──
    doc_total = 0
    try:
        dsession = get_session()
        try:
            doc_chunks, doc_skipped, doc_used = _chunks_from_documents(dsession)
        finally:
            dsession.close()
        doc_dup = 0
        for c in doc_chunks:
            cid = stable_chunk_id(c.source_type, c.content)
            item = bucket.get(cid)
            if item is None:
                bucket[cid] = {"chunk": c, "drawings": [c.drawing_id]}
            else:
                doc_dup += 1
                if c.drawing_id not in item["drawings"]:
                    item["drawings"].append(c.drawing_id)
        doc_total = len(doc_chunks) - doc_dup
        logger.info(
            f"阶段一(文档)完成: 覆盖 {doc_used} 篇（跳过 {doc_skipped} 篇）"
            f"，切出 {len(doc_chunks)} 块，去重后新增 {doc_total} 块"
            f"，累计唯一块 {len(bucket)}")
    except Exception as e:
        logger.error(f"文档分块失败（跳过文档向量）: {e}")

    # ── 阶段二：只对唯一内容嵌入并写入（切片以控内存/输出进度）──
    total = 0
    items = list(bucket.items())
    SLICE = 4000
    for i in range(0, len(items), SLICE):
        part = items[i:i + SLICE]
        part_chunks = [v["chunk"] for _, v in part]
        part_map = {cid: v["drawings"] for cid, v in part}
        try:
            total += vi.index_chunks(part_chunks, drawings_map=part_map)
        except Exception as e:
            logger.error(f"写入失败（第 {i}-{i + len(part)} 块）: {e}")
            continue
        logger.info(f"写入进度: {min(i + SLICE, len(items))}/{len(items)} 块")

    if dropped_short:
        logger.info(f"瘦身过滤: 丢弃 {dropped_short} 个短块（<{MIN_VECTOR_CHUNK_CHARS} 字）")
    logger.info(f"向量索引重建完成: {total} 块")
    return total


def _chunks_from_db(repo, drawing_id: str, file_name: str) -> list:
    """Build chunks from persisted database rows (no re-parse)."""
    from src.chunker.chunker import DocumentChunk

    chunks: list[DocumentChunk] = []

    # Texts
    for t in repo.get_texts_by_drawing(drawing_id, limit=100000):
        content = (t.get("text_content") or "").strip()
        if not content:
            continue
        chunks.append(DocumentChunk(
            drawing_id=drawing_id,
            source_type="text",
            content=content,
            entity_id=t.get("entity_id", ""),
            handle=t.get("handle", ""),
            layer=t.get("layer", ""),
            metadata={"file_name": file_name, "text_type": t.get("text_type", "")},
        ))

    # Title block fields
    for tb in repo.get_title_blocks_by_drawing(drawing_id):
        for f in tb.get("fields", []):
            key = f.get("key", "")
            value = f.get("value", "")
            if not key and not value:
                continue
            chunks.append(DocumentChunk(
                drawing_id=drawing_id,
                source_type="title_field",
                content=f"{key}: {value}".strip(),
                layer=f.get("layer", ""),
                metadata={"file_name": file_name, "key": key},
            ))

    # Equipment
    for e in repo.get_equipment_by_drawing(drawing_id):
        parts = [e.get("equipment_no", ""), e.get("equipment_name", "")]
        parts = [p for p in parts if p]
        if not parts:
            continue
        chunks.append(DocumentChunk(
            drawing_id=drawing_id,
            source_type="equipment",
            content=" | ".join(parts),
            entity_id=e.get("equipment_id", ""),
            handle=e.get("handle", ""),
            layer=e.get("layer", ""),
            metadata={"file_name": file_name},
        ))

    # Pipes
    for p in repo.get_pipes_by_drawing(drawing_id):
        parts = [p.get("pipe_no", ""), p.get("diameter", ""), p.get("material", "")]
        parts = [x for x in parts if x]
        if not parts:
            continue
        chunks.append(DocumentChunk(
            drawing_id=drawing_id,
            source_type="pipe",
            content=" | ".join(parts),
            handle=p.get("handle", ""),
            layer=p.get("layer", ""),
            metadata={"file_name": file_name},
        ))

    return chunks


def vector_index_stats() -> dict:
    """Return vector index statistics."""
    vi = get_vector_index()
    return {
        "chunks": vi.count(),
        "backend": vi.backend,
        "persist_dir": str(vi.persist_dir),
    }
