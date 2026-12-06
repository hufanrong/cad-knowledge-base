# -*- coding: utf-8 -*-
"""资料库入口监听器 — 监控桌面「资料库入口」目录，自动导入新文件到知识库。

流程：
  1. 监测到新文件（写入稳定后）→ 调用 import_file 解析入库（去重/归档/向量化/项目推断自动完成）
  2. 导入成功 → 原文件移入 入口/_已处理/<日期>/
  3. 导入失败 → 原文件移入 入口/_失败/<日期>/（保留现场，日志记录原因）
  4. 每批处理完毕 → 重建 belongs_to_subsystem 关联（与既有图纸建立联系）

用法：
  python scripts/watch_entry.py                 # 前台运行
  pythonw scripts/watch_entry.py                # 后台运行（无窗口）

日志：<kb>/Temp/watch_entry.log
"""
import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 2026-11-13（方案 B）：监听器只负责"解析入库"，不写向量。
#   原先每导一个文件都会打开 chroma 并映射整份 HNSW 索引（约 1.4GB），
#   监听器连跑两天累积到 10GB 级内存，并把 8100 检索卡在 chroma 写锁上。
#   向量改由夜间计划任务 WB_RebuildVector 统一重建；
#   代价：新导入文件当天只有 FTS 关键词检索，重建后才有语义召回。
os.environ.setdefault("CADKB_SKIP_VECTOR_WRITE", "1")

from src.core.config import get_config
from src.file_manager.importer import import_file, DOC_EXTENSIONS
from src.utils.logger import setup_logger

logger = setup_logger("cadkb.watch_entry")


def _already_running() -> int | None:
    """单实例检查（2026-11-13）：返回已在运行的 watch_entry 进程 PID（不含自己）。

    背景：监听器有两条启动通道——注册表 Run 开机自启（pythonw）与
    MASTER/restart_services_hidden.py 每次重启服务时拉起（python.exe）。
    两者互不知情，且 pid 文件在由 Run 通道启动时不更新，
    于是每重启一次服务就叠加一个实例，各自泄漏十 GB 级内存。
    这里改为按进程命令行判定，任何通道启动的实例都能被识别。
    """
    try:
        import psutil
    except Exception:  # psutil 缺失时不做拦截（宁可重复也不阻断导入）
        return None
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            info = proc.info
            if info["pid"] == me:
                continue
            cmdline = info.get("cmdline") or []
            joined = " ".join(cmdline).replace("/", "\\").lower()
            if "watch_entry.py" not in joined:
                continue
            if "python" not in (info.get("name") or "").lower():
                continue
            return info["pid"]
        except Exception:  # noqa: BLE001  进程已退出/无权限
            continue
    return None

CAD_EXTENSIONS = {".dwg", ".dxf", ".dwt", ".dws"}
IMPORTABLE = CAD_EXTENSIONS | DOC_EXTENSIONS

# 入口扫描跳过列表（2026-11-02 调整：移除 .txt——入口直接放置的 txt 视为资料导入，
# 如微信群聊天记录导出；zip 解压内的 txt 仍跳过，见 SKIP_EXTENSIONS_ZIP）
SKIP_EXTENSIONS = {
    ".mc", ".mct", ".cpp", ".h", ".hpp", ".c", ".cc", ".cs",
    ".py", ".js", ".ts", ".java", ".asm", ".s", ".lsp", ".scr",
    ".log", ".ini", ".cfg", ".json", ".xml",
    ".bak", ".dwl", ".dwl2",
    # 2026-11-13 新增：组态/三维/可执行等工程附属文件——不是可入库文档。
    #   .gra/.hmi/.prj 是 DEH/PLC/上位机工程组态数据（DCS 工程师用来下装，非资料）；
    #   此前未列入跳过表，监听器把它们当文档送解析 → 全部失败 →
    #   108 个 .gra 被搬进「回收中转站\失败\」（2026-11-13 事故）。
    #   原则：不认识的文件留在原地不动，绝不搬走。
    ".gra", ".hmi", ".prj", ".scd",
    ".sldprt", ".sldasm", ".slddrw", ".step", ".stp", ".igs", ".iges",
    ".exe", ".dll", ".sys", ".db", ".pickle", ".pdb",
    ".7z",
    # 2026-11-25 新增：微信导出的 .hevc 视频（占 475 个）解析器不支持，
    # 此前逐个失败搬进「失败区」。视频暂不入库，原样留存。
    ".hevc", ".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv",
}

