# -*- coding: utf-8 -*-
"""群聊文件批量导入 — 把微信群聊里发送过的工程文件补入知识库。

背景（2026-11-21 拍板「批量导入」）：
  群聊档案库 chat_archive.db 只存了消息与文件名（739 个去重文件名），
  文件本体在微信本机存储 msg\\file\\<YYYY-MM>\\ 下仍然完好。
  本脚本按文件名配对 → SHA256 预查重 → 走与资料入口完全相同的
  import_file 管道解析入库（归档/登记/解析一致）。

用法：
  python scripts/import_chat_files.py --dry-run      # 只配对不导入
  python scripts/import_chat_files.py --limit 50     # 限 50 个
  python scripts/import_chat_files.py                # 全量

日志：<kb>/logs/import_chat_files.log
"""
import argparse
import hashlib
import html
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 与监听器同口径：不写向量（夜间 02:00 重建统一生成）
os.environ.setdefault("CADKB_SKIP_VECTOR_WRITE", "1")

from src.core.config import get_config
from src.file_manager.importer import DOC_EXTENSIONS, import_file
from src.utils.logger import setup_logger

from src.core import paths

logger = setup_logger("cadkb.import_chat_files")

# 群聊档案库与微信文件目录都随部署不同，不写死：
#   CADKB_SITE_CHAT_DB        群聊档案库路径（默认跟随工程根）
#   CADKB_WECHAT_FILE_ROOT    微信接收文件目录（本机路径，必须由使用者指定）
CHAT_DB = paths.default_project_dir() / "02_数据库" / "chat_archive" / "chat_archive.db"
_wechat_root = os.environ.get("CADKB_WECHAT_FILE_ROOT", "").strip()
WECHAT_FILE_ROOT = Path(_wechat_root) if _wechat_root else None

CAD_EXTENSIONS = {".dwg", ".dxf", ".dwt", ".dws"}
ARCHIVE_EXTENSIONS = {".zip", ".rar", ".7z"}
ALLOWED = DOC_EXTENSIONS | CAD_EXTENSIONS | ARCHIVE_EXTENSIONS
BUDGET_SECONDS = float(os.environ.get("CADKB_CHAT_IMPORT_BUDGET", "3600"))

# 类型分组过滤（2026-11-21）：DWG 全量入库写库极慢（单张可达 20~70 分钟），
# 因此分批执行——文档类先跑完，图纸类单独按夜间预算慢慢消化。
GROUPS = {
    "docs": DOC_EXTENSIONS - {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".gif", ".webp"},
    "cad": CAD_EXTENSIONS,
    "archive": ARCHIVE_EXTENSIONS,
}


def norm_name(name: str) -> str:
    """归一化文件名用于配对：HTML 反转义 + 小写。"""
    n = html.unescape(name or "").strip()
    return n.lower()


def load_chat_names() -> list[str]:
    """从群聊档案库取「文件/附件」消息的文件名（去重）。"""
    con = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT DISTINCT attach_name FROM chat_messages "
            "WHERE msg_type IN ('文件','附件') AND attach_name IS NOT NULL AND attach_name != ''"
        ).fetchall()
    finally:
        con.close()
    return [r[0] for r in rows]


def build_wechat_index() -> dict[str, list[Path]]:
    """扫微信本机文件存储，建 文件名(归一化) -> 路径列表 索引。"""
    idx: dict[str, list[Path]] = {}
    if not WECHAT_FILE_ROOT.exists():
        logger.error(f"微信文件存储不存在: {WECHAT_FILE_ROOT}")
        return idx
    for month_dir in WECHAT_FILE_ROOT.iterdir():
        if not month_dir.is_dir():
            continue
        for f in month_dir.rglob("*"):
            if f.is_file() and not f.name.startswith("~$"):
                idx.setdefault(norm_name(f.name), []).append(f)
    return idx


def _pick_best(cands: list[Path]) -> Path:
    """同名多份时取最新修改的那份。"""
    return max(cands, key=lambda p: p.stat().st_mtime)


def sha256_of(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def kb_sha_existing() -> set[str]:
    """知识库已有内容指纹（files.sha256 + drawings.file_hash）。"""
    db = get_config().db_path
    con = sqlite3.connect(str(db))
    try:
        a = {r[0] for r in con.execute("SELECT sha256 FROM files WHERE sha256 IS NOT NULL")}
        b = {r[0] for r in con.execute("SELECT file_hash FROM drawings WHERE file_hash IS NOT NULL")}
    finally:
        con.close()
    return a | b


def rebuild_relations_and_records():
    """整批结束后重建关联 + 刷新导入记录（与监听器同款收尾）。"""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from watch_entry import rebuild_relations, refresh_quarter_record  # noqa: E402

        rebuild_relations()
        refresh_quarter_record()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"收尾（关联/导入记录）失败（不影响导入本身）: {e}")


