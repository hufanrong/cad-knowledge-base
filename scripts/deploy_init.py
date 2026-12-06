#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""deploy_init.py — 新机器 / 新部署方一键初始化
================================================
目标：把本项目从 git 拿下来后，用一条命令跑通到「可启动」状态，
并且**数据与代码解耦**——数据放在你指定的位置，不写进仓库。

做的事：
  1. 环境自检（Python 版本、关键依赖是否可导入）
  2. 创建数据目录骨架（主库、原件层、解析层、向量库、日志、临时目录）
  3. 按需生成 config/local.yaml（仅当位置与默认不同；不覆盖已有文件）
  4. 按需生成 projects.json（从 projects.example.json 复制；不覆盖已有文件）
  5. 初始化空数据库表结构
  6. 探测 ODA File Converter / Tesseract（可选依赖）

用法：
    # 全部用默认（数据落在 <仓库>/data/knowledge_base）
    python scripts/deploy_init.py

    # 数据放 D 盘大盘，并接入自己的工程项目
    python scripts/deploy_init.py --data-root D:/CadData --project-dir D:/MyProject --project-id myproj --project-name 我的项目

    # CI / 容器里静默执行
    python scripts/deploy_init.py --yes
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONFIG_DIR = ROOT / "config"
LOCAL_YAML = CONFIG_DIR / "local.yaml"
PROJECTS_JSON = ROOT / "projects.json"
PROJECTS_EXAMPLE = ROOT / "projects.example.json"


def _ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def _warn(msg: str) -> None:
    print(f"  [WARN] {msg}")


def _info(msg: str) -> None:
    print(f"  [INFO] {msg}")


def check_env() -> bool:
    """检查 Python 版本与关键依赖。返回是否通过。"""
    print("\n[1/6] 环境自检")
    v = sys.version_info
    if v < (3, 10):
        _warn(f"Python {v.major}.{v.minor} 偏低，建议 3.11+")
    else:
        _ok(f"Python {v.major}.{v.minor}.{v.micro}")

    missing = []
    for mod, pkg in [
        ("yaml", "PyYAML"),
        ("sqlalchemy", "SQLAlchemy"),
        ("fastapi", "fastapi"),
        ("dotenv", "python-dotenv"),
    ]:
        try:
            __import__(mod)
            _ok(f"依赖 {pkg}")
        except ImportError:
            missing.append(pkg)

    if missing:
        _warn("缺少依赖：" + ", ".join(missing))
        _info("请先执行：pip install -r requirements.txt")
        return False
    return True


def ensure_dirs() -> Path:
    """创建数据目录骨架，返回数据根。"""
    print("\n[3/6] 创建数据目录骨架")
    from src.core.config import get_config

    cfg = get_config()
    cfg.ensure_directories()
    _ok(f"数据根：{cfg.kb_root}")
    _ok(f"主数据库：{cfg.db_path}")
    return cfg.kb_root


def write_local_yaml(data_root: Path | None, project_dir: Path | None) -> None:
    """仅在用户指定了非默认位置时生成 local.yaml；不覆盖已有文件。"""
    print("\n[2/6] 本机配置（config/local.yaml）")
    if LOCAL_YAML.exists():
        _info("已存在，保留原文件不改动")
        return
    if not data_root and not project_dir:
        _info("未指定自定义位置，跳过（使用 default.yaml 的相对默认值）")
        return

    lines = ["# 本机部署覆盖配置（自动生成，已被 .gitignore 排除）"]
    if data_root:
        d = data_root.as_posix()
        lines += [
            "",
            "database:",
            f"  path: {d}/database/cadkb.db",
            "",
            "storage:",
            f"  root: {d}",
            f"  raw_dir: {d}/OriginalFiles",
            f"  parsed_dir: {d}/ParsedData",
            f"  normalized_dir: {d}/ParsedData/normalized",
            f"  metadata_dir: {d}/ParsedData/metadata",
            f"  thumbnails_dir: {d}/Preview",
            f"  embeddings_dir: {d}/VectorDB",
            f"  logs_dir: {d}/Logs",
            f"  temp_dir: {d}/Temp",
        ]
    if project_dir:
        lines += ["", "projects:", f"  default_dir: {project_dir.as_posix()}"]

    LOCAL_YAML.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _ok(f"已生成 {LOCAL_YAML}")