# zip 解压跳过列表（= 入口黑名单 + .txt：防压缩包内大量文本/源码文件拖垮队列）
SKIP_EXTENSIONS_ZIP = SKIP_EXTENSIONS | {".txt"}

# 监听入口目录：可用环境变量 CADKB_ENTRY_DIR 覆盖（每工程独立入口），默认桌面共享入口
ENTRY = Path(os.environ.get("CADKB_ENTRY_DIR", r"D:\Users\hufanrong\Desktop\资料库入口"))

# 2026-08-31 新增：导入后原始文件直接送入回收中转站（老板定案——原件不再保留，
# 只保留 cadkb.db 中的解析产物 + 导入记录表）
#   CADKB_RECYCLE_ORIGINAL=0 可退回旧行为（移入 入口/_已处理、_失败）
RECYCLE_ORIGINAL = os.environ.get("CADKB_RECYCLE_ORIGINAL", "1") != "0"
RECYCLE_DIR = Path(
    os.environ.get(
        "CADKB_RECYCLE_DIR",
        r"D:\Users\hufanrong\Desktop\回收中转站",
    )
)

# 子目录隔离：这些目录不参与扫描
# （2026-08-31 新增 _导入记录：季度导入记录表常住入口，不允许被当文件导入/归档）
# （2026-11-02 新增 _微信群聊导出：群聊归档成果库，只读留存，禁止当待导入文件搬走）
SKIP_DIRS = {"_已处理", "_失败", "_待处理", "_导入记录", "_微信群聊导出", "_不需入库"}
# 2026-11-25：新增 `_不需入库`——老板定案的"跳过类型文件集中存放区"
#   （.mc/.mct/.cpp/.gra/.dwl 等 DEH 组态源码，无解析价值但不删除，原位留存）。

# 导入记录表（2026-08-31 新增，老板定案）：
#   按季度一个文件，常住入口目录 _导入记录/ 下，不中转、不删除。
#   记录字段：文件名称 / 类型 / 导入结果 / 大小 / 导入时间 / 来源路径
RECORD_DIR_NAME = "_导入记录"
RECORD_FILE_PREFIX = "资料库导入记录"

# 文件稳定判定：连续两次扫描 size/mtime 一致才算写完
STABLE_SECONDS = 3.0
STABLE_CHECKS = 2
# 快路径（2026-11-25）：mtime 距今超过该秒数，说明文件早已写完，直接判稳定，
# 免掉固定 2×STABLE_SECONDS（6 秒/文件）的空等。批量投放上万文件时提速约 6 倍。
STABLE_GRACE_SECONDS = 60.0

# 处理超时（单文件，CAD 走 ODA 可能较慢）
PROCESS_TIMEOUT = 600

# 重复即跳过开关（2026-08-29 新增）：
#   CADKB_SKIP_DUPLICATE=1（默认）: import 前按 SHA256 预查重，命中知识库已有内容直接归档，
#     跳过解析/向量化（文档类重复原逻辑仍会重新解析，本开关可大幅提速全量导入）
#   CADKB_SKIP_DUPLICATE=0: 关闭预查重，走原有流程
SKIP_DUPLICATE = os.environ.get("CADKB_SKIP_DUPLICATE", "1") != "0"