def extract_archive(p: Path, workroot: Path) -> list[Path]:
    """解压压缩包到临时目录，返回内部文件列表。zip 用内置，rar/7z 看依赖是否可用。"""
    import shutil
    import zipfile

    outdir = workroot / f"{p.stem}_{int(time.time()*1000) % 100000}"
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        if p.suffix.lower() == ".zip":
            with zipfile.ZipFile(p) as zf:
                for m in zf.namelist():
                    if ".." in m or m.startswith("/"):
                        continue  # 防路径穿越
                    zf.extract(m, outdir)
        elif p.suffix.lower() == ".rar":
            import rarfile  # noqa: PLC0415
            with rarfile.RarFile(p) as rf:
                rf.extractall(outdir)
        elif p.suffix.lower() == ".7z":
            import py7zr  # noqa: PLC0415
            with py7zr.SevenZipFile(p) as zf:
                zf.extractall(outdir)
    except ImportError as e:
        logger.warning(f"压缩格式依赖缺失，跳过 {p.name}: {e}")
        return []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"解压失败 {p.name}: {e}")
        return []
    files = [f for f in outdir.rglob("*") if f.is_file() and not f.name.startswith("~$")]
    if not files:
        shutil.rmtree(outdir, ignore_errors=True)
    return files


def main():
    ap = argparse.ArgumentParser(description="群聊文件批量导入知识库")
    ap.add_argument("--dry-run", action="store_true", help="只配对与查重，不导入")
    ap.add_argument("--limit", type=int, default=0, help="最多导入 N 个（0=不限）")
    ap.add_argument("--group", choices=sorted(GROUPS), default="",
                    help="只导入某类：docs 文档 / cad 图纸 / archive 压缩包（默认全部）")
    args = ap.parse_args()

    t0 = time.time()
    names = load_chat_names()
    logger.info(f"群聊文件名（去重）: {len(names)} 个")

    idx = build_wechat_index()
    logger.info(f"微信存储索引: {sum(len(v) for v in idx.values())} 个文件")

    # 配对
    want = GROUPS.get(args.group) if args.group else None
    unmatched, wrong_type, matched = [], [], []
    for raw in names:
        cands = idx.get(norm_name(raw), [])
        if not cands:
            unmatched.append(raw)
            continue
        p = _pick_best(cands)
        if p.suffix.lower() not in ALLOWED:
            wrong_type.append((raw, p))
            continue
        if want and p.suffix.lower() not in want:
            continue  # 不属于本次分组，留给对应批次
        matched.append((raw, p))
    logger.info(f"配对成功: {len(matched)}；微信存储找不到: {len(unmatched)}；"
                f"类型不支持跳过: {len(wrong_type)}")

    # SHA256 预查重
    kb_hashes = kb_sha_existing()
    batch_seen: set[str] = set()
    dup_in_kb, dup_in_batch, todo = 0, 0, []
    for raw, p in matched:
        try:
            h = sha256_of(p)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"哈希失败 {p.name}: {e}")
            continue
        if h in kb_hashes:
            dup_in_kb += 1
            continue
        if h in batch_seen:
            dup_in_batch += 1
            continue
        batch_seen.add(h)
        todo.append((raw, p))
    logger.info(f"查重后待导入: {len(todo)}（知识库已有同内容 {dup_in_kb}，"
                f"批内重复 {dup_in_batch}）")

    if args.dry_run:
        for raw, p in todo[:30]:
            print(f"  [DRY] {p.name}  <- {p.parent.name}")
        logger.info("dry-run 结束，未导入")
        return

    ok = dup = fail = 0
    workroot = Path(get_config().kb_root) / "Temp" / "chat_import"
    for i, (raw, p) in enumerate(todo, 1):
        if args.limit and ok >= args.limit:
            logger.info(f"达到 --limit {args.limit}，停止")
            break
        if time.time() - t0 > BUDGET_SECONDS:
            logger.warning(f"达到预算 {BUDGET_SECONDS/60:.0f} 分钟，停止；"
                           f"剩余 {len(todo)-i+1} 个下次重跑本脚本续接")
            break
        try:
            if p.suffix.lower() in ARCHIVE_EXTENSIONS:
                # 压缩包：解压后逐个走 import_file（import_file 本身不认压缩包）
                inner = extract_archive(p, workroot)
                logger.info(f"[{i}/{len(todo)}] 解压 {p.name} -> {len(inner)} 个文件")
                sub_ok = 0
                for f in inner:
                    if f.suffix.lower() not in (DOC_EXTENSIONS | CAD_EXTENSIONS):
                        continue
                    try:
                        r2 = import_file(f)
                        if r2.get("status") in ("success", "ok", "updated"):
                            sub_ok += 1
                            ok += 1
                        elif r2.get("status") == "duplicate":
                            dup += 1
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"  包内文件失败 {f.name}: {e}")
                if sub_ok:
                    logger.info(f"[{i}/{len(todo)}] 压缩包完成: {p.name} 内导入 {sub_ok} 个")
                continue
            r = import_file(p)
            st = r.get("status")
            if st in ("success", "ok", "updated"):
                ok += 1
            elif st == "duplicate":
                dup += 1
            else:
                fail += 1
            logger.info(f"[{i}/{len(todo)}] {st}: {p.name} :: {r.get('message', '')[:80]}")
        except Exception as e:  # noqa: BLE001
            fail += 1
            logger.error(f"[{i}/{len(todo)}] 异常 {p.name}: {e}")

    logger.info(f"===== 完成：成功 {ok} / 管道判重 {dup} / 失败 {fail}，"
                f"耗时 {(time.time()-t0)/60:.1f} 分钟 =====")
    if ok:
        rebuild_relations_and_records()


if __name__ == "__main__":
    main()
