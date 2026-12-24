"""代码空间：安全读取、分块、向量化索引与语义检索。

所有操作都相对当前 active 空间（或显式传入的 ``ws``）；索引数据按
``ws_id`` 隔离，同名文件在不同空间互不干扰。
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from workbench import spaces
from workbench.config import (
    CHUNK_LINES,
    CHUNK_OVERLAP,
    CODE_EXTENSIONS,
    IGNORED_DIRS,
    MAX_FILE_BYTES,
    settings,
)
from workbench.db import index_connection, index_kv_get, index_kv_set, index_transaction
from workbench.vectors import (
    cosine,
    keyword_bonus,
    provider,
    tokenize,
    vector_from_json,
    vector_to_json,
)


class PathDenied(PermissionError):
    pass


def safe_path(relative: str | Path, ws: int | str | None = None) -> Path:
    """把任意输入解析为指定空间内的绝对路径，越界直接拒绝。"""
    root = spaces.space_root(ws)
    candidate = Path(relative)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise PathDenied(f"无法解析路径：{exc}") from exc
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PathDenied(f"路径越出代码空间根目录：{root}") from exc
    return resolved


def rel_path(path: Path, ws: int | str | None = None) -> str:
    return str(path.resolve().relative_to(spaces.space_root(ws))).replace("\\", "/")


def is_indexable(path: Path) -> bool:
    if path.suffix.lower() not in CODE_EXTENSIONS:
        return False
    name = path.name.lower()
    if name.endswith((".min.js", ".min.css", ".lock")) or name.startswith("."):
        return False
    # 散落在业务目录里的第三方库文件（未压缩版 jquery 等）同样不进索引
    if name.startswith(("jquery", "bootstrap", "lodash", "angular.", "react-dom")):
        return False
    try:
        return path.is_file() and path.stat().st_size <= MAX_FILE_BYTES
    except OSError:
        return False


def iter_files(root: Path | None = None, ws: int | str | None = None) -> Iterator[Path]:
    base = (root or spaces.space_root(ws)).resolve()
    if not base.exists():
        return
    # 工作台自己的数据目录（含 db 与写代码备份）不参与索引，避免副本被检索到
    skip = {settings.db_path.parent.resolve()}
    for dirpath, dirnames, filenames in base.walk():  # Python 3.12+
        current = Path(dirpath).resolve()
        keep: list[str] = []
        for name in dirnames:
            if name in IGNORED_DIRS or name.startswith("."):
                continue
            if (current / name).resolve() in skip:
                continue
            keep.append(name)
        dirnames[:] = keep
        for filename in filenames:
            path = dirpath / filename
            if is_indexable(path):
                yield path


def resolve_read(relative: str, ws: int | str | None = None) -> dict[str, Any]:
    """只读路径解析：safe_path 约束 + 索引后缀兜底，返回绝对路径与空间元信息。"""
    root = spaces.space_root(ws)
    ws_id = spaces.space_id(ws)
    path = safe_path(relative, ws_id)
    if not path.is_file():
        # 用户常按项目根写相对路径（workbench/config.py），而空间根可能是上一层；
        # 用索引表做后缀匹配，找到唯一候选再解析，仍然受 safe_path 约束。
        needle = str(relative).replace("\\", "/").lstrip("/")
        row = index_connection().execute(
            "SELECT path FROM code_files WHERE ws_id=? AND (path=? OR path LIKE ?) "
            "ORDER BY LENGTH(path) LIMIT 1",
            (ws_id, needle, "%/" + needle),
        ).fetchone()
        if row:
            path = safe_path(row["path"], ws_id)
        else:
            raise FileNotFoundError(
                f"文件不存在：{relative}（试试完整相对路径，如 py-agent-shell/workbench/config.py）"
            )
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("文件过大，已跳过")
    return {"path": path, "rel": rel_path(path, ws_id), "root": root, "ws_id": ws_id}


def read_file(
    relative: str,
    start: int = 1,
    end: int = 0,
    ws: int | str | None = None,
) -> dict[str, Any]:
    """读取空间内单个文件（可按行切片）。"""
    info = resolve_read(relative, ws)
    path, ws_id = info["path"], info["ws_id"]
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise RuntimeError(f"读取失败：{exc}") from exc
    lines = text.splitlines()
    lo = max(1, int(start))
    hi = int(end) if int(end) > 0 else len(lines)
    # 单次最多 200 行：控制 output 体积在模型上下文与 16000 字截断线以内，
    # 避免正文被 offload 到 artifact 文件后模型反而读不到内容。
    hi = min(hi, lo + 200, len(lines))
    body = "\n".join(
        f"{i:>5} | {lines[i - 1]}" for i in range(lo, hi + 1)
    )
    return {
        "path": info["rel"],
        "total_lines": len(lines),
        "start_line": lo,
        "end_line": hi,
        "content": body,
        "raw": "\n".join(lines[lo - 1:hi]),
        "root": str(info["root"]),
        "ws_id": ws_id,
    }


def preview_file(relative: str, ws: int | str | None = None) -> dict[str, Any]:
    """整文件预览：不受 read_file 的 200 行上下文限制，供页面渲染 md / 高亮代码。"""
    info = resolve_read(relative, ws)
    path, ws_id = info["path"], info["ws_id"]
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"读取失败：{exc}") from exc
    if b"\x00" in data[:4096]:
        raise ValueError("二进制文件，不支持预览")
    text = data.decode("utf-8", errors="replace")
    return {
        "path": info["rel"],
        "root": str(info["root"]),
        "ws_id": ws_id,
        "size": len(data),
        "raw": text,
        "total_lines": len(text.splitlines()),
        "ext": path.suffix.lower().lstrip("."),
    }


def chunk_text(text: str) -> list[tuple[int, int, str]]:
    lines = text.splitlines()
    if not lines:
        return []
    chunks: list[tuple[int, int, str]] = []
    step = max(1, CHUNK_LINES - CHUNK_OVERLAP)
    for start in range(0, len(lines), step):
        end = min(start + CHUNK_LINES, len(lines))
        body = "\n".join(lines[start:end]).strip()
        if body:
            chunks.append((start + 1, end, body))
        if end >= len(lines):
            break
    return chunks


def file_digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()


def _index_one(rel: str, path: Path, ws_id: int) -> int:
    """索引单个文件，返回片段数。写代码后用它同步。"""
    embed = provider()
    text = path.read_text(encoding="utf-8", errors="replace")
    chunks = chunk_text(text)
    stat = path.stat()
    rows = [
        (ws_id, rel, start, end, body, vector_to_json(embed.embed(f"{rel}\n{body}")), 1.0)
        for start, end, body in chunks
    ]
    with index_transaction() as tx:
        tx.execute("DELETE FROM code_chunks WHERE ws_id=? AND path=?", (ws_id, rel))
        tx.executemany(
            "INSERT INTO code_chunks(ws_id,path,start_line,end_line,content,vector,norm) "
            "VALUES(?,?,?,?,?,?,?)",
            rows,
        )
        tx.execute(
            "INSERT INTO code_files(ws_id,path,mtime,size,lang,chunk_count) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(ws_id,path) DO UPDATE SET mtime=excluded.mtime,size=excluded.size,"
            "lang=excluded.lang,chunk_count=excluded.chunk_count",
            (ws_id, rel, stat.st_mtime, stat.st_size, path.suffix.lower(), len(rows)),
        )
    return len(rows)


def reindex_file(relative: str, ws: int | str | None = None) -> dict[str, Any]:
    """写/改文件后重建该文件的索引；删文件后清掉它的索引。"""
    ws_id = spaces.space_id(ws)
    path = safe_path(relative, ws_id)
    if not path.is_file():
        with index_transaction() as tx:
            tx.execute("DELETE FROM code_chunks WHERE ws_id=? AND path=?", (ws_id, relative))
            tx.execute("DELETE FROM code_files WHERE ws_id=? AND path=?", (ws_id, relative))
        return {"path": relative, "chunks": 0, "removed": True}
    if not is_indexable(path):
        # 隐藏文件 / 非文本扩展名不进索引，和全量扫描保持同一套规则
        with index_transaction() as tx:
            tx.execute("DELETE FROM code_chunks WHERE ws_id=? AND path=?", (ws_id, relative))
            tx.execute("DELETE FROM code_files WHERE ws_id=? AND path=?", (ws_id, relative))
        return {"path": relative, "chunks": 0, "skipped": True}
    return {"path": relative, "chunks": _index_one(relative, path, ws_id), "removed": False}


def index_codebase(force: bool = False, ws: int | str | None = None) -> dict[str, Any]:
    """增量索引：只处理新增或 mtime 变化的文件。

    每 100 个文件把进度写进 kv（``code_index_progress:{ws_id}``），页面 / CLI
    能随时看到「索引到第几个、还剩多少」；单个文件失败只跳过不中断整轮。
    """
    ws_id = spaces.space_id(ws)
    root = spaces.space_root(ws_id)
    indexed_files = 0
    indexed_chunks = 0
    skipped = 0
    failed = 0
    conn = index_connection()
    # 先统计本轮要过一遍的文件总数，用于进度与「是否完整」判断
    total = 0
    for _ in iter_files(root=root):
        total += 1
        if total >= 200000:
            break
    for i, path in enumerate(iter_files(root=root), start=1):
        try:
            stat = path.stat()
            rel = rel_path(path, ws_id)
        except (OSError, ValueError):
            skipped += 1
            continue
        old = conn.execute(
            "SELECT mtime,size FROM code_files WHERE ws_id=? AND path=?", (ws_id, rel)
        ).fetchone()
        if not force and old and abs(old["mtime"] - stat.st_mtime) < 1e-6 and old["size"] == stat.st_size:
            skipped += 1
        else:
            try:
                indexed_chunks += _index_one(rel, path, ws_id)
                indexed_files += 1
            except Exception:
                # 单文件失败（读不到 / 向量化 / 写库抖动）只跳过它，绝不让整轮
                # 全量索引半途中断——历史上 lims-job-service 只索引到 84 个文件
                # 就是这种中断留下的残局。
                failed += 1
        if i % 100 == 0 or i == total:
            try:
                index_kv_set(f"code_index_progress:{ws_id}", json.dumps({
                    "done": i, "total": total,
                    "indexed": indexed_files, "failed": failed,
                }, ensure_ascii=False))
            except Exception:
                pass

    # 清掉已删除文件的 chunk（只清理本空间）
    known = {rel_path(p, ws_id) for p in iter_files(root=root)}
    stale = [
        row["path"]
        for row in conn.execute(
            "SELECT path FROM code_files WHERE ws_id=?", (ws_id,)
        ).fetchall()
        if row["path"] not in known
    ]
    if stale:
        with index_transaction() as tx:
            tx.executemany(
                "DELETE FROM code_chunks WHERE ws_id=? AND path=?", [(ws_id, p) for p in stale]
            )
            tx.executemany(
                "DELETE FROM code_files WHERE ws_id=? AND path=?", [(ws_id, p) for p in stale]
            )

    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    index_kv_set(f"code_index_at:{ws_id}", ts)
    index_kv_set("code_index_provider", provider().name)
    try:  # 索引变了 → 材料缓存（文件/片段/工具统计）失效
        from workbench import materials

        materials.invalidate()
    except Exception:
        pass
    return {
        "indexed_files": indexed_files,
        "indexed_chunks": indexed_chunks,
        "skipped_files": skipped,
        "failed_files": failed,
        "removed_files": len(stale),
        "total_files": total,
        "provider": provider().name,
        "root": str(root),
        "ws_id": ws_id,
        "indexed_at": ts,
        "status": status(ws_id),
    }


_PROBE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,40}|[\u4e00-\u9fff]{2,}")


def _probe_tokens(query: str, limit: int = 5) -> list[str]:
    """从查询里挑几个能用来粗筛的较长词。

    `vectors.tokenize` 会切出单字和双字，用来做 SQL LIKE 太泛（一个「测」字能命中
    半个仓库），这里只取英文标识符和 2 字以上的中文片段，中文长句再切 4 字窗。
    """
    out: list[str] = []
    for part in _PROBE_RE.findall(query or ""):
        if part[0].isascii():
            out.append(part)
        elif len(part) <= 6:
            out.append(part)
        else:
            out += [part[i:i + 4] for i in range(0, len(part) - 3, 2)]
    seen: set[str] = set()
    uniq = [w for w in out if not (w.lower() in seen or seen.add(w.lower()))]
    return uniq[:limit]


def search(
    query: str,
    top_k: int = 8,
    path_filter: str = "",
    ws: int | str | None = None,
) -> list[dict[str, Any]]:
    if not (query or "").strip():
        return []
    ws_id = spaces.space_id(ws)
    if not status(ws_id)["chunks"]:
        index_codebase(ws=ws_id)
    qvec = provider().embed(query)
    like = f"%{path_filter.strip()}%" if path_filter.strip() else None

    # 先把上万条 chunk 粗筛到几百条，再算余弦。
    # 早先的写法是 `SELECT content, vector FROM code_chunks WHERE ws_id=?` 全量拉，
    # 一万多条、每条几 KB，走远程 MySQL 要 90 秒——页面和 agent 都会卡死在这里。
    base = "SELECT path,start_line,end_line,content,vector FROM code_chunks WHERE ws_id=?"
    picked: dict[tuple[str, int], Any] = {}
    for token in _probe_tokens(query, limit=3):
        sql = base + " AND content LIKE ?"
        params: list[Any] = [ws_id, f"%{token}%"]
        if like:
            sql += " AND path LIKE ?"
            params.append(like)
        sql += " LIMIT 200"
        try:
            chunk = index_connection().execute(sql, tuple(params)).fetchall()
        except Exception:
            chunk = []
        for row in chunk:
            picked[(row["path"], int(row["start_line"]))] = row
        if len(picked) >= 400:
            break
    rows = list(picked.values())

    if not rows:
        # 粗筛一个都没命中（查询里全是生僻词 / 只给了路径）时，取前 300 条兜底，
        # 保证还能按向量相似度给点结果，而不是直接返回空。
        sql = base + (" AND path LIKE ?" if like else "") + " ORDER BY path LIMIT 300"
        rows = index_connection().execute(sql, ((ws_id, like) if like else (ws_id,))).fetchall()

    scored: list[tuple[float, Any]] = []
    for row in rows:
        score = cosine(qvec, vector_from_json(row["vector"]))
        score += keyword_bonus(query, row["content"])
        score += keyword_bonus(query, row["path"]) * 0.5
        if score > 0.01:
            scored.append((score, row))
    scored.sort(key=lambda pair: -pair[0])
    top_k = max(1, min(int(top_k), 50))
    return [
        {
            "path": row["path"],
            "start_line": row["start_line"],
            "end_line": row["end_line"],
            "score": round(score, 4),
            "snippet": row["content"][:900],
        }
        for score, row in scored[:top_k]
    ]


def glob_files(pattern: str = "*", limit: int = 80, ws: int | str | None = None) -> list[dict[str, Any]]:
    """按子串/通配符列文件：优先走 ``code_files`` 索引表（毫秒级），
    索引命中为空时受控扫盘兜底（带时间预算），避免索引不完整时「找不到文件」。

    以前是 ``iter_files`` 全量扫盘：大仓库上一次 ``code_glob`` 要 3 分钟，模型
    反复调就把整次运行卡死；但纯走索引又会在索引缺文件时漏结果。折中：
    索引命中就返回；命中为 0 且给了具体 pattern 时，用带预算的扫盘补一次。
    """
    ws_id = spaces.space_id(ws)
    raw = (pattern or "*").strip()
    # 把通配符翻译成 SQL LIKE：* → %、? → _，其余按子串匹配。
    # 之前是把 * 直接去掉（`Tb*.java` → `tb.java`），导致 `%tb.java%` 匹配不到
    # `TbAction.java`，code_glob 对大仓里「前缀*后缀」这类模式返回 0。
    low = raw.lower()
    has_wild = ("*" in raw) or ("?" in raw)
    like_pat = low.replace("*", "%").replace("?", "_")
    like = f"%{like_pat}%" if not like_pat.startswith("%") else like_pat
    if not like.endswith("%"):
        like += "%"
    conn = index_connection()
    matches: list[dict[str, Any]] = []

    # 1) 走索引表
    sql = "SELECT path, size, lang FROM code_files WHERE ws_id=?"
    args: list[Any] = [ws_id]
    if like:
        sql += " AND LOWER(path) LIKE ?"
        args.append(like)
    sql += " ORDER BY path LIMIT ?"
    args.append(max(1, int(limit)))
    for row in conn.execute(sql, tuple(args)).fetchall():
        matches.append(
            {"path": row["path"], "size": int(row["size"] or 0),
             "ext": (row["lang"] or Path(row["path"]).suffix.lower())}
        )

    # 2) 索引命中为空 + 有具体 pattern → 受控扫盘兜底（时间预算 3s，结果上限=limit）
    needle = low.replace("*", "").replace("?", "").strip()
    if not matches and needle:
        import time as _t
        deadline = _t.monotonic() + 3.0
        # iter_files 已正确剪枝 IGNORED_DIRS / 隐藏目录，比 rglob 快一个量级
        for path in iter_files(ws=ws_id):
            if _t.monotonic() > deadline or len(matches) >= int(limit):
                break
            rel = rel_path(path, ws_id)
            if has_wild:
                # 有通配符时用 fnmatch 语义，避免「tb.java」这种去星子串漏配
                import fnmatch
                if not fnmatch.fnmatch(rel.lower(), low):
                    continue
            elif needle not in rel.lower():
                continue
            matches.append(
                {"path": rel, "size": path.stat().st_size, "ext": path.suffix.lower()}
            )
    return matches


def grep(query: str, limit: int = 30, ws: int | str | None = None) -> list[dict[str, Any]]:
    """字面子串检索，作为向量检索的确定性补充。

    走已建好的 ``code_chunks`` 索引（远程 MySQL 上 60~200ms）。以前是遍历
    文件系统逐个读文件：本机 1.4 万个文件要 10 秒以上，页面直接卡死。
    代价是只能搜到已索引的文件，与 ``outline`` / ``code_search`` 口径一致。
    """
    needle = (query or "").strip().lower()
    if not needle:
        return []
    ws_id = spaces.space_id(ws)
    rows = index_connection().execute(
        "SELECT path, start_line, content FROM code_chunks "
        "WHERE ws_id=? AND content LIKE ? ORDER BY path, start_line LIMIT ?",
        (ws_id, f"%{needle}%", max(1, limit) * 4),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        base = int(row["start_line"] or 1)
        for offset, line in enumerate(str(row["content"] or "").splitlines()):
            if needle in line.lower():
                out.append(
                    {"path": row["path"], "line": base + offset, "text": line.strip()[:220]}
                )
                if len(out) >= limit:
                    return out
    return out


def outline(limit: int = 200, ws: int | str | None = None) -> dict[str, Any]:
    """给页面用的代码空间概览。

    只读**已索引**的文件清单，不扫盘：`glob_files` 那种走文件系统的做法在
    大仓库上要十几秒，页面一打开就卡住，而且和「已索引文件数」对不上。
    """
    ws_id = spaces.space_id(ws)
    conn = index_connection()
    rows = conn.execute(
        "SELECT path, size, lang FROM code_files WHERE ws_id=? ORDER BY path", (ws_id,)
    ).fetchall()
    by_ext: dict[str, int] = {}
    by_dir: dict[str, int] = {}
    for row in rows:
        ext = row["lang"] or "(无扩展名)"
        by_ext[ext] = by_ext.get(ext, 0) + 1
        top = row["path"].split("/", 1)[0]
        by_dir[top] = by_dir.get(top, 0) + 1
    sample = [
        {"path": r["path"], "size": int(r["size"] or 0), "ext": r["lang"] or ""}
        for r in rows[:limit]
    ]
    return {
        "root": str(spaces.space_root(ws_id)),
        "ws_id": ws_id,
        "file_count": len(rows),
        "by_ext": dict(sorted(by_ext.items(), key=lambda kv: -kv[1])[:12]),
        "by_dir": dict(sorted(by_dir.items(), key=lambda kv: -kv[1])[:12]),
        "sample": sample,
    }


def indexed_files(pattern: str = "*", limit: int = 80, ws: int | str | None = None) -> list[dict[str, Any]]:
    """已索引文件清单（数据库查询，不扫盘），供页面文件筛选使用。"""
    ws_id = spaces.space_id(ws)
    needle = (pattern or "*").replace("*", "")
    rows = index_connection().execute(
        "SELECT path, size, lang FROM code_files WHERE ws_id=? AND path LIKE ? "
        "ORDER BY path LIMIT ?",
        (ws_id, f"%{needle}%", limit),
    ).fetchall()
    return [
        {"path": r["path"], "size": int(r["size"] or 0), "ext": r["lang"] or ""}
        for r in rows
    ]


def status(ws: int | str | None = None) -> dict[str, Any]:
    space = spaces.status(ws)
    space["provider"] = index_kv_get("code_index_provider", "")
    space["external_db"] = settings.external_db_url or "(未配置)"
    return space