def _precheck_duplicate(p: Path) -> dict | None:
    """只读预查重：按 SHA256 查知识库 files/drawings 表，命中返回重复信息，否则 None。

    失败不阻塞（返回 None 走正常导入）。无副作用（不登记来源、不复制归档）。
    """
    import hashlib
    import sqlite3

    try:
        from src.core.config import get_config

        h = hashlib.sha256(p.read_bytes()).hexdigest()
        con = sqlite3.connect(get_config().db_path)
        try:
            row = con.execute(
                "SELECT file_id, original_name FROM files WHERE sha256 = ?", (h,)
            ).fetchone()
            if row:
                return {"status": "duplicate", "file_id": row[0], "file_name": row[1]}
            row = con.execute(
                "SELECT drawing_id, file_name FROM drawings WHERE file_hash = ?", (h,)
            ).fetchone()
            if row:
                return {"status": "duplicate", "file_id": row[0], "file_name": row[1]}
        finally:
            con.close()
    except Exception as e:
        logger.warning(f"预查重失败（继续正常导入）: {p.name}: {e}")
    return None


LONG_PATH_THRESHOLD = 240  # Windows 普通文件 API 在 ≥260 字符时失败，取 240 留余量


def _needs_staging(p: Path) -> bool:
    """是否需要暂存副本（2026-11-25：超长路径必须先落到短路径才能被解析器读取）。"""
    if os.name != "nt":
        return False
    s = str(p)
    if s.startswith("\\\\?\\"):
        return False
    try:
        return len(os.path.abspath(s)) >= LONG_PATH_THRESHOLD
    except Exception:  # noqa: BLE001
        return False


def _staged_copy(p: Path) -> Path:
    """把超长路径文件复制到短路径临时目录，供解析器按扩展名正常读取。

    2026-11-25：必须保留原始文件名——解析器以 path.name 作为 original_name 入库，
    用随机名会污染知识库（实测一度入库为 1795607869467_ab14330e.pdf）。
    做法：Temp\\cadkb_longpath\\<随机子目录>\\<原名>，子目录隔离同名冲突。
    """
    tmp_root = Path(tempfile.gettempdir()) / "cadkb_longpath" / uuid.uuid4().hex[:8]
    tmp_root.mkdir(parents=True, exist_ok=True)
    dst = tmp_root / p.name
    shutil.copy2(_win_long(p), str(dst))
    return dst


def _iter_entry_files():
    r"""枚举入口全部文件（2026-11-25：支持 Windows 超长路径）。

    坑：Path.rglob 能枚举到 ≥260 字符的深路径，但 is_file() 恒返回 False，
    这些文件被当作"不是文件"静默跳过——入口里 46 份嵌套极深的 xls 因此
    永远入不了队（监听器每轮空转、CPU 有占用但零产出）。
    改用 os.walk 沿 \\\?\\ 前缀根遍历，文件名天然可信（无需再 is_file 判定），
    再把路径还原为普通绝对路径交给后续逻辑。
    """
    root = os.path.abspath(str(ENTRY))
    walk_root = root
    if os.name == "nt" and not root.startswith("\\\\?\\"):
        walk_root = ("\\\\?\\UNC\\" + root[2:]) if root.startswith("\\\\") else "\\\\?\\" + root
    for dirpath, _dirnames, filenames in os.walk(walk_root):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            if full.startswith("\\\\?\\UNC\\"):
                full = "\\\\" + full[8:]
            elif full.startswith("\\\\?\\"):
                full = full[4:]
            yield Path(full)


def wait_stable(p: Path, timeout: float = 30.0) -> bool:
    """等待文件写入完成（拷贝中的文件 size 会变化）。

    2026-11-25 快路径：mtime 距今已超过 STABLE_GRACE_SECONDS 的文件必然早已写完，
    直接判稳定，不再空等 2×STABLE_SECONDS；只有"刚写入"的文件才走原逐次比对。
    """
    try:
        st0 = os.stat(_win_long(p))
        if time.time() - st0.st_mtime > STABLE_GRACE_SECONDS:
            return True
    except FileNotFoundError:
        return False
    except OSError:
        pass  # 特殊路径取不到 stat 时退回原逻辑

    t0 = time.time()
    last = None
    stable = 0
    while time.time() - t0 < timeout:
        try:
            st = os.stat(_win_long(p))
            sig = (st.st_size, st.st_mtime_ns)
            if sig == last:
                stable += 1
                if stable >= STABLE_CHECKS:
                    time.sleep(0.2)
                    return True
            else:
                stable = 0
            last = sig
        except FileNotFoundError:
            return False
        time.sleep(STABLE_SECONDS)
    return False


