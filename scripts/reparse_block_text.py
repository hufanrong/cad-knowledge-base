# -*- coding: utf-8 -*-
"""块内文字补解析：修复历史图纸"标题栏/明细表/重量表"等块内文字未入库的问题。

背景
----
2026-11-20 前 dxf_parser 只扫顶层 TEXT/MTEXT，不递归 INSERT 内部。CAXA 及多数
厂家图把标题栏、BOM 明细表、设备重量表做成块引用，导致这些表格式文字对检索库
完全不可见（实测某工艺图库内仅 1 条文字，块内还有 235 条）。

做法
----
只"增量补入"块内文字，不删除、不重建原有实体/文字/语义数据：
  1. 取 parser_version 不含 +bt1 的图纸，按 text_count 升序（最缺的先补）
  2. 定位原件（drawings.file_path → files.archive_path → files.original_path）
  3. .dwg 用 ODA 批量转 DXF（每批 20 张，省掉进程启动开销），.dxf 直接解析
  4. DXFParser 解析后，只取 block_name 非空的文字（即块内文字）
  5. 按已存在的 text_content 去重后，补 entities + texts + texts_fts 行
  6. drawings.text_count 累加、parser_version 标记为 +bt1（保证可重入）

用法:
    python scripts/reparse_block_text.py --dry-run --limit 20
    python scripts/reparse_block_text.py --limit 300 --budget-min 240
    python scripts/reparse_block_text.py --all --budget-min 600

日志：logs/reparse_block_text.log / logs/reparse_block_text_report.json
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text as sql_text

from src.database.connection import get_session, init_database
from src.database.repositories import DrawingRepository
from src.parsers.dxf_parser import DXFParser
from src.utils.logger import setup_logger

from src.core import paths

DB = str(paths.db_path())
ODA = paths.oda_exe() or ""
LOG_DIR = str(paths.logs_dir())
VERSION_TAG = "+bt1"
BATCH = 30
# 按文件名回找原件的扫描根（库内 archive_path 有迁移遗留空缺，实测 193/831 需靠名字找回）
# 默认只扫数据根的 Temp/extracted；本机其它目录用 CADKB_SEARCH_ROOTS 追加（路径分隔符分隔）。
SEARCH_ROOTS = [str(paths.temp_dir() / "extracted")]
for _root in os.environ.get("CADKB_SEARCH_ROOTS", "").split(os.pathsep):
    if _root.strip():
        SEARCH_ROOTS.append(_root.strip())
INDEX_PATH = os.path.join(LOG_DIR, "dwg_name_index.json")

logger = setup_logger("cadkb.reparse_block_text")


def build_name_index(rebuild: bool = False) -> dict[str, str]:
    """建立 文件名(小写) → 路径 的索引，缓存到 logs 下，3 天内复用。"""
    if not rebuild and os.path.exists(INDEX_PATH):
        age = time.time() - os.path.getmtime(INDEX_PATH)
        if age < 3 * 86400:
            try:
                with open(INDEX_PATH, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    idx: dict[str, str] = {}
    t0 = time.time()
    for root in SEARCH_ROOTS:
        if not os.path.isdir(root):
            continue
        for dp, _dn, fn in os.walk(root):
            for f in fn:
                low = f.lower()
                if low.endswith((".dwg", ".dxf")):
                    idx.setdefault(low, os.path.join(dp, f))
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(INDEX_PATH, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"索引写入失败: {e}")
    logger.info(f"文件名索引建立完成: {len(idx)} 个，耗时 {time.time()-t0:.0f}s")
    return idx


def pick_candidates(session, limit: int, only_missing: bool = True,
                    name_index: dict[str, str] | None = None,
                    name_like: str = "", marked_only: bool = False) -> list[dict]:
    """选出待补解析的图纸：优先文字最少的。"""
    cond = "1=1"
    if marked_only:
        cond = "d.parser_version LIKE '%+bt1%'"
    elif only_missing:
        cond = "(d.parser_version IS NULL OR d.parser_version NOT LIKE '%+bt1%')"
    kw = "AND d.file_name LIKE :kw" if name_like else ""
    rows = session.execute(sql_text(f"""
        SELECT d.drawing_id, d.file_name, d.file_path, d.text_count, d.entity_count
        FROM drawings d
        WHERE {cond} {kw}
        ORDER BY d.text_count ASC, d.entity_count DESC
        LIMIT :lim
    """), {"lim": limit, "kw": f"%{name_like}%"}).fetchall()
    out = []
    for did, name, path, tc, ec in rows:
        f = session.execute(sql_text(
            "SELECT archive_path, original_path FROM files WHERE drawing_id=:d LIMIT 1"
        ), {"d": did}).fetchone()
        cand = [path, f[0] if f else None, f[1] if f else None]
        real = next((p for p in cand if p and os.path.exists(str(p))), None)
        if not real and name_index:
            real = name_index.get((name or "").lower())
        out.append(dict(drawing_id=did, name=name, path=real,
                        text_count=tc or 0, entity_count=ec or 0))
    return out


def convert_batch(items: list[dict], workdir: str) -> dict[str, str]:
    """把一批 DWG 转成 DXF，返回 {drawing_id: dxf_path}。DXF 直接返回原路径。"""
    result, dwgs = {}, []
    for it in items:
        p = it["path"]
        if not p:
            continue
        if p.lower().endswith(".dxf"):
            result[it["drawing_id"]] = p
        else:
            dwgs.append(it)
    if not dwgs:
        return result
    ind = os.path.join(workdir, "in")
    outd = os.path.join(workdir, "out")
    for d in (ind, outd):
        os.makedirs(d, exist_ok=True)
        for f in glob.glob(os.path.join(d, "*")):
            try:
                os.remove(f)
            except OSError:
                pass  # ODA 偶尔占用残留文件，忽略即可（文件名带 run 前缀，不会串批）
    run_tag = str(int(time.time() * 1000))[-7:]
    keymap = {}
    for i, it in enumerate(dwgs):
        key = f"r{run_tag}_{i:03d}"
        try:
            shutil.copy(it["path"], os.path.join(ind, key + ".dwg"))
            keymap[key] = it["drawing_id"]
        except Exception as e:
            logger.warning(f"复制失败 {it['name']}: {e}")
    if not keymap:
        return result
    try:
        subprocess.run([ODA, ind, outd, "ACAD2018", "DXF", "0", "1"],
                       capture_output=True, timeout=1800)
    except Exception as e:
        logger.error(f"ODA 批量转换失败: {e}")
        return result
    for key, did in keymap.items():
        p = os.path.join(outd, key + ".dxf")
        if os.path.exists(p):
            result[did] = p
    return result


def run(limit: int, budget_min: float, dry_run: bool, only_missing: bool,
        rebuild_index: bool = False, name_like: str = "",
        redo_marked: bool = False):
    # redo_marked: 只重做已标记 +bt1 的图纸（用于修正早期去重逻辑造成的不完整）
    redo = (not only_missing) or redo_marked
    os.makedirs(LOG_DIR, exist_ok=True)
    init_database()
    session = get_session()
    repo = DrawingRepository(session)
    parser = DXFParser()

    name_index = build_name_index(rebuild=rebuild_index)
    cands = pick_candidates(session, limit, only_missing, name_index, name_like,
                            marked_only=redo_marked)
    logger.info(f"候选图纸 {len(cands)} 张（只处理未加 +bt1 标记的）")
    if not cands:
        logger.info("没有需要补解析的图纸")
        return

    deadline = time.time() + budget_min * 60
    workdir = os.path.join(tempfile.gettempdir(), "reparse_block_text")
    stats = dict(scanned=0, updated=0, added_texts=0, skipped_no_file=0,
                 skipped_no_gain=0, failed=0, elapsed_s=0)
    report = []

    for start in range(0, len(cands), BATCH):
        if time.time() > deadline:
            logger.info("时间预算用尽，剩余留待下次")
            break
        batch = cands[start:start + BATCH]
        pathmap = convert_batch(batch, workdir)
        for it in batch:
            if time.time() > deadline:
                break
            stats["scanned"] += 1
            if not it["path"]:
                stats["skipped_no_file"] += 1
                report.append(dict(name=it["name"], status="no_file"))
                continue
            dxf = pathmap.get(it["drawing_id"])
            if not dxf:
                stats["failed"] += 1
                report.append(dict(name=it["name"], status="convert_failed"))
                continue
            try:
                t0 = time.time()
                res = parser.parse(dxf)
                nested = [t for t in res.texts if t.block_name]
                if dry_run:
                    report.append(dict(name=it["name"], status="dry_run",
                                       db_texts=it["text_count"], nested=len(nested),
                                       parse_s=round(time.time() - t0, 1)))
                    stats["updated"] += 1
                    stats["added_texts"] += len(nested)
                    continue
                if not nested:
                    # 标记已处理，避免每次重复解析
                    session.execute(sql_text(
                        "UPDATE drawings SET parser_version=:v WHERE drawing_id=:d"
                    ), {"v": parser.version, "d": it["drawing_id"]})
                    session.commit()
                    stats["skipped_no_gain"] += 1
                    report.append(dict(name=it["name"], status="no_nested_text"))
                    continue

                if redo:
                    # --all 重跑：先清掉此前由本机制补入的块内文字，避免重复
                    old = session.execute(sql_text(
                        "SELECT text_id, entity_id FROM texts "
                        "WHERE drawing_id=:d AND block_name IS NOT NULL"
                    ), {"d": it["drawing_id"]}).fetchall()
                    for tid, eid in old:
                        session.execute(sql_text("DELETE FROM texts_fts WHERE entity_id=:e"), {"e": eid})
                        session.execute(sql_text("DELETE FROM texts WHERE text_id=:t"), {"t": tid})
                        session.execute(sql_text("DELETE FROM entities WHERE entity_id=:e"), {"e": eid})
                    if old:
                        session.execute(sql_text(
                            "UPDATE drawings SET text_count = MAX(0, COALESCE(text_count,0) - :n) "
                            "WHERE drawing_id=:d"), {"n": len(old), "d": it["drawing_id"]})
                    session.commit()
                    report.append(dict(name=it["name"], status="redo_cleared", removed=len(old)))

                added = 0
                ent_by_id = {e.entity_id: e for e in res.entities if e.block_name}
                for t in nested:
                    ent = ent_by_id.get(t.entity_id)
                    if ent is not None:
                        repo._save_entity(ent, it["drawing_id"])
                    repo._save_text(t, it["drawing_id"])
                    try:
                        session.execute(sql_text(
                            "INSERT INTO texts_fts (text_content, drawing_id, entity_id, layer, layout) "
                            "VALUES (:content, :did, :eid, :layer, :layout)"
                        ), {"content": t.text_content, "did": it["drawing_id"],
                            "eid": t.entity_id, "layer": t.layer, "layout": t.layout})
                    except Exception as e:
                        logger.warning(f"FTS 插入失败 {it['name']}: {e}")
                    added += 1
                session.execute(sql_text("""
                    UPDATE drawings
                    SET text_count = COALESCE(text_count,0) + :n,
                        parser_version = :v,
                        parse_time = :ts
                    WHERE drawing_id = :d
                """), {"n": added, "v": parser.version, "ts": datetime.now(),
                       "d": it["drawing_id"]})
                session.commit()
                stats["updated"] += 1
                stats["added_texts"] += added
                report.append(dict(name=it["name"], status="ok",
                                   db_texts=it["text_count"], added=added,
                                   parse_s=round(time.time() - t0, 1)))
                logger.info(f"[{stats['updated']}] {it['name']}: +{added} 条块内文字"
                            f"（原 {it['text_count']}）")
            except Exception as e:
                session.rollback()
                stats["failed"] += 1
                report.append(dict(name=it["name"], status="error", error=str(e)[:200]))
                logger.warning(f"补解析失败 {it['name']}: {e}")

    stats["elapsed_s"] = round(time.time() - (deadline - budget_min * 60), 1)
    out = dict(time=datetime.now().isoformat(timespec="seconds"), dry_run=dry_run,
               stats=stats, items=report[-400:])
    rp = os.path.join(LOG_DIR, "reparse_block_text_report.json")
    with open(rp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    logger.info(f"本轮完成: {stats}")
    logger.info(f"报告: {rp}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=300, help="本轮最多处理张数")
    ap.add_argument("--budget-min", type=float, default=240, help="时间预算（分钟）")
    ap.add_argument("--dry-run", action="store_true", help="只解析不写库")
    ap.add_argument("--all", action="store_true", help="包含已标记 +bt1 的图纸")
    ap.add_argument("--rebuild-index", action="store_true", help="强制重建文件名索引")
    ap.add_argument("--name-like", default="", help="只处理文件名匹配该子串的图纸")
    ap.add_argument("--redo-marked", action="store_true",
                    help="只重做已标记 +bt1 的图纸（修正早期不完整结果）")
    a = ap.parse_args()
    run(a.limit, a.budget_min, a.dry_run, only_missing=not a.all,
        rebuild_index=a.rebuild_index, name_like=a.name_like,
        redo_marked=a.redo_marked)
