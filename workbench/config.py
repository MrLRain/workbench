"""集中配置：全部可用环境变量覆盖，默认零配置可跑。"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PACKAGE_ROOT = Path(__file__).resolve().parent
_FROZEN = getattr(sys, "frozen", False)
# 只读取当前安装或指定数据主目录的 .env，避免启动目录或上级目录带入另一套配置。
if _FROZEN:
    _BASE = Path(os.getenv("WORKBENCH_HOME") or Path(sys.executable).resolve().parent)
else:
    _BASE = PACKAGE_ROOT.parent
_BASE = _BASE.expanduser().resolve()
_home = os.getenv("WORKBENCH_DATA_HOME", "").strip()
_env_root = (_BASE / Path(_home).expanduser()).resolve() if _home else _BASE
load_dotenv(_env_root / ".env", encoding="utf-8")

_DATA_HOME = os.getenv("WORKBENCH_DATA_HOME", "").strip()
if _FROZEN or _DATA_HOME:
    PROJECT_ROOT = (_BASE / Path(_DATA_HOME).expanduser()).resolve()
    DATA_DIR = PROJECT_ROOT / "data"
    DEFAULT_CODE_ROOT = PROJECT_ROOT / "workspace"
else:
    PROJECT_ROOT = PACKAGE_ROOT.parent
    DATA_DIR = PACKAGE_ROOT / "data"
    DEFAULT_CODE_ROOT = PROJECT_ROOT.parent

# 只共享持久化数据，保留源码项目的材料目录和默认代码空间。
_data_dir = os.getenv("WORKBENCH_DATA_DIR", "").strip()
if _data_dir:
    DATA_DIR = (PROJECT_ROOT / Path(_data_dir).expanduser()).resolve()

# 可写目录统一在用户侧建好，避免冻结版第一次启动报权限/路径不存在
DATA_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_CODE_ROOT.mkdir(parents=True, exist_ok=True)

from workbench import localfile  # noqa: E402


def data_path(env_key: str, filename: str) -> Path:
    """相对路径始终相对于工作台根目录，切换启动目录不影响读写。"""
    return localfile.resolve_path(env_key, DATA_DIR / filename, base=PROJECT_ROOT)

# ---------------------------------------------------------------------------
# 数据库配置：落本地 data/db_config.json（WORKBENCH_DB_CONFIG 可覆盖路径）
# ---------------------------------------------------------------------------
_DB_CONFIG_ENV = "WORKBENCH_DB_CONFIG"


def db_config_path() -> Path:
    """数据库配置文件路径：WORKBENCH_DB_CONFIG 优先，否则 data/db_config.json。"""
    return data_path(_DB_CONFIG_ENV, "db_config.json")


def _normalize_db_config(raw: dict) -> dict[str, str]:
    return {
        "url": str(raw.get("url") or "").strip(),
        "external_url": str(raw.get("external_url") or "").strip(),
    }


def load_db_config() -> dict[str, str]:
    """读本地数据库配置。

    文件不存在时把 .env / 环境变量里的连接串种进文件（升级迁移一次）；
    之后以本地配置文件为准，改文件即可切换工作台库 / 外部业务库。
    """
    config_path = db_config_path()
    if not config_path.exists():
        cfg = _normalize_db_config({
            "url": os.getenv("WORKBENCH_DB_URL", ""),
            "external_url": os.getenv("WORKBENCH_EXTERNAL_DB_URL", ""),
        })
        try:
            localfile.write_json(config_path, cfg)
        except Exception:
            pass
        return cfg
    return _normalize_db_config(localfile.read_json(config_path, {}))


def save_db_config(
    url: str | None = None, external_url: str | None = None
) -> dict[str, str]:
    """写本地数据库配置（url / external_url 传 None 表示保持原值）。"""
    cfg = load_db_config()
    if url is not None:
        cfg["url"] = str(url).strip()
    if external_url is not None:
        cfg["external_url"] = str(external_url).strip()
    localfile.write_json(db_config_path(), cfg)
    return cfg


_db_config = load_db_config()

IGNORED_DIRS = frozenset(
    {
        ".venv", "venv", ".git", ".hg", ".svn", "node_modules", "__pycache__",
        ".mypy_cache", ".pytest_cache", ".ruff_cache", ".langgraph_api",
        "dist", "build", ".idea", ".vscode", "site-packages", ".tox",
        "target", "bin", "obj", "coverage", ".next", ".cache",
        # 第三方库/主题资产目录：检索命中它们只会浪费执行轮次
        "vendor", "bg_vendor", "bower_components", "third_party", "thirdparty",
    }
)

CODE_EXTENSIONS = frozenset(
    {
        ".py", ".pyi", ".md", ".markdown", ".txt", ".json", ".jsonl",
        ".yaml", ".yml", ".toml", ".ini", ".cfg", ".env.example",
        ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
        ".java", ".kt", ".go", ".rs", ".c", ".h", ".cpp", ".cs",
        ".sql", ".sh", ".bash", ".ps1", ".css", ".scss", ".html", ".xml",
        ".vue", ".proto", ".graphql", ".rb", ".php", ".swift",
    }
)

MAX_FILE_BYTES = 512 * 1024
CHUNK_LINES = 60
CHUNK_OVERLAP = 10

# 文档空间（D 线）：可结构化的文本 + Word / HTML / PDF，按标题分块
# 具体扩展名与抽取逻辑在 workbench/docextract.py（md / txt / rst / docx / html / pdf）
DOC_MAX_BYTES = 2 * 1024 * 1024
DOC_CHUNK_TOKENS = 800       # 单块上限，超出按段落再切
DOC_SECTION_TOKENS = 2000    # doc_section 单次返回上限

# 权限模式：readonly 只读；default 允许工作区内写入并审计；auto 全放行
PERMISSION_MODES = ("readonly", "default", "auto")


@dataclass(slots=True)
class Settings:
    # 存储后端：以本地 data/db_config.json 的 url 为准（空 → 内置 SQLite；
    # mysql://user:pwd@host:port/db → MySQL）；文件缺失时才用 WORKBENCH_DB_URL 兜底。
    db_url: str = field(
        default_factory=lambda: _db_config.get("url", "")
    )
    # 桌面版在远程库故障时由用户选择，仅当前进程生效。
    local_session: bool = field(default=False, init=False)
    db_path: Path = field(
        default_factory=lambda: data_path("WORKBENCH_DB", "workbench.db")
    )
    # 索引库（向量 + 全文分块）固定落在本地 SQLite，不随 db_url 上远程——
    # 远程 MySQL 只存业务元数据，重索引数据本地读写才是毫秒级。
    index_db_path: Path = field(
        default_factory=lambda: data_path("WORKBENCH_INDEX_DB", "index.db")
    )
    code_root: Path = field(
        default_factory=lambda: Path(
            os.getenv("WORKBENCH_CODE_ROOT", str(DEFAULT_CODE_ROOT))
        ).resolve()
    )
    # 文档空间根目录：默认跟随「当前代码空间」，显式设置 WORKBENCH_DOC_ROOT 时才固定
    doc_root: Path = field(
        default_factory=lambda: Path(
            os.getenv("WORKBENCH_DOC_ROOT")
            or os.getenv("WORKBENCH_CODE_ROOT", str(DEFAULT_CODE_ROOT))
        ).resolve()
    )
    # 是否显式固定文档根目录（固定后不随空间切换）
    doc_root_pinned: bool = field(
        default_factory=lambda: bool(os.getenv("WORKBENCH_DOC_ROOT", "").strip())
    )
    doc_chunk_tokens: int = DOC_CHUNK_TOKENS
    doc_section_tokens: int = DOC_SECTION_TOKENS
    # 外部业务库（只读查询）：以本地 data/db_config.json 的 external_url 为准，
    # 文件缺失时才用 WORKBENCH_EXTERNAL_DB_URL 兜底。
    external_db_url: str = field(
        default_factory=lambda: _db_config.get("external_url", "")
    )
    permission_mode: str = field(
        default_factory=lambda: os.getenv("WORKBENCH_PERMISSION_MODE", "default").strip().lower()
    )
    # 0 = 离线规则解析（默认）；1 = 允许调用 LLM（需 OPENAI_API_KEY，会产生费用）
    use_llm: bool = field(
        default_factory=lambda: os.getenv("WORKBENCH_LLM", "0").strip() == "1"
    )
    # 工作树日志（每次询问落一份 tree.md）与习惯提炼：
    # WORKBENCH_TREE=0 整体关闭；WORKBENCH_HABITS_INJECT=0 只关「习惯注入提示词」
    tree_dir: Path = field(
        default_factory=lambda: data_path("WORKBENCH_TREE_DIR", "tree")
    )
    tree_enabled: bool = field(
        default_factory=lambda: os.getenv("WORKBENCH_TREE", "1").strip() != "0"
    )
    habits_inject: bool = field(
        default_factory=lambda: os.getenv("WORKBENCH_HABITS_INJECT", "1").strip() != "0"
    )
    # 任务摄取（ingest）：对话里自然产生的「隐式任务」是否自动落库。
    # 默认 False——隐式意图只回显「要不要记成任务」，不自动建；显式「加个任务」始终落。
    ingest_auto: bool = field(
        default_factory=lambda: os.getenv("WORKBENCH_INGEST_AUTO", "0").strip() == "1"
    )
    # 记忆回流（L3）：执行经验是否注入提示词。WORKBENCH_MEMORY_INJECT=0 只关注入，沉淀照常。
    memory_inject: bool = field(
        default_factory=lambda: os.getenv("WORKBENCH_MEMORY_INJECT", "1").strip() != "0"
    )
    # 习惯定期提炼：每隔 N 分钟重算一次（运行收尾会即时触发，这只是兜底）；0 = 关闭
    habits_cron_min: int = field(
        default_factory=lambda: int(os.getenv("WORKBENCH_HABITS_CRON", "30") or 30)
    )
    # 自动化任务调度线程：WORKBENCH_AUTOMATIONS=0 整体关闭（页面仍可管理，只是不到点触发）
    automations_enabled: bool = field(
        default_factory=lambda: os.getenv("WORKBENCH_AUTOMATIONS", "1").strip() != "0"
    )
    # 自动化 auto 模式单次运行等待上限（秒），超时按运行当前状态记录
    automations_timeout: int = field(
        default_factory=lambda: int(os.getenv("WORKBENCH_AUTOMATION_TIMEOUT", "1800") or 1800)
    )
    embedding_provider: str = field(
        default_factory=lambda: os.getenv("WORKBENCH_EMBEDDING", "local").strip().lower()
    )
    embedding_dim: int = 1024
    host: str = field(default_factory=lambda: os.getenv("WORKBENCH_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("WORKBENCH_PORT", "8787")))

    def __post_init__(self) -> None:
        if self.permission_mode not in PERMISSION_MODES:
            self.permission_mode = "default"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.index_db_path.parent.mkdir(parents=True, exist_ok=True)


settings = Settings()


# ---------------------------------------------------------------------------
# UI 偏好（主题配色 / 明暗模式）：落本地 data/ui_config.json（WORKBENCH_UI_CONFIG 可覆盖路径）
# ---------------------------------------------------------------------------
_UI_CONFIG_ENV = "WORKBENCH_UI_CONFIG"
THEME_KEYS = ("default", "claude", "deepseek", "parchment", "forest", "dusk", "rose", "dshskin")
THEME_MODES = ("auto", "light", "dark")


def ui_config_path() -> Path:
    """UI 偏好配置文件路径：WORKBENCH_UI_CONFIG 优先，否则 data/ui_config.json。"""
    return data_path(_UI_CONFIG_ENV, "ui_config.json")


def _normalize_ui_config(raw: dict[str, Any]) -> dict[str, str]:
    theme = str(raw.get("theme") or "").strip()
    mode = str(raw.get("mode") or raw.get("theme_mode") or "").strip()
    return {
        "theme": theme if theme in THEME_KEYS else "default",
        "mode": mode if mode in THEME_MODES else "auto",
    }


def load_ui_config() -> dict[str, str]:
    """读 UI 偏好；文件不存在或损坏时回退默认（default / auto）。"""
    return _normalize_ui_config(localfile.read_json(ui_config_path(), {}))


_ui_lock = threading.Lock()


def save_ui_config(theme: str | None = None, mode: str | None = None) -> dict[str, str]:
    """保存主题 / 明暗模式（None 表示不改；非法值抛 ValueError）。"""
    with _ui_lock:
        cfg = load_ui_config()
        if theme is not None:
            t = str(theme).strip()
            if t not in THEME_KEYS:
                raise ValueError(f"未知主题：{t or '（空）'}")
            cfg["theme"] = t
        if mode is not None:
            m = str(mode).strip()
            if m not in THEME_MODES:
                raise ValueError(f"未知明暗模式：{m or '（空）'}")
            cfg["mode"] = m
        localfile.write_json(ui_config_path(), cfg)
        return cfg


def profile_id() -> str:
    """桌面端复用服务时比对实际配置路径，不在接口中发送路径或凭据。"""
    from workbench import imstore, models, notify

    paths = (db_config_path(), models.config_path(), imstore.config_path(),
             ui_config_path(), notify.file_path(), settings.db_path, settings.index_db_path)
    return hashlib.sha256("\0".join(map(str, paths)).encode()).hexdigest()