def _fix_recorded_source(result, origin: Path) -> None:
    """把库里登记的来源路径改回入口真实路径（2026-11-25）。

    长路径文件是从 Temp 短路径副本解析的，解析器会把 original_path 记成副本路径，
    归档后副本删除 → 库中来源路径成为无效路径，季度记录表的"来源路径"也随之错乱。
    """
    if not isinstance(result, dict):
        return
    fid = result.get("file_id")
    if not fid:
        return
    try:
        import sqlite3

        con = sqlite3.connect(get_config().db_path, timeout=20)
        con.execute("update files set original_path=? where file_id=?", (str(origin), fid))
        con.commit()
        con.close()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"回填来源路径失败 {origin.name}: {e}")


def process_file(p: Path, done_dir: Path, failed_dir: Path) -> dict:
    """处理单个文件（2026-11-25：超长路径先暂存到短路径再解析，原件照常归档）。"""
    if not _needs_staging(p):
        return _process_file(p, p, done_dir, failed_dir)
    try:
        staged = _staged_copy(p)
    except Exception as e:  # noqa: BLE001
        logger.error(f"长路径暂存失败 {p.name}: {e}")
        return {"status": "error", "message": f"长路径暂存失败: {e}"}
    try:
        result = _process_file(p, staged, done_dir, failed_dir)
    finally:
        with contextlib.suppress(Exception):
            staged.unlink()
        with contextlib.suppress(Exception):
            staged.parent.rmdir()
    _fix_recorded_source(result, p)
    return result


def _process_file(origin: Path, p: Path, done_dir: Path, failed_dir: Path) -> dict:
    """origin=入口原件（归档用），p=实际解析路径（可能是短路径暂存副本）。

    zip 先解压再递归导入；其余走 import_file。返回 {status, message, ...}。
    """
    p = p.resolve()
    name = origin.name

    # 压缩包：解压到知识库 Temp 并递归导入内部文件
    if p.suffix.lower() == ".zip":
        result = extract_and_import(p, failed_dir)
        # 压缩包本体无论成功/失败都归入已处理（内部文件已逐一遍历导入）
        _move_file(origin, done_dir)
        return result

    # 重复即跳过：命中知识库已有内容直接归档，不解析（2026-08-29）
    if SKIP_DUPLICATE:
        dup = _precheck_duplicate(p)
        if dup:
            logger.info(f"{name} -> duplicate(预查重跳过): 与知识库 {dup['file_name']} 同内容，直接归档")
            _move_file(origin, done_dir)
            return dup

    try:
        result = import_file(p)
    except Exception as e:
        logger.error(f"导入异常 {name}: {e}")
        return {"status": "error", "message": str(e)}

    status = result.get("status") if isinstance(result, dict) else "ok"

    if status in ("success", "ok", "duplicate", "failed"):
        # 已解析成功的（含 duplicate 复用）→ 已处理；failed 也归入已处理但记录原因
        target_dir = done_dir
        note = result.get("message", "") if status in ("duplicate", "failed") else ""
        if note:
            logger.info(f"{name} -> {status}: {note}")
        _move_file(origin, target_dir)
        return result

    # error / 不支持的类型 → 失败区
    msg = result.get("message", str(result)) if isinstance(result, dict) else str(result)
    logger.warning(f"{name} -> {status}: {msg}")
    _move_file(origin, failed_dir)
    return result


def _fix_zip_name(info) -> str:
    """修复 zip 中文文件名乱码：未声明 UTF-8(flag 0x800) 时按 GBK 解码。

    Windows 下用第三方工具打包的中文 zip 常为 GBK 编码，zipfile 默认按 cp437
    解码导致乱码。此函数返回修正后的成员名。
    """
    name = info.filename
    if info.flag_bits & 0x800:  # UTF-8 标志已设，无需修复
        return name
    if all(ord(c) < 128 for c in name):  # 纯 ASCII 无需修复
        return name
    try:
        fixed = name.encode("cp437").decode("gbk")
        return fixed
    except Exception:
        return name


