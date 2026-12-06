# -*- coding: utf-8 -*-
"""竣工资料制作能力 — 平台桥接层（稳定入口）

把成熟生成器 gen_jg_docs.py 固化为平台能力：
  - 配置驱动：config.json（选矿厂 / 冶炼厂 两套预设 + 车间 overrides）
  - 自动发现：按「设备重量确认单」扫描车间，不再硬编码桌面路径
  - 模板自持：9 套主模板随平台存放于 模板/，独立于 work/tmp
  - 只读预览 + 试运行 + 正式生成，全程不删改原始资料
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import threading
from pathlib import Path

BASE = Path(__file__).resolve().parent          # <仓库根>/src/jg
CODE_ROOT = BASE.parents[1]                     # <仓库根>
# 配置与模板随仓库分发，均可用环境变量指向别处（本机覆盖 / 私有模板）
CONFIG_PATH = Path(os.environ.get("CADKB_JG_CONFIG")
                   or (CODE_ROOT / "config" / "jg" / "config.json"))
GEN_PATH = BASE / "gen_jg_docs.py"
TPL_DIR = Path(os.environ.get("CADKB_JG_TPL_DIR")
               or (CODE_ROOT / "templates" / "jg_master"))
_LOCK = threading.RLock()
_GEN = None
_GEN_MAKER_DEFAULT = []

SKIP_PARTS = {"重量依据资料", "_待确认", "回收中转站", "_extracted"}


# ---------------------------------------------------------------- 配置
def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_override(preset: str, key: str, fields: dict) -> dict:
    """登记/更新车间参数（单位工程、图号、位号规则），原子写入 config.json。"""
    if not re.fullmatch(r"[\w\u4e00-\u9fff\-（）() .]{1,80}", key or ""):
        raise ValueError("车间键不合法")
    cfg = load_config()
    if preset not in (cfg.get("presets") or {}):
        raise ValueError(f"未知预设: {preset}")
    allowed = {"shop", "unit", "gapn", "pos"}
    clean = {k: v for k, v in (fields or {}).items() if k in allowed}
    cur = dict((cfg.get("overrides") or {}).get(key) or {})
    cur.update(clean)
    cfg.setdefault("overrides", {})[key] = cur
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    return cur


def status() -> dict:
    cfg = load_config()
    return {
        "ok": GEN_PATH.exists() and TPL_DIR.is_dir(),
        "generator": str(GEN_PATH),
        "templates": sorted(p.name for p in TPL_DIR.glob("*.docx")) if TPL_DIR.is_dir() else [],
        "table_types": cfg.get("table_types", []),
        "presets": {k: v.get("name", k) for k, v in (cfg.get("presets") or {}).items()},
        "overrides": len(cfg.get("overrides") or {}),
        "config": str(CONFIG_PATH),
    }


# ---------------------------------------------------------------- 发现
def _discover(preset: str) -> list[dict]:
    cfg = load_config()
    ps = (cfg.get("presets") or {}).get(preset)
    if not ps:
        return []
    root = Path(ps.get("root") or "")
    if not root.exists():
        return []
    excludes = [str(x).replace("\\", "/") for x in (ps.get("exclude_prefix") or [])]
    found: dict[str, Path] = {}
    for f in root.rglob("*重量确认单*.xlsx"):
        if not f.is_file() or f.name.startswith("~$"):
            continue
        rel = f.relative_to(root).as_posix()
        if any(rel.startswith(x) for x in excludes):
            continue
        if any(part in SKIP_PARTS for part in rel.split("/")):
            continue
        key = rel.split("/")[0]
        # 同一车间多份确认单时取路径最短者（正式清单优先于 _v2/备份）
        old = found.get(key)
        if old is None or len(rel) < len(old.relative_to(root).as_posix()):
            found[key] = f

    overrides = cfg.get("overrides") or {}
    out = []
    for key, conf in sorted(found.items(), key=lambda kv: kv[0]):
        ov = overrides.get(key) or {}
        folder = conf.parent if "确认" not in conf.parent.name else conf.parent.parent
        shop = ov.get("shop") or re.sub(r"^\d+(-\d+)?\s*", "", key).strip() or key
        out_dir = folder / "表格记录"
        docs = sorted(out_dir.glob("*.docx")) if out_dir.is_dir() else []
        out.append({
            "key": key,
            "preset": preset,
            "shop": shop,
            "unit": ov.get("unit") or (ps.get("unit_prefix", "") + shop),
            "gapn": ov.get("gapn", ps.get("gapn_default", "")),
            "conf": str(conf),
            "out": str(out_dir),
            "pos": ov.get("pos") or [],
            "conf_exists": True,
            "doc_count": len(docs),
            "files": [p.name for p in docs],
            "overridden": bool(ov),
        })
    return out


def workshops(preset: str = "concentration", key: str = "") -> list[dict]:
    items = _discover(preset)
    return [x for x in items if not key or key in x["key"] or key in x["shop"]]


def find(preset: str, key: str) -> dict | None:
    for item in _discover(preset):
        if item["key"] == key:
            return item
    return None


def _make_cfg(item: dict, out_override: str = "", meta: dict | None = None) -> dict:
    return {
        "shop": item["shop"],
        "unit": item["unit"],
        "gapn": item["gapn"],
        "conf": item["conf"],
        "out": out_override or item["out"],
        "pos": item["pos"] or [],
        # 工程元信息（安装单位/项目经理/监理/项目名），用于填充模板占位符
        "meta": meta or {},
    }


# ---------------------------------------------------------------- 生成器
def _module():
    global _GEN
    if _GEN is None:
        with _LOCK:
            if _GEN is None:
                spec = importlib.util.spec_from_file_location("jg_gen_stable", str(GEN_PATH))
                if spec is None or spec.loader is None:
                    raise RuntimeError("无法加载竣工生成器")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                # 模板路径注入平台自有目录（不再依赖 work/tmp）
                mod.TPL_DIR = str(TPL_DIR)
                mod.CONV_DIR = str(TPL_DIR)
                _GEN_MAKER_DEFAULT[:] = list(getattr(mod, "MAKER_RULES", []))
                _GEN = mod
    return _GEN


def _apply_preset(mod, preset: str) -> None:
    """厂家规则按工程预设隔离：选矿台账厂家不得套用到冶炼厂。"""
    rule = (load_config().get("vendor_rules") or {}).get(preset, "inherit")
    if rule == "inherit" or rule is None:
        mod.MAKER_RULES = list(_GEN_MAKER_DEFAULT)
    else:
        mod.MAKER_RULES = [(x[0], x[1]) for x in rule]


def preview(preset: str, key: str) -> dict:
    """只读预览确认单设备清单，不生成任何文件。"""
    item = find(preset, key)
    if item is None:
        raise ValueError(f"未找到车间: {preset}/{key}")
    mod = _module()
    with _LOCK:
        _apply_preset(mod, preset)
        mod.CONF_XLSX = item["conf"]
        mod.POS_RULES = item["pos"] or []
        mod.SHOP = item["shop"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            devs = mod.load_devices()
        rows = []
        for d in devs:
            rows.append({
                "name": d.get("name", ""),
                "spec": d.get("spec", ""),
                "qty": d.get("qty", ""),
                "pos": mod.get_pos(d) or "",
                "vendor": mod.get_maker(d.get("name", "")) or "",
                "type": mod.classify(d.get("name", "")),
            })
        return {"ok": True, "item": item, "devices": rows, "log": buf.getvalue()}


def generate(preset: str, key: str, only: list[str] | None = None,
             out_override: str = "") -> dict:
    """按确认单生成九类表格。only 为空表示全部；out_override 用于试运行目录。"""
    item = find(preset, key)
    if item is None:
        raise ValueError(f"未找到车间: {preset}/{key}")
    mod = _module()
    out = out_override or item["out"]
    Path(out).mkdir(parents=True, exist_ok=True)
    cfg = _make_cfg(item, out, meta=load_config().get("meta"))
    with _LOCK:
        _apply_preset(mod, preset)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            mod.run(cfg, only=only or None)
        log = buf.getvalue()
    files = sorted(p.name for p in Path(out).glob("*.docx"))
    return {"ok": True, "item": item, "out": out, "files": files, "log": log}


def resolve_file(preset: str, key: str, name: str) -> Path | None:
    """下载白名单：只允许该车间表格记录目录内的 docx。"""
    item = find(preset, key)
    if item is None or not name or "/" in name or "\\" in name or ".." in name:
        return None
    if not name.lower().endswith(".docx"):
        return None
    fp = (Path(item["out"]) / name).resolve()
    root = Path(item["out"]).resolve()
    if not str(fp).startswith(str(root)) or not fp.is_file():
        return None
    return fp
