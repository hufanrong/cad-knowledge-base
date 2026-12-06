"""Configuration management for CAD Knowledge Base."""

import os
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv

# Project root directory
PROJECT_ROOT = Path(__file__).parent.parent.parent

# Load .env if exists
_env_path = PROJECT_ROOT / ".env"
if _env_path.exists():
    load_dotenv(_env_path)


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    """读取环境变量，**空串视为未设置**。

    ``.env.example`` 里有多行 ``KEY=`` 形式的空占位（如 CADKB_DATA_ROOT=），
    若把空串当成有效值，会覆盖 YAML 中的有效默认，导致路径解析成空、
    日志级别变空。这里统一拦截。
    """
    try:
        val = os.environ[name]
    except KeyError:
        return default
    return val if val.strip() else default


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并两层配置，override 优先。列表按整体替换。"""
    out = dict(base or {})
    for k, v in (override or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    """Global configuration loaded from YAML + environment variables.

    配置分层（后者覆盖前者，逐键深合并）：
        config/default.yaml   —— 随代码入库，只放**相对路径**与通用默认值
        config/local.yaml     —— 本机/本部署专属，**不入库**（含绝对路径、密钥）
        环境变量               —— 最高优先级，适合容器与 CI
    """

    def __init__(self):
        self._yaml_config: dict = {}
        self._load_yaml()

        # Database
        db_path = _env(
            "CADKB_DB_PATH",
            self._yaml_get("database.path", "KnowledgeBase/database/cadkb.db"),
        )
        self.db_path = self._resolve_path(db_path)

        # Storage
        kb_root = _env(
            "CADKB_KB_ROOT",
            self._yaml_get("storage.root", "KnowledgeBase"),
        )
        self.kb_root = self._resolve_path(kb_root)
        self.raw_dir = self._resolve_path(
            self._yaml_get("storage.raw_dir", "KnowledgeBase/raw")
        )
        self.parsed_dir = self._resolve_path(
            self._yaml_get("storage.parsed_dir", "KnowledgeBase/parsed")
        )
        self.normalized_dir = self._resolve_path(
            self._yaml_get("storage.normalized_dir", "KnowledgeBase/normalized")
        )
        self.metadata_dir = self._resolve_path(
            self._yaml_get("storage.metadata_dir", "KnowledgeBase/metadata")
        )
        self.thumbnails_dir = self._resolve_path(
            self._yaml_get("storage.thumbnails_dir", "KnowledgeBase/thumbnails")
        )
        self.embeddings_dir = self._resolve_path(
            self._yaml_get("storage.embeddings_dir", "KnowledgeBase/embeddings")
        )
        self.logs_dir = self._resolve_path(
            _env(
                "CADKB_LOG_DIR",
                self._yaml_get("storage.logs_dir", "KnowledgeBase/logs"),
            )
        )
        self.temp_dir = self._resolve_path(
            self._yaml_get("storage.temp_dir", "KnowledgeBase/Temp")
        )

        # ODA File Converter
        self.oda_exe_path = _env(
            "CADKB_ODA_PATH", self._yaml_get("oda.exe_path", "")
        )
        self.oda_output_version = self._yaml_get("oda.output_version", "ACAD2018")
        self.oda_audit = self._yaml_get("oda.audit", True)

        # Parser
        self.strip_mtext_codes = self._yaml_get("parser.strip_mtext_codes", True)
        self.save_raw_mtext = self._yaml_get("parser.save_raw_mtext", True)
        self.max_entities = self._yaml_get("parser.max_entities", 0)

        # Quality
        self.min_completeness = self._yaml_get("quality.min_completeness", 0.5)
        self.check_coordinates = self._yaml_get("quality.check_coordinates", True)
        self.check_units = self._yaml_get("quality.check_units", True)

        # LLM (Phase 7) — OpenAI-compatible API
        self.llm_base_url = _env(
            "CADKB_LLM_BASE_URL", self._yaml_get("llm.base_url", "https://api.openai.com/v1")
        )
        self.llm_api_key = _env(
            "CADKB_LLM_API_KEY", self._yaml_get("llm.api_key", "")
        )
        self.llm_model = _env(
            "CADKB_LLM_MODEL", self._yaml_get("llm.model", "gpt-4o-mini")
        )
        self.llm_max_tokens = self._yaml_get("llm.max_tokens", 800)
        self.llm_temperature = self._yaml_get("llm.temperature", 0.2)
        # 请求超时（秒）。DeepSeek 等长回答 + 大上下文场景 30s 偏紧，且客户端无重试，
        # 超时即失败；默认 60s，可用 CADKB_LLM_TIMEOUT 覆盖。
        try:
            self.llm_timeout = float(
                _env("CADKB_LLM_TIMEOUT", self._yaml_get("llm.timeout", 60))
            )
        except (TypeError, ValueError):
            self.llm_timeout = 60.0

        # Logging
        self.log_level = _env(
            "CADKB_LOG_LEVEL", self._yaml_get("logging.level", "INFO")
        )
        self.log_format = self._yaml_get(
            "logging.format",
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        self.log_date_format = self._yaml_get("logging.date_format", "%Y-%m-%d %H:%M:%S")
        self.log_file_enabled = self._yaml_get("logging.file_enabled", True)

        # Projects (多项目：工程注册表与默认工程根)
        # 不同部署方接入不同工程项目，故这两项必须可外部指定，不能写死。
        self.registry_path = self._expand(
            _env(
                "CADKB_PROJECTS_REGISTRY",
                self._yaml_get("projects.registry", "projects.json"),
            )
        )
        # 兼容历史变量 SITE_PROJECT_DIR
        self.default_project_dir = self._expand(
            _env("CADKB_PROJECT_DIR")
            or _env("SITE_PROJECT_DIR")
            or self._yaml_get("projects.default_dir", "Projects/DEFAULT_PROJECT")
        )

        # OCR（Tesseract 语言包目录，可选）
        self.ocr_tessdata_dir = _env(
            "CADKB_TESSDATA", self._yaml_get("ocr.tessdata_dir", "")
        )

    def _load_yaml(self):
        """加载 default.yaml，再用 local.yaml 深合并覆盖。"""
        merged: dict = {}
        config_dir = PROJECT_ROOT / "config"
        for name in ("default.yaml", "local.yaml"):
            p = config_dir / name
            if not p.exists():
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
            except (OSError, yaml.YAMLError):
                # 配置文件损坏不应让整个服务起不来，跳过并保留上一层
                continue
            merged = _deep_merge(merged, data)
        self._yaml_config = merged

    @staticmethod
    def _expand(value: str) -> str:
        """展开 ${VAR} / ${VAR:-default} 占位符，便于配置里引用环境变量。

        语义与 shell 的 ``:-`` 对齐：**变量未设置或为空串**时都取默认值，
        避免 .env 里写了 ``CADKB_DATA_ROOT=`` 却得到空路径。
        """
        if not isinstance(value, str) or "${" not in value:
            return value

        import re

        pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

        def _sub(m):
            name, fallback = m.group(1), m.group(2)
            env_val = _env(name)
            if env_val:                      # 非空才采用
                return env_val
            return fallback if fallback is not None else ""

        return pattern.sub(_sub, value)

    def _yaml_get(self, key: str, default=None):
        """Get nested value from YAML config using dot notation.

        字符串值统一做一次 ``${VAR}`` 展开，这样配置里可以直接引用环境变量
        （如 ``model: ${CADKB_LLM_MODEL:-gpt-4o-mini}``），
        而不必在每个字段处单独处理。
        """
        keys = key.split(".")
        val = self._yaml_config
        for k in keys:
            if isinstance(val, dict) and k in val:
                val = val[k]
            else:
                return default
        return self._expand(val) if isinstance(val, str) else val

    def _resolve_path(self, path_str: str) -> Path:
        """Resolve a path relative to project root if not absolute.

        支持 ``~`` 展开与 ``${VAR}`` 环境变量占位，便于跨机器迁移。
        """
        p = Path(self._expand(str(path_str))).expanduser()
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p

    def ensure_directories(self):
        """Create all required directories if they don't exist."""
        dirs = [
            self.kb_root,
            self.raw_dir,
            self.raw_dir / "CAD",
            self.raw_dir / "Word",
            self.raw_dir / "Excel",
            self.raw_dir / "PDF",
            self.raw_dir / "Project",
            self.raw_dir / "Images",
            self.raw_dir / "Other",
            self.parsed_dir,
            self.normalized_dir,
            self.metadata_dir,
            self.thumbnails_dir,
            self.embeddings_dir,
            self.logs_dir,
            self.temp_dir,
            self.db_path.parent,
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

    def find_oda_converter(self) -> Optional[str]:
        """Try to find ODA File Converter executable."""
        # Check configured path
        if self.oda_exe_path and Path(self.oda_exe_path).exists():
            return self.oda_exe_path

        # Common install locations on Windows
        candidates = [
            r"D:\ODA\ODAFileConverter\ODAFileConverter.exe",
            r"C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe",
            r"C:\Program Files\ODA\ODAFileConverter 25.6.0\ODAFileConverter.exe",
            r"C:\Program Files\ODA\ODAFileConverter 25.1.0\ODAFileConverter.exe",
            r"C:\Program Files (x86)\ODA\ODAFileConverter\ODAFileConverter.exe",
        ]
        for c in candidates:
            if Path(c).exists():
                return c

        return None


# Singleton config instance
_config: Optional[Config] = None


def get_config() -> Config:
    """Get the global Config singleton."""
    global _config
    if _config is None:
        _config = Config()
    return _config


def reset_config() -> Config:
    """丢弃缓存并重新加载配置。

    用于部署脚本写完 config/local.yaml 之后、或测试中切换环境变量的场景。
    """
    global _config
    _config = None
    return get_config()