def extract_and_import(zip_path: Path, failed_dir: Path, depth: int = 0) -> dict:
    """解压 zip 到知识库 Temp/extracted/ 并递归导入内部文件。

    防重复：解压目录按 zip 内容哈希命名，已解压过则直接复用导入结果；
    且 zip 本体处理后即归档，不会重复触发。
    """
    import hashlib
    import zipfile

    if depth > 4:
        return {"status": "failed", "message": f"嵌套过深(>{depth}层)，跳过: {zip_path.name}"}

    try:
        from src.core.config import get_config

        tmp_root = get_config().temp_dir / "extracted"
        tmp_root.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()[:16]
        target = tmp_root / digest

        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            try:
                with zipfile.ZipFile(zip_path) as zf:
                    for info in zf.infolist():
                        member = info.filename
                        m = Path(member)
                        # 防路径穿越：拒绝绝对路径与 .. 段
                        if m.is_absolute() or ".." in m.parts:
                            logger.warning(f"跳过危险路径成员: {member} ({zip_path.name})")
                            continue
                        try:
                            # 中文文件名修复：zip 未声明 UTF-8 时按 GBK 重命名（Windows 常见）
                            name = _fix_zip_name(info)
                            zf.extract(info, target)
                            if name != info.filename:
                                src = target / member
                                dst = target / name
                                if src.exists() and src != dst:
                                    dst.parent.mkdir(parents=True, exist_ok=True)
                                    shutil.move(str(src), str(dst))
                        except Exception as e:
                            logger.warning(f"解压成员失败 {member}: {e}")
                logger.info(f"已解压: {zip_path.name} -> {digest}")
            except Exception as e:
                logger.error(f"解压失败: {zip_path.name} - {e}")
                return {"status": "failed", "message": f"解压失败: {e}"}
    except Exception as e:
        return {"status": "failed", "message": f"解压准备失败: {e}"}

    # 递归导入解压出的文件
    results = []
    for f in sorted(target.rglob("*")):
        if not f.is_file() or f.name.startswith("~$"):
            continue
        if f.suffix.lower() in SKIP_EXTENSIONS_ZIP:
            continue
        try:
            if f.suffix.lower() == ".zip":
                r = extract_and_import(f, failed_dir, depth + 1)
            elif SKIP_DUPLICATE and _precheck_duplicate(f):
                r = {"status": "duplicate", "message": "预查重跳过"}
                logger.info(f"{f.name} -> duplicate(预查重跳过): 已存在于知识库，跳过解析")
            else:
                r = import_file(f)
            results.append(r)
        except Exception as e:
            logger.error(f"导入异常 {f.name}: {e}")
            results.append({"status": "error", "message": str(e)})

    ok = sum(1 for r in results if isinstance(r, dict) and r.get("status") in ("success", "ok", "duplicate"))
    logger.info(f"压缩包导入汇总: {zip_path.name} -> 成功 {ok}/{len(results)}")
    return {
        "status": "success" if ok or not results else "failed",
        "file_count": len(results),
        "ok": ok,
        "message": f"解压并导入 {ok}/{len(results)} 个文件",
    }


_MOVE_FAILED: set = set()  # 移动失败过的文件（沙箱拦截等），不再重试，避免每轮重复报错


def _win_long(path) -> str:
    r"""Windows 长路径支持（2026-11-23）。

    入口里存在嵌套极深的完工资料目录（实测最深路径 259 字符），
    shutil.move / mkdir 在超过 MAX_PATH 时抛 WinError 3（系统找不到指定的路径），
    导致文件判重后无法归档、每轮被重复扫描。这里给绝对路径加 \\?\ 前缀绕过限制。
    """
    p = str(path)
    if os.name != "nt":
        return p
    if p.startswith("\\\\?\\"):
        return p
    ap = os.path.abspath(p)
    if len(ap) < 240:
        return ap
    if ap.startswith("\\\\"):
        return "\\\\?\\UNC\\" + ap[2:]
    return "\\\\?\\" + ap


