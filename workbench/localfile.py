"""本地 JSON 配置文件工具：路径解析、容错读、原子写。

配置类文件（``data/db_config.json`` / ``data/model_config.json`` /
``data/im_config.json``）都放在用户侧数据目录，方便查看、备份与手工修改：
- 路径可用环境变量覆盖（如 ``WORKBENCH_MODEL_CONFIG``）；
- 写入走「临时文件 + os.replace」，中途断电不会留下半个 JSON；
- 文件权限固定 600（可能含数据库密码 / 模型 API Key）；
- 文件损坏时先留一份 ``.broken`` 备份再回退默认值，避免静默丢配置。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any


def resolve_path(env_key: str, default: Path, *, base: Path = Path(".")) -> Path:
    """配置文件路径：``env_key`` 指向的路径优先，否则用 default。"""
    raw = os.getenv(env_key, "").strip()
    return (base / Path(raw).expanduser()).resolve() if raw else Path(default).resolve()


def read_json(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    """读 JSON 对象；不存在或损坏时回退 default（损坏文件先备份）。"""
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(default or {})
    except Exception:
        try:
            shutil.copy(p, p.with_name(p.name + ".broken"))
        except Exception:
            pass
        return dict(default or {})
    return raw if isinstance(raw, dict) else dict(default or {})


def write_json(path: Path, data: dict[str, Any]) -> None:
    """原子写 JSON（缩进 2、保留中文、权限 600）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass
