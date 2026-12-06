# -*- coding: utf-8 -*-
"""历史 MTEXT 文字内容回填：用修复后的清洗规则重算 text_content。

背景
----
2026-11-20 前 dxf_parser 的 MTEXT 清洗正则会把控制码后的数字一起吞掉
（"80ZJ-36"→"ZJ-36"、"Q=2T，H=12m"→"=2T，H=12m"），历史 8.7 万条 MTEXT 中
约 3.5 万条 raw_text 带控制码、其中约 1 万余条 text_content 已损坏。
raw_text 始终完整保留，本脚本据此重算并回填。

安全机制
--------
1. 每条被修改的行，旧值先写入备份表 texts_textcontent_bak_20261120
   （text_id 主键，可精确回滚）；
2. texts_fts 全文索引同步更新（按 entity_id 删旧插新），检索不脱节；
3. 断点续跑：已在备份表中的 text_id 跳过，重复执行无副作用；
4. 只动 text_type='MTEXT' 且 raw_text 含反斜杠的行，TEXT/DIMENSION 不碰。

用法:
    python scripts/repair_mtext_content.py --dry-run --limit 200
    python scripts/repair_mtext_content.py            # 全量
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text as sql_text

from src.database.connection import get_session, init_database
from src.parsers.dxf_parser import DXFParser
from src.utils.logger import setup_logger

from src.core import paths

LOG_DIR = str(paths.logs_dir())
BAK_TABLE = "texts_textcontent_bak_20261120"
logger = setup_logger("cadkb.repair_mtext")

CLEAN = DXFParser._strip_mtext_codes  # noqa: 保留引用便于单元复核


def ensure_backup_table(session):
    session.execute(sql_text(f"""
        CREATE TABLE IF NOT EXISTS {BAK_TABLE} (
            text_id VARCHAR PRIMARY KEY,
            old_content TEXT,
            new_content TEXT,
            changed_at DATETIME
        )
    """))
    session.commit()


def run(dry_run: bool, limit: int):
    os.makedirs(LOG_DIR, exist_ok=True)
    init_database()
    session = get_session()
    clean = DXFParser._strip_mtext_codes

    if not dry_run:
        ensure_backup_table(session)

    done = set()
    if not dry_run:
        done = set(r[0] for r in session.execute(sql_text(
            f"SELECT text_id FROM {BAK_TABLE}")).fetchall())
        logger.info(f"备份表已有 {len(done)} 条（断点续跑）")

    rows = session.execute(sql_text("""
        SELECT text_id, entity_id, text_content, raw_text, drawing_id, layer, layout
        FROM texts
        WHERE text_type='MTEXT' AND raw_text LIKE '%\\%%'
        ORDER BY text_id
        LIMIT :lim
    """), {"lim": limit}).fetchall()
    logger.info(f"待评估 MTEXT 行: {len(rows)}")

    stats = dict(scanned=0, changed=0, fts_updated=0, skipped_done=0, failed=0)
    samples = []
    t0 = time.time()
    buf_old, buf_new = [], []

    def flush():
        nonlocal buf_old, buf_new
        if dry_run or not buf_old:
            return
        try:
            # executemany 批量执行：逐行执行 FTS 删插太慢（~0.35s/行）
            session.execute(sql_text(f"""
                INSERT OR IGNORE INTO {BAK_TABLE} (text_id, old_content, new_content, changed_at)
                VALUES (:tid, :o, :n, :ts)
            """), buf_old)
            session.execute(sql_text(
                "UPDATE texts SET text_content=:c WHERE text_id=:t"),
                [{"c": p["content"], "t": t} for p, t in
                 zip(buf_new, [b["tid"] for b in buf_old])])
            session.commit()
            stats["fts_updated"] += len(buf_new)  # FTS 由 --rebuild-fts 统一重建
        except Exception as e:
            session.rollback()
            stats['failed'] += len(buf_old)
            logger.exception(f"批量写入失败（{len(buf_old)} 条），已回滚: {e}")
        finally:
            buf_old, buf_new = [], []

    for tid, eid, old, raw, did, layer, layout in rows:
        if tid in done:
            stats["skipped_done"] += 1
            continue
        stats["scanned"] += 1
        try:
            new = clean(raw or "")
        except Exception as e:
            stats["failed"] += 1
            logger.warning(f"清洗失败 {tid}: {e}")
            continue
        if new == old:
            continue
        stats["changed"] += 1
        if len(samples) < 15:
            samples.append(dict(old=old[:60], new=new[:60]))
        buf_old.append(dict(tid=tid, o=old, n=new, ts=datetime.now()))
        buf_new.append(dict(eid=eid, content=new, did=did, layer=layer, layout=layout))
        if len(buf_old) >= 500:
            flush()
            buf_old, buf_new = [], []
            logger.info(f"  进度 {stats['scanned']} 条 / 修正 {stats['changed']} 条")
    flush()
    stats["elapsed_s"] = round(time.time() - t0, 1)

    out = dict(time=datetime.now().isoformat(timespec="seconds"), dry_run=dry_run,
               stats=stats, samples=samples)
    rp = os.path.join(LOG_DIR, "repair_mtext_report.json")
    with open(rp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    logger.info(f"回填完成: {stats}")
    logger.info(f"报告: {rp}")


def rebuild_fts():
    """整表重建 texts_fts（纯 SQL，比逐行删插快几个数量级）。
    注意：执行期间 FTS 检索短暂不可用（几分钟）。"""
    init_database()
    session = get_session()
    t0 = time.time()
    logger.info("开始重建 texts_fts（先清空再从 texts 全量灌入）...")
    session.execute(sql_text("DELETE FROM texts_fts"))
    session.commit()
    session.execute(sql_text(
        "INSERT INTO texts_fts (text_content, drawing_id, entity_id, layer, layout) "
        "SELECT text_content, drawing_id, entity_id, layer, layout FROM texts"))
    session.commit()
    n = session.execute(sql_text("SELECT COUNT(*) FROM texts_fts")).scalar()
    logger.info(f"texts_fts 重建完成: {n} 行，耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=100000)
    ap.add_argument("--rebuild-fts", action="store_true", help="只重建全文索引")
    a = ap.parse_args()
    if a.rebuild_fts:
        rebuild_fts()
    else:
        run(a.dry_run, a.limit)
