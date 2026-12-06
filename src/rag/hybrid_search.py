"""Hybrid search — 混合检索 (Phase 6).

Combines:
1. Keyword full-text search (SQLite FTS5)
2. Vector semantic search (Chroma / memory fallback)
3. Structured search (equipment / title fields)

Results are merged, deduplicated by chunk/entity identity, and scored
with reciprocal rank fusion (RRF) + weighted combination.
"""

from __future__ import annotations

from src.index.search_service import SearchService
from src.index.search_result import SearchResult
from src.index.vector_index import VectorIndex, get_vector_index
from src.utils.logger import setup_logger

logger = setup_logger("cadkb.rag.hybrid")


class HybridSearch:
    """Unified hybrid retrieval."""

    # Weight of each signal in the final score (0-1)
    FTS_WEIGHT = 0.4
    VECTOR_WEIGHT = 0.5
    STRUCTURED_WEIGHT = 0.3

    def __init__(self, vector_index: VectorIndex | None = None):
        self.search_service = SearchService()
        self.vector_index = vector_index or get_vector_index()

    def close(self):
        self.search_service.close()

    def search(
        self,
        query: str,
        top_k: int = 10,
        where: dict | None = None,
        project_id: str = "",
    ) -> list[dict]:
        """Run hybrid search and return merged, ranked results.

        Args:
            project_id: 工程隔离（P1）——非空时 FTS/结构化/向量三层都只返回
                平台级(空/None) + 本工程 资料；空串 = 平台级查询不过滤。

        Returns:
            List of dicts:
            {
              "content": str, "source_type": str, "drawing_id": str,
              "handle": str, "layer": str, "score": float,
              "fts_score": float|None, "vector_score": float|None,
              "metadata": dict,
            }
        """
        # 1. Keyword search (FTS) over texts & attributes
        fts_results: list[SearchResult] = []
        try:
            fts_results = self.search_service.search(
                query=query, search_type="text", limit=top_k * 3,
                project_id=project_id,
            )
            fts_results += self.search_service.search(
                query=query, search_type="attribute", limit=top_k * 3,
                project_id=project_id,
            )
        except Exception as e:
            logger.warning(f"FTS 检索失败: {e}")

        # 2. Vector search（向量层工程过滤：平台级+本工程两次等值查询合并，
        #    规避 Chroma $in 空串 bug）
        vector_results: list[dict] = []
        try:
            vector_results = self.vector_index.query_project(
                query, top_k=top_k * 3, project_id=project_id, where=where,
            )
        except Exception as e:
            logger.warning(f"向量检索失败: {e}")

        # 3. Structured search (equipment / title fields)
        structured_results: list[SearchResult] = []
        try:
            structured_results = self.search_service.search(
                query=query, search_type="equipment", limit=top_k * 2,
                project_id=project_id,
            )
            structured_results += self.search_service.search(
                query=query, search_type="title_field", limit=top_k * 2,
                project_id=project_id,
            )
        except Exception as e:
            logger.warning(f"结构化检索失败: {e}")

        # 4. Document full-text（2026-11-13 新增）——文档正文通道
        #    documents_fts 一直存着全量正文（PDF/Word/Excel 抽取文本约 4,100 万字符），
        #    但这里原先只查图纸文本(texts)与属性(attributes)，文档正文从未参与问答，
        #    导致"说明书/装箱单/质证书在库里却问不出来"。此处并入同一套 FTS 打分。
        doc_fts_results: list[dict] = []
        try:
            from src.core.unified_search import search_document_content

            doc_fts_results = search_document_content(
                query, limit=top_k * 3, project_id=project_id)
        except Exception as e:
            logger.warning(f"文档正文检索失败: {e}")

        # Merge by content identity (normalized lower)
        merged: dict[str, dict] = {}

        def add_fts(r: SearchResult):
            key = f"fts:{r.result_type}:{r.drawing_id}:{r.content}".lower()
            if key in merged:
                merged[key]["fts_score"] = max(
                    merged[key].get("fts_score") or 0, r.score
                )
                return
            merged[key] = {
                "content": r.content,
                "source_type": r.result_type,
                "drawing_id": r.drawing_id,
                "handle": r.handle or "",
                "layer": r.layer or "",
                "score": r.score * self.FTS_WEIGHT,
                "fts_score": r.score,
                "vector_score": None,
                "metadata": {"file_name": r.file_name},
            }

        def add_vector(v: dict):
            key = f"vec:{v['source_type']}:{v['drawing_id']}:{v['content']}".lower()
            if key in merged:
                merged[key]["vector_score"] = max(
                    merged[key].get("vector_score") or 0, v["score"]
                )
                return
            merged[key] = {
                "content": v["content"],
                "source_type": v["source_type"],
                "drawing_id": v["drawing_id"],
                "handle": v.get("handle", "") or "",
                "layer": v.get("layer", "") or "",
                "score": v["score"] * self.VECTOR_WEIGHT,
                "fts_score": None,
                "vector_score": v["score"],
                "metadata": v.get("metadata", {}),
            }

        def add_structured(r: SearchResult):
            key = f"str:{r.result_type}:{r.drawing_id}:{r.content}".lower()
            if key in merged:
                merged[key]["score"] = max(merged[key]["score"], r.score * self.STRUCTURED_WEIGHT)
                return
            merged[key] = {
                "content": r.content,
                "source_type": r.result_type,
                "drawing_id": r.drawing_id,
                "handle": r.handle or "",
                "layer": r.layer or "",
                "score": r.score * self.STRUCTURED_WEIGHT,
                "fts_score": None,
                "vector_score": None,
                "metadata": {"file_name": r.file_name},
            }

        for r in fts_results:
            add_fts(r)
        for v in vector_results:
            add_vector(v)
        for r in structured_results:
            add_structured(r)

        # 文档正文结果并入（source_type=document，走同一权重与多通道加权）
        def add_document(d: dict):
            content = (d.get("snippet") or "")[:1200]
            if not content:
                return
            key = f"doc:{d.get('file_id','')}:{content}".lower()
            score = float(d.get("score") or 0) * self.FTS_WEIGHT
            if key in merged:
                merged[key]["score"] = max(merged[key]["score"], score)
                return
            merged[key] = {
                "content": content,
                "source_type": "document",
                "drawing_id": d.get("drawing_id") or d.get("file_id") or "",
                "handle": "",
                "layer": "",
                "score": score,
                "fts_score": float(d.get("score") or 0),
                "vector_score": None,
                "metadata": {
                    "file_id": d.get("file_id", ""),
                    "file_name": d.get("file_name") or d.get("title") or "",
                    "doc_source_type": d.get("source_type", ""),
                    "original_path": d.get("original_path", ""),
                    "match_type": "document_fts",
                },
            }

        for d in doc_fts_results:
            add_document(d)

        # If a result matched in multiple channels, boost the score
        for item in merged.values():
            channels = 1
            if item["fts_score"] is not None:
                channels += 1
            if item["vector_score"] is not None:
                channels += 1
            item["score"] = round(item["score"] * (1 + 0.15 * (channels - 1)), 4)

        ranked = sorted(merged.values(), key=lambda x: x["score"], reverse=True)
        logger.info(
            f"混合检索: '{query}' → {len(ranked)} 个唯一结果 "
            f"(fts={len(fts_results)}, vector={len(vector_results)}, "
            f"structured={len(structured_results)}, doc_fts={len(doc_fts_results)})"
        )
        return ranked[:top_k]


def hybrid_search(
    query: str,
    top_k: int = 10,
    vector_index: VectorIndex | None = None,
    project_id: str = "",
) -> list[dict]:
    """Convenience wrapper for HybridSearch.search()."""
    hs = HybridSearch(vector_index=vector_index)
    try:
        return hs.search(query, top_k=top_k, project_id=project_id)
    finally:
        hs.close()
