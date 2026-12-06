# -*- coding: utf-8 -*-
"""paths.py — 统一路径约定（代码 / 数据 / 工程 三层分离）
============================================================
本模块是**所有文件系统路径的唯一出口**。业务代码不得写死绝对路径，
一律通过这里获取，从而保证一份代码可以在任意机器、任意项目上部署。

三层目录约定
-------------
1. 代码根 (PROJECT_ROOT)
   即本仓库所在目录，由 ``__file__`` 推导，天然可移植。

2. 数据根 (data_root / kb_root)
   知识库主数据库、原始文件副本、解析结果、向量库的存放位置。
   **不随代码入库**（见 .gitignore），由部署者自行指定。

3. 工程根 (default_project_dir)
   某一具体工程项目的工作区（现场资料、实体图、台账等）。
   不同部署方接不同项目，故由配置或环境变量指定。

解析优先级
----------
``环境变量`` > ``config/local.yaml`` > ``config/default.yaml`` > ``内置相对默认``

因此：
- 新用户 clone 后不写任何配置，数据落在仓库内 ``KnowledgeBase/``（开箱即跑）；
- 已有部署在 ``config/local.yaml`` 写绝对路径，完全不影响既有行为。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

# 代码根：本文件位于 <PROJECT_ROOT>/src/core/paths.py
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _cfg():
    """延迟导入，避免 config ↔ paths 循环引用。"""
    from src.core.config import get_config

    return get_config()


# ---------------------------------------------------------------- 数据层

def data_root() -> Path:
    """知识库数据根目录。"""
    return _cfg().kb_root


def kb_root() -> Path:
    """同 data_root()，语义别名。"""
    return _cfg().kb_root


def db_path() -> Path:
    """SQLite 主数据库文件。"""
    return _cfg().db_path


def preview_dir() -> Path:
    """图纸预览图（PNG）目录。"""
    return _cfg().thumbnails_dir


def temp_dir() -> Path:
    """临时目录（导出、中间产物）。"""
    return _cfg().temp_dir


def logs_dir() -> Path:
    """日志目录。"""
    return _cfg().logs_dir


def export_dir() -> Path:
    """导出产物目录，约定为 <temp>/exports。"""
    return temp_dir() / "exports"


def raw_dir() -> Path:
    """原始文件副本层。"""
    return _cfg().raw_dir


def parsed_dir() -> Path:
    """解析结果层。"""
    return _cfg().parsed_dir


def embeddings_dir() -> Path:
    """向量库目录。"""
    return _cfg().embeddings_dir


# ---------------------------------------------------------------- 工具依赖

def tessdata_dir() -> Optional[Path]:
    """Tesseract 语言包目录；未配置或不存在时返回 None。

    优先级：CADKB_TESSDATA > config.ocr.tessdata_dir > 环境变量 TESSDATA_PREFIX。
    """
    from src.core.config import get_config

    candidates = []
    env = os.environ.get("CADKB_TESSDATA")
    if env:
        candidates.append(env)
    cfg_path = get_config().ocr_tessdata_dir
    if cfg_path:
        candidates.append(cfg_path)
    env_prefix = os.environ.get("TESSDATA_PREFIX")
    if env_prefix:
        candidates.append(env_prefix)

    for c in candidates:
        p = Path(c).expanduser()
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        if p.is_dir():
            return p
    return None


def oda_exe() -> Optional[str]:
    """ODAFileConverter 可执行文件路径（含自动探测）。"""
    return _cfg().find_oda_converter()


# ---------------------------------------------------------------- 工程层（多项目）

def projects_registry() -> Path:
    """工程注册表 projects.json 的路径。

    **不随代码入库**：各部署方维护自己的工程清单。
    默认位置为仓库根下 ``projects.json``。
    """
    cfg = _cfg()
    p = Path(cfg.registry_path).expanduser()
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    return p


def default_project_dir() -> Path:
    """默认工程根目录（未指定 project 参数时使用）。"""
    cfg = _cfg()
    p = Path(cfg.default_project_dir).expanduser()
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    return p


def resolve_project_root(raw: str) -> Path:
    """把注册表中的 root 解析为绝对路径（相对路径按**代码根**解释）。"""
    p = Path(str(raw)).expanduser()
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_projects() -> dict:
    """读取工程注册表；root 已解析为绝对路径。缺失或损坏时返回空表。"""
    import json

    reg = projects_registry()
    if not reg.exists():
        return {"default": "", "projects": []}
    try:
        data = json.loads(reg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"default": "", "projects": []}

    projects = data.get("projects") or []
    for p in projects:
        if isinstance(p, dict) and p.get("root"):
            p["root"] = str(resolve_project_root(p["root"]))
    data["projects"] = projects
    return data


def find_project_root(project_id: str = "") -> Path:
    """按工程 id 查注册表得到工程根。

    未指定 id 时使用注册表的 ``default``；注册表缺失或未命中，
    回退到配置中的默认工程根。这样 ``projects.json`` 是工程选择的唯一来源。
    """
    data = load_projects()
    target = project_id or data.get("default", "")
    if target:
        for p in data.get("projects", []):
            if p.get("id") == target:
                return Path(p["root"])
    return default_project_dir()


def entity_graph_dir(project_dir: Optional[Path] = None) -> Path:
    """实体图数据库目录：<工程根>/02_数据库/entity_graph。"""
    base = Path(project_dir) if project_dir else find_project_root()
    return base / "02_数据库" / "entity_graph"


def site_data_dir(project_dir: Optional[Path] = None) -> Path:
    """现场记录服务目录：<工程根>/02_数据库/site_data。"""
    base = Path(project_dir) if project_dir else find_project_root()
    return base / "02_数据库" / "site_data"


def project_outputs_dir(project_dir: Optional[Path] = None) -> Path:
    """工程输出目录：<工程根>/04_输出。"""
    base = Path(project_dir) if project_dir else find_project_root()
    return base / "04_输出"