def init_projects(project_id: str, project_name: str, project_dir: Path | None) -> None:
    """生成 projects.json（不覆盖已有）。"""
    print("\n[4/6] 工程注册表（projects.json）")
    if PROJECTS_JSON.exists():
        _info("已存在，保留原文件不改动")
        return
    if not PROJECTS_EXAMPLE.exists():
        _warn("缺少 projects.example.json，跳过")
        return

    data = json.loads(PROJECTS_EXAMPLE.read_text(encoding="utf-8"))
    data.pop("_comment", None)
    data["default"] = project_id
    root = (project_dir.as_posix() if project_dir else f"Projects/{project_id}")
    data["projects"] = [
        {
            "id": project_id,
            "name": project_name,
            "aliases": [project_id, project_name],
            "root": root,
            "record_dir": "06_现场记录",
            "site_dir": "05_现场资料",
            "entity_dir": "02_数据库/entity_graph",
        }
    ]
    PROJECTS_JSON.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _ok(f"已生成 {PROJECTS_JSON}（工程 id={project_id}，root={root}）")


def init_db() -> None:
    """创建空库表结构；已存在时补建缺失表。"""
    print("\n[5/6] 初始化数据库")
    from src.database.connection import init_database

    init_database()
    from src.core.config import get_config

    db = get_config().db_path
    size_mb = db.stat().st_size / 1024 / 1024 if db.exists() else 0
    _ok(f"表结构就绪：{db}（{size_mb:.1f} MB）")


def probe_tools() -> None:
    """探测可选外部工具。"""
    print("\n[6/6] 可选工具探测")
    from src.core.config import get_config

    cfg = get_config()
    oda = cfg.find_oda_converter()
    if oda:
        _ok(f"ODA File Converter：{oda}")
    else:
        _warn("未找到 ODA File Converter —— DWG 无法转 DXF，可继续用 DXF 文件")

    if shutil.which("tesseract"):
        _ok(f"Tesseract：{shutil.which('tesseract')}")
    else:
        _warn("未找到 tesseract —— 扫描件 OCR 通道不可用（不影响主流程）")

    key = cfg.llm_api_key
    if key:
        _ok(f"LLM 已配置：{cfg.llm_model} @ {cfg.llm_base_url}")
    else:
        _info("LLM 未配置，AI 问答将处于「证据模式」（只返回检索结果，不生成回答）")


def main() -> int:
    ap = argparse.ArgumentParser(description="CAD Knowledge Base 部署初始化")
    ap.add_argument("--data-root", type=Path, help="知识库数据根（默认 <仓库>/data/knowledge_base）")
    ap.add_argument("--project-dir", type=Path, help="默认工程根目录")
    ap.add_argument("--project-id", default="demo-project", help="工程 id（写入注册表）")
    ap.add_argument("--project-name", default="示例工程项目", help="工程名称")
    ap.add_argument("--yes", action="store_true", help="非交互模式（CI/容器）")
    args = ap.parse_args()

    print("=" * 62)
    print(" CAD Knowledge Base — 部署初始化")
    print("=" * 62)
    print(f" 代码根：{ROOT}")

    if not check_env():
        print("\n环境检查未通过，已中止。安装依赖后重试。")
        return 1

    # 顺序关键：先落配置、再加载配置，否则参数不生效
    write_local_yaml(args.data_root, args.project_dir)
    from src.core.config import reset_config

    reset_config()  # 让刚写入的 local.yaml 立即生效

    ensure_dirs()
    init_projects(args.project_id, args.project_name, args.project_dir)
    init_db()
    probe_tools()

    print("\n" + "=" * 62)
    print(" 初始化完成")
    print("=" * 62)
    print(" 后续步骤：")
    print("   1) 启动本地服务： python start_local.py")
    print("   2) 导入图纸：     python -m src.cli.main import <目录或文件>")
    print("   3) 查看状态：     python -m src.cli.main status")
    print("   4) 重建向量索引： python -m src.cli.main rebuild-index --embeddings")
    print("\n 数据目录（不入库，请自行备份）：")
    from src.core import paths as _paths
    from src.core.config import get_config as _gc

    c = _gc()
    print(f"   数据根  {c.kb_root}")
    print(f"   工程根  {_paths.find_project_root()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