def _move_file(p: Path, target_dir: Path):
    """移入目标目录，**保留文件在入口内的相对目录结构**（避免同名冲突，便于事后核对）。

    2026-08-31：移动失败（如沙箱拦截移动操作）只记录一次，不阻塞、不重试，
    文件留在原位，由人工统一处理；导入结果不受影响（内容已入库）。
    """
    key = str(p)
    if key in _MOVE_FAILED:
        return
    try:
        rel = p.relative_to(ENTRY)
    except ValueError:
        rel = Path(p.name)
    dest = target_dir / rel
    if len(str(dest)) >= 240:
        # 目标路径同样超长：退化为按文件名平铺，避免再次触发 MAX_PATH
        dest = target_dir / p.name
    if dest.exists():
        dest = dest.parent / f"{p.stem}_{int(time.time())}{p.suffix}"
    try:
        os.makedirs(_win_long(dest.parent), exist_ok=True)
        shutil.move(_win_long(p), _win_long(dest))
        try:
            shown = dest.relative_to(ENTRY)
        except ValueError:
            shown = dest
        logger.info(f"已归档: {p.name} -> {shown}")
    except Exception as e:
        _MOVE_FAILED.add(key)
        logger.error(f"归档失败(不再重试，文件留原位) {p.name}: {e}")


def refresh_quarter_record():
    """刷新季度导入记录表（全量从库查询本季度导入记录，写入 入口/_导入记录/）。

    一个季度一个文件（如 资料库导入记录_2026Q3.xlsx），常住入口目录，不中转不删除。
    字段：文件名称 / 类型 / 导入结果 / 大小 / 导入时间 / 来源路径。
    幂等：每次整表重写（数据来自 cadkb.db，保证准确无重复）。
    """
    try:
        from datetime import datetime

        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        now = datetime.now()
        q = (now.month - 1) // 3 + 1
        fname = f"{RECORD_FILE_PREFIX}_{now.year}Q{q}.xlsx"
        fpath = ENTRY / RECORD_DIR_NAME / fname
        fpath.parent.mkdir(parents=True, exist_ok=True)

        import sqlite3

        con = sqlite3.connect(get_config().db_path)
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        qs = f"{now.year}-{q * 3 - 2:02d}-01"  # 本季度首日
        rows = list(
            con.execute(
                "select original_name, file_type, file_size, parse_status, "
                "import_time, original_path from files where import_time >= ? "
                "order by import_time desc",
                (qs,),
            )
        )
        con.close()

        headers = ["序号", "文件名称", "类型", "导入结果", "大小(字节)", "导入时间", "来源路径"]
        if fpath.exists():
            wb = load_workbook(fpath)
            ws = wb.active
            ws.delete_rows(2, ws.max_row - 1)  # 保留表头，整表重写
        else:
            wb = Workbook()
            ws = wb.active
            ws.title = "导入记录"
            ws.append(headers)
            head_fill = PatternFill("solid", fgColor="305496")
            for i in range(1, len(headers) + 1):
                c = ws.cell(row=1, column=i)
                c.font = Font(bold=True, color="FFFFFF", size=11)
                c.fill = head_fill
                c.alignment = Alignment(horizontal="center", vertical="center")
            ws.freeze_panes = "A2"
            for i, w in enumerate([6, 52, 10, 12, 14, 20, 70], start=1):
                ws.column_dimensions[get_column_letter(i)].width = w

        STATUS_CN = {
            "success": "成功", "completed": "成功", "ok": "成功",
            "pending": "待处理", "duplicate": "重复跳过",
            "failed": "失败", "error": "失败", "unsupported": "不支持",
        }
        for i, (name, ft, sz, ps, it, path) in enumerate(rows, 1):
            ws.append(
                [
                    i, name or "", (ft or "").upper(),
                    STATUS_CN.get((ps or "").lower(), ps or ""),
                    sz or 0, (it or "")[:19], path or "",
                ]
            )
        wb.save(fpath)
        logger.info(f"季度导入记录已刷新: {fpath.name}（{len(rows)} 条）")
    except Exception as e:
        logger.warning(f"季度导入记录刷新失败（不影响导入）: {e}")


