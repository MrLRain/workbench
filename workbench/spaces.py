"""代码空间注册表：可选、可增加、可切换。

一个「空间」就是一个根目录。工作台的索引、检索、读写、命令执行都相对
当前 active 空间进行；索引数据按 ``ws_id`` 隔离，两个空间可以有同名文件。
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any

from workbench import dbio
from workbench.config import PROJECT_ROOT, settings
from workbench.db import connection, index_connection, index_transaction, init_db, kv_get, transaction

KIND_LABELS = {"repo": "代码仓库", "dir": "目录", "docs": "文档库"}
KINDS = tuple(KIND_LABELS)

# 「上次操作的空间」显式落库，比 is_active 多一层记忆：
# is_active 可能被迁移 / 手工 SQL / 旧库重置覆盖，last_space_id 仍能还原。
LAST_KEY = "last_space_id"
LAST_AT_KEY = "last_space_at"

_ready_gen: int | None = None
_init_lock = threading.Lock()
_active_cache: tuple[float, int] | None = None
_ACTIVE_TTL = 2.0
# 空间行带着两个相关子查询 COUNT，远程库上一次 100ms+；页头 / 健康检查 / 代码页
# 一次打开会连着问好几遍，按 ws_id 缓存 2 秒，切换或改名时清掉。
_row_cache: dict[int, tuple[float, Any]] = {}
_ROW_TTL = 2.0


class SpaceError(ValueError):
    """空间不存在 / 路径不合规。"""


def _ts() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def ensure() -> None:
    """启动、首次聊天和并发请求共用一次初始化，换库后重新执行。"""
    global _ready_gen
    with _init_lock:
        gen = dbio.generation()
        if _ready_gen != gen:
            init_db()
            _invalidate_active()
            _ready_gen = gen


def _is_under(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _system_dirs() -> list[Path]:
    """禁止把系统目录本身注册成空间，避免索引整块系统盘。"""
    raw = [
        os.environ.get("SystemRoot", "C:/Windows"),
        os.environ.get("ProgramFiles", "C:/Program Files"),
        os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"),
        os.environ.get("ProgramData", "C:/ProgramData"),
        "/etc", "/usr", "/bin", "/sbin", "/var", "/sys", "/proc",
    ]
    out: list[Path] = []
    for item in raw:
        if not item:
            continue
        try:
            path = Path(item).resolve()
        except OSError:
            continue
        if path.exists() and path not in out:
            out.append(path)
    return out


def validate_root(root: str | Path) -> Path:
    """校验并规范化空间根目录：必须存在、是目录、不是系统目录。"""
    text = str(root or "").strip().strip('"')
    if not text:
        raise SpaceError("根目录不能为空")
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise SpaceError(f"无法解析路径：{exc}") from exc

    if not resolved.exists():
        raise SpaceError(f"目录不存在：{resolved}")
    if not resolved.is_dir():
        raise SpaceError(f"不是目录：{resolved}")
    if resolved.parent == resolved:
        raise SpaceError("不能把磁盘根目录注册为空间")
    if resolved == Path.home().resolve():
        raise SpaceError("不能把用户主目录本身注册为空间，请选择具体项目目录")
    for blocked in _system_dirs():
        if resolved == blocked or _is_under(resolved, blocked):
            raise SpaceError(f"系统目录不允许注册：{resolved}")
    if not os.access(resolved, os.R_OK):
        raise SpaceError(f"目录不可读：{resolved}")
    return resolved


def _row(row: Any, active_id: int, stats: dict[str, Any] | None = None) -> dict[str, Any]:
    ws_id = int(row["id"])
    st = stats or {}
    return {
        "id": ws_id,
        "name": row["name"],
        "root": row["root_path"],
        "kind": row["kind"],
        "kind_label": KIND_LABELS.get(row["kind"], row["kind"]),
        "note": row["note"],
        "active": ws_id == active_id,
        "files": int(st.get("files", 0)),
        "chunks": int(st.get("chunks", 0)),
        "indexed_at": st.get("indexed_at", ""),
        "exists": Path(row["root_path"]).is_dir(),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


_SQL = (
    "SELECT w.* "
    "FROM workspaces w "
)


def _index_stats(ws_ids: list[int]) -> dict[int, dict[str, Any]]:
    """从本地索引库批量取各空间的 files / chunks / indexed_at 统计。

    索引表已迁到本地 SQLite，不能再和 workspaces 跨库子查询，这里按 ws_id
    一次 GROUP BY 取回，避免逐空间往返。
    """
    ids = [int(i) for i in ws_ids if i]
    out: dict[int, dict[str, Any]] = {
        i: {"files": 0, "chunks": 0, "indexed_at": ""} for i in ids
    }
    if not ids:
        return out
    marks = ",".join("?" for _ in ids)
    iconn = index_connection()
    try:
        rows = iconn.execute(
            f"SELECT ws_id, COUNT(*) AS c FROM code_files WHERE ws_id IN ({marks}) GROUP BY ws_id",
            tuple(ids),
        ).fetchall()
        for r in rows:
            out[int(r["ws_id"])]["files"] = int(r["c"] or 0)
        rows = iconn.execute(
            f"SELECT ws_id, COUNT(*) AS c FROM code_chunks WHERE ws_id IN ({marks}) GROUP BY ws_id",
            tuple(ids),
        ).fetchall()
        for r in rows:
            out[int(r["ws_id"])]["chunks"] = int(r["c"] or 0)
        rows = iconn.execute(
            f"SELECT key, value FROM kv WHERE key IN ({','.join('?' for _ in ids)})",
            tuple(f"code_index_at:{i}" for i in ids),
        ).fetchall()
        for r in rows:
            try:
                out[int(r["key"].rsplit(":", 1)[1])]["indexed_at"] = r["value"] or ""
            except (IndexError, ValueError):
                continue
    except Exception:
        pass
    return out


def _last_id() -> int:
    """上次操作过的空间 id（0 表示没记录或记录已失效）。"""
    raw = kv_get(LAST_KEY, "").strip()
    return int(raw) if raw.isdigit() else 0


def _remember(conn: Any, ws_id: int) -> None:
    """在切换 / 新建空间的同一事务里记住「这次操作的空间」。"""
    ts = _ts()
    for key, value in ((LAST_KEY, str(ws_id)), (LAST_AT_KEY, ts)):
        conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def _forget(conn: Any) -> None:
    conn.execute("DELETE FROM kv WHERE key IN (?,?)", (LAST_KEY, LAST_AT_KEY))


def _effective_active_id() -> int:
    """当前空间：上次操作的 → is_active → 第一个。

    last_space_id 优先，是为了让「上次用的空间」在 is_active 被外部改动后
    仍能还原；记录指向的空间已被删除时自动回退，不会留下悬空状态。

    远程库一次查询约 100ms，读文件/检索会反复要 active id，故做 2 秒缓存；
    本进程切换空间时立即失效，跨进程（CLI 切换）最多延迟 2 秒。
    """
    global _active_cache
    now = time.monotonic()
    if _active_cache is not None and now - _active_cache[0] < _ACTIVE_TTL:
        return _active_cache[1]
    conn = connection()
    last = _last_id()
    active_id = 0
    if last:
        row = conn.execute("SELECT id FROM workspaces WHERE id=?", (last,)).fetchone()
        if row:
            active_id = int(row["id"])
    if not active_id:
        row = conn.execute(
            "SELECT id FROM workspaces WHERE is_active=1 ORDER BY id LIMIT 1"
        ).fetchone()
        if row:
            active_id = int(row["id"])
    if not active_id:
        row = conn.execute("SELECT id FROM workspaces ORDER BY id LIMIT 1").fetchone()
        active_id = int(row["id"]) if row else 0
    _active_cache = (now, active_id)
    return active_id


def _invalidate_active() -> None:
    global _active_cache
    _active_cache = None
    _clear_row_cache()


def _invalidate_materials() -> None:
    """代码空间变了 → 材料缓存（含索引统计）立刻失效，门户不能显示旧空间。"""
    try:
        from workbench import materials

        materials.invalidate()
    except Exception:  # 缓存失效失败不该影响切换本身
        pass


def last_space_info() -> dict[str, Any]:
    """给页面/CLI 展示的「上次操作」信息，不含敏感内容。"""
    last = _last_id()
    if not last:
        return {"id": 0, "name": "", "at": ""}
    row = connection().execute(
        "SELECT id,name FROM workspaces WHERE id=?", (last,)
    ).fetchone()
    if row is None:
        return {"id": 0, "name": "", "at": ""}
    return {"id": int(row["id"]), "name": row["name"], "at": kv_get(LAST_AT_KEY, "")}


def list_spaces() -> list[dict[str, Any]]:
    ensure()
    rows = connection().execute(_SQL + "ORDER BY w.is_active DESC, w.id").fetchall()
    active_id = _effective_active_id()
    stats = _index_stats([int(r["id"]) for r in rows])
    return [_row(r, active_id, stats.get(int(r["id"]))) for r in rows]


def _cached_row(conn: Any, ws_id: int) -> Any:
    """按 ws_id 取空间行（2 秒缓存）。"""
    now = time.monotonic()
    hit = _row_cache.get(ws_id)
    if hit is not None and now - hit[0] < _ROW_TTL:
        return hit[1]
    row = conn.execute(_SQL + "WHERE w.id=?", (ws_id,)).fetchone()
    if row is not None:
        _row_cache[ws_id] = (now, row)
    return row


def _clear_row_cache() -> None:
    _row_cache.clear()


_run_space = ContextVar("run_space", default=0)


@contextmanager
def pinned(ws_id):
    token = _run_space.set(int(ws_id))
    try:
        yield
    finally:
        _run_space.reset(token)


def get_space(id_or_name: int | str | None = None) -> dict[str, Any]:
    """按 id / 名称取空间；None 取 active（上次操作的那个）。"""
    ensure()
    conn = connection()
    if id_or_name in (None, "", 0):
        active_id = _run_space.get() or _effective_active_id()
        row = None
        if active_id:
            row = _cached_row(conn, active_id)
        if row is None:
            row = conn.execute(_SQL + "ORDER BY w.id LIMIT 1").fetchone()
    elif isinstance(id_or_name, int) or str(id_or_name).isdigit():
        row = _cached_row(conn, int(id_or_name))
    else:
        keyword = str(id_or_name).strip()
        found = conn.execute("SELECT id FROM workspaces WHERE name=?", (keyword,)).fetchone()
        row = _cached_row(conn, int(found["id"])) if found else None
        if row is None:
            # 「默认」这类简称只允许唯一命中，避免歧义时乱切
            candidates = conn.execute(
                _SQL + "WHERE w.name LIKE ?", (f"%{keyword}%",)
            ).fetchall()
            if len(candidates) == 1:
                row = candidates[0]
    if row is None:
        raise SpaceError(f"空间不存在：{id_or_name}")
    if _run_space.get() and int(row["id"]) != _run_space.get():
        raise SpaceError("执行期间不能跨代码空间操作")
    stats = _index_stats([int(row["id"])]).get(int(row["id"]))
    return _row(row, _effective_active_id(), stats)



def active_space() -> dict[str, Any]:
    return get_space(None)


def space_root(id_or_name: int | str | None = None) -> Path:
    return Path(get_space(id_or_name)["root"])


def space_id(id_or_name: int | str | None = None) -> int:
    return int(get_space(id_or_name)["id"])


def create_space(
    name: str,
    root: str | Path,
    kind: str = "repo",
    note: str = "",
    activate: bool = True,
) -> dict[str, Any]:
    ensure()
    name = str(name or "").strip()
    if not name:
        name = Path(str(root)).name or "新空间"
    if len(name) > 80:
        raise SpaceError("空间名称过长（上限 80 字）")
    if kind not in KINDS:
        raise SpaceError(f"未知空间类型：{kind}（可选：{', '.join(KINDS)}）")
    resolved = validate_root(root)
    ts = _ts()
    conn = connection()
    if conn.execute("SELECT id FROM workspaces WHERE root_path=?", (str(resolved),)).fetchone():
        raise SpaceError(f"该目录已经是空间：{resolved}")
    if conn.execute("SELECT id FROM workspaces WHERE name=?", (name,)).fetchone():
        raise SpaceError(f"空间名称已存在：{name}")
    with transaction() as tx:
        if activate:
            tx.execute("UPDATE workspaces SET is_active=0")
        cur = tx.execute(
            "INSERT INTO workspaces(name,root_path,kind,note,is_active,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (name, str(resolved), kind, str(note or "")[:500], 1 if activate else 0, ts, ts),
        )
        ws_id = int(cur.lastrowid or 0)
        if activate:
            _remember(tx, ws_id)
    _invalidate_active()
    _invalidate_materials()
    return get_space(ws_id)


def activate_space(id_or_name: int | str) -> dict[str, Any]:
    ensure()
    space = get_space(id_or_name)
    with transaction() as tx:
        tx.execute("UPDATE workspaces SET is_active=0")
        tx.execute(
            "UPDATE workspaces SET is_active=1, updated_at=? WHERE id=?",
            (_ts(), space["id"]),
        )
        # is_active 与 last_space_id 一起写，保证两者不会出现「页头是 A、工具是 B」
        _remember(tx, space["id"])
    _invalidate_active()
    _invalidate_materials()
    return get_space(space["id"])



def update_space(
    id_or_name: int | str,
    name: str | None = None,
    kind: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    ensure()
    space = get_space(id_or_name)
    fields: dict[str, Any] = {}
    if name is not None:
        new_name = str(name).strip()
        if not new_name:
            raise SpaceError("空间名称不能为空")
        fields["name"] = new_name[:80]
    if kind is not None:
        if kind not in KINDS:
            raise SpaceError(f"未知空间类型：{kind}")
        fields["kind"] = kind
    if note is not None:
        fields["note"] = str(note)[:500]
    if not fields:
        return space
    fields["updated_at"] = _ts()
    assignments = ", ".join(f"{key}=?" for key in fields)
    with transaction() as tx:
        tx.execute(
            f"UPDATE workspaces SET {assignments} WHERE id=?",
            (*fields.values(), space["id"]),
        )
    _clear_row_cache()
    return get_space(space["id"])


def delete_space(id_or_name: int | str, drop_index: bool = True) -> dict[str, Any]:
    """删除空间注册；默认连带清掉它的索引，磁盘文件不动。"""
    ensure()
    space = get_space(id_or_name)
    conn = connection()
    total = conn.execute("SELECT COUNT(*) AS n FROM workspaces").fetchone()["n"]
    if total <= 1:
        raise SpaceError("至少要保留一个空间")
    with transaction() as tx:
        tx.execute("DELETE FROM workspaces WHERE id=?", (space["id"],))
        if space["active"]:
            nxt = tx.execute("SELECT id FROM workspaces ORDER BY id LIMIT 1").fetchone()
            if nxt:
                tx.execute("UPDATE workspaces SET is_active=1 WHERE id=?", (nxt["id"],))
                _remember(tx, int(nxt["id"]))
            else:
                _forget(tx)
        elif _last_id() == space["id"]:
            # 删的不是当前空间，但正好是「上次操作」记录 → 改记当前空间
            cur_row = tx.execute(
                "SELECT id FROM workspaces WHERE is_active=1 ORDER BY id LIMIT 1"
            ).fetchone()
            if cur_row:
                _remember(tx, int(cur_row["id"]))
            else:
                _forget(tx)
    _invalidate_active()
    _invalidate_materials()
    # 索引在本地 SQLite，单独清掉（与上面的业务库事务分开）
    if drop_index:
        try:
            with index_transaction() as ix:
                ix.execute("DELETE FROM code_chunks WHERE ws_id=?", (space["id"],))
                ix.execute("DELETE FROM code_files WHERE ws_id=?", (space["id"],))
                ix.execute("DELETE FROM kv WHERE key=?", (f"code_index_at:{space['id']}",))
        except Exception:
            pass
    return {"deleted": space, "active": active_space()}


def status(id_or_name: int | str | None = None) -> dict[str, Any]:
    """当前空间状态 + 全部空间清单，供页面和工具共用。"""
    ensure()
    space = get_space(id_or_name)
    return {
        "ws_id": space["id"],
        "name": space["name"],
        "root": space["root"],
        "kind": space["kind"],
        "kind_label": space["kind_label"],
        "active": space["active"],
        "files": space["files"],
        "chunks": space["chunks"],
        "indexed_at": space["indexed_at"],
        "last": last_space_info(),
        "spaces": list_spaces(),
    }
