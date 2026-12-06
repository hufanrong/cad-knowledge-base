# -*- coding: utf-8 -*-
"""
entity_api.py — 工程实体 REST API（第四阶段，中等预留）
===========================================================
为未来 Web/App 提供工程实体（车间/设备/关联）查询与确认。
数据源：工程工作区 entity_graph.db（工程隔离）。

端点：
  GET /api/entities/workshops                车间列表
  GET /api/entities/devices?workshop=&q=     设备列表
  GET /api/entities/device/{tag}/relations   设备详情+关联
  POST /api/entities/site-links/confirm      确认/驳回 资料↔设备关联
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.core import paths

router = APIRouter(prefix="/api/entities", tags=["entities"])

# 工程定位全部走统一路径层：默认工程根由注册表 default / CADKB_PROJECT_DIR 决定，
# 注册表位置由 config.projects.registry 决定。同一份代码可在不同部署方指向各自工程。
PROJECT_DIR = paths.find_project_root()
ENTITY_DIR = paths.entity_graph_dir()
REGISTRY = paths.projects_registry()

sys.path.insert(0, str(ENTITY_DIR))
try:
    import entity_graph  # noqa: E402
    _EG_IMPORT_ERROR = ""
except Exception as _exc:  # 工程工作区可能尚未创建（新部署常态）
    entity_graph = None  # type: ignore[assignment]
    _EG_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"


def _eg():
    """取 entity_graph 模块；工程未初始化时返回 503 而非拖垮整个 API。"""
    if entity_graph is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "工程实体模块不可用：工程未初始化。"
                f"请确认工程根下存在 02_数据库/entity_graph（{_EG_IMPORT_ERROR}）"
            ),
        )
    return entity_graph


def _project_root(project: str = "") -> Path:
    """按项目 id 解析工程根目录（注册表）；未命中回退默认工程根。"""
    return paths.find_project_root(project)


def _activate(project: str = "") -> None:
    """切换活动工程实体库。"""
    _eg().set_project(str(_project_root(project)))


class LinkConfirmReq(BaseModel):
    sha256: str
    tag_no: str
    status: str   # confirmed / rejected


@router.get("/workshops", summary="车间列表")
def workshops(project: str = "") -> list:
    _activate(project)
    return _eg().list_workshops()


@router.get("/devices", summary="设备列表（可按车间/关键词过滤）")
def devices(workshop: str = "", q: str = "", project: str = "") -> list:
    _activate(project)
    return _eg().list_devices(workshop=workshop, q=q)


@router.get("/device/{tag}/relations", summary="设备详情 + 现场资料关联 + 设备关系")
def device_detail(tag: str, project: str = "") -> dict:
    _activate(project)
    return _eg().device_relations(tag)


@router.post("/site-links/confirm", summary="确认/驳回 现场资料↔设备 关联建议")
def confirm_link(req: LinkConfirmReq) -> dict:
    if req.status not in ("confirmed", "rejected"):
        return {"status": "error", "message": "status 必须为 confirmed/rejected"}
    ok = _eg().confirm_link(req.sha256, req.tag_no, req.status)
    return {"status": "ok" if ok else "not_found"}