def rebuild_relations():
    """重建 belongs_to_subsystem 关联（幂等，与新图建立联系）。"""
    try:
        import contextlib
        import io

        from scripts.build_file_relations import main as br_main

        sys.argv = ["build_file_relations", "--yes"]
        # 2026-11-13：build_file_relations 内部有进度条 print（含 '▒' 等框线字符），
        # 在 GBK 控制台/pythonw 下抛 UnicodeEncodeError 导致整个重建中途失败、
        # 白跑一遍还占着 cadkb.db 写锁。这里把它的输出接到内存缓冲，不写控制台。
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            br_main()
        logger.info("belongs_to_subsystem 关联已重建")
    except Exception as e:
        logger.warning(f"关系重建失败（不影响导入）: {e}")


def scan_once() -> int:
    """扫描入口，处理所有待导入文件。返回处理数量。"""
    if not ENTRY.is_dir():
        return 0
    date_str = datetime.now().strftime("%Y%m%d")
    if RECYCLE_ORIGINAL:
        # 原件不再保留：导入后直接送入回收中转站，按 日期/结果 分目录
        base = RECYCLE_DIR / datetime.now().strftime("%Y-%m-%d")
        done_dir = base / "已导入"
        failed_dir = base / "失败"
    else:
        done_dir = ENTRY / "_已处理" / date_str
        failed_dir = ENTRY / "_失败" / date_str

    files = []
    for f in _iter_entry_files():
        if f.name.startswith("~$"):
            continue
        if f.suffix.lower() in SKIP_EXTENSIONS:
            continue
        try:
            rel_parts = f.relative_to(ENTRY).parts[:-1]
        except ValueError:
            rel_parts = f.parts[:-1]
        if any(seg in SKIP_DIRS for seg in rel_parts):
            continue
        files.append(f)
    files.sort(key=lambda f: (f.suffix.lower() in CAD_EXTENSIONS, str(f)))  # 文档优先，CAD 后处理

    n = 0
    for f in files:
        # 跳过正处于写入中的文件
        if not wait_stable(f):
            logger.warning(f"文件持续写入中，跳过本轮: {f.name}")
            continue
        logger.info(f"开始导入: {f.name}")
        r = process_file(f, done_dir, failed_dir)
        n += 1
    # 2026-11-13：关系重建从"每 10 个文件一次"改为"整批结束后一次"。
    #   原逻辑每 10 个文件就全量重建关系表（本库 220 万条），单次耗时数分钟且
    #   全程持有 cadkb.db 写锁 → 8100 的 /api/status、/api/query 直接卡死超时。
    if n:
        rebuild_relations()
        refresh_quarter_record()
    return n


def main():
    # 单实例护栏：已有实例在跑则直接退出（2026-11-13，治双实例叠加泄漏）
    other = _already_running()
    if other:
        logger.warning(f"检测到已在运行的监听器 PID={other}，本实例（PID={os.getpid()}）退出")
        print(f"[watch_entry] 已有实例 PID={other} 在运行，本实例退出")
        return

    logger.info(f"资料库入口监听启动: {ENTRY} (PID={os.getpid()})")
    logger.info("向量写入已关闭（CADKB_SKIP_VECTOR_WRITE=1），向量由夜间重建任务统一生成")
    ENTRY.mkdir(parents=True, exist_ok=True)

    try:
        scan_once()  # 启动先处理存量
        while True:
            time.sleep(15)  # ponytail: 15s 轮询足够，事件驱动需更复杂的状态机
            scan_once()
    except KeyboardInterrupt:
        logger.info("收到中断信号，监听器退出")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # pythonw 无控制台，未捕获异常的 traceback 会随 stderr 丢失导致"静默退出"，
        # 这里兜底落盘便于诊断（2026-11-02 新增）
        import traceback
        crash_log = Path(__file__).resolve().parent / "watch_entry_crash.log"
        try:
            with open(crash_log, "a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.now()} 进程异常退出 =====\n{traceback.format_exc()}\n")
        except Exception:
            pass
        raise
