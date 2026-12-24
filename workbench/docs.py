"""文档空间：语义分块、目录索引、按节读取与检索。

背景见 ``docs/super-harness-design.md`` §6（D 线）。核心主张：文档不该整篇塞进
system prompt，而应作为**可寻址资源**——先给目录（``doc_toc``），再按需取节
（``doc_section``），不确定位置时检索（``doc_search``）。

分块按 Markdown 标题层级进行，**代码块与表格不切开**；索引增量更新，落
``workbench.db`` 的 ``doc_files`` / ``doc_chunks``，不新建存储、不引依赖。

v1 检索只做 BM25 + 标题加权（标题命中 ×1.8）。向量混合留了接口位：等文档
embedding 通道接入后再与余弦分数融合，不在这一步引入模型调用。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from workbench import docextract, spaces
from workbench.codebase import PathDenied
from workbench.config import (
    DOC_MAX_BYTES,
    IGNORED_DIRS,
    PROJECT_ROOT,
    settings,
)
from workbench.db import index_connection, index_kv_get, index_kv_set, index_transaction
from workbench.tokens import estimate_tokens, truncate_to_tokens
from workbench.vectors import tokenize

HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)\s*#*\s*$")
FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
REF_RE = re.compile(
    r"([A-Za-z0-9_][A-Za-z0-9_\-./\\]*\.(?:py|pyi|md|markdown|js|jsx|ts|tsx|java|kt|go|rs|"
    r"json|ya?ml|toml|sql|sh|bash|ps1|html|css)):(\d+)"
)

_BM25_K1 = 1.2
_BM25_B = 0.75
_TITLE_BOOST = 0.8  # 命中标题时最多放大到 1.8 倍


def doc_root(ws: int | str | None = None) -> Path:
    """文档空间根目录 = 当前工作空间根目录。

    显式设置 ``WORKBENCH_DOC_ROOT`` 时固定为该目录（不随空间切换），
    便于「代码一个空间、文档单独一个目录」的用法。
    """
    if settings.doc_root_pinned:
        return settings.doc_root
    return spaces.space_root(ws)


def ws_id_of(ws: int | str | None = None) -> int:
    return spaces.space_id(ws)


@dataclass(slots=True)
class Section:
    """一个语义块：标题 + 该标题下到下一个标题之间的内容。"""

    level: int
    heading: str
    heading_path: tuple[str, ...]
    start_line: int
    end_line: int
    content: str
    kind: str = "prose"


# ---------------------------------------------------------------------------
# 分块
# ---------------------------------------------------------------------------


def _strip_front_matter(lines: list[str]) -> tuple[list[str], int]:
    """去掉 YAML front-matter，返回 (正文行, 已消费的行数)。"""
    if not lines or lines[0].strip() != "---":
        return lines, 0
    for i in range(1, min(len(lines), 60)):
        if lines[i].strip() in ("---", "..."):
            return lines[i + 1:], i + 1
    return lines, 0


def _kind_of(lines: list[str]) -> str:
    fenced = sum(1 for line in lines if FENCE_RE.match(line.strip()))
    table = sum(1 for line in lines if line.strip().startswith("|"))
    if fenced >= 2:
        return "code"
    if table >= 2:
        return "table"
    return "prose"


def split_sections(text: str) -> list[Section]:
    """按 Markdown 标题切分；围栏代码块内的 ``#`` 不当作标题。"""
    raw_lines = text.splitlines()
    body, offset = _strip_front_matter(raw_lines)
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []

    cur_start = 0
    cur_level = 0
    cur_heading = ""
    cur_path: tuple[str, ...] = ()
    fence: str | None = None

    def flush(end_idx: int) -> None:
        block = body[cur_start:end_idx]
        content = "\n".join(block).strip("\n")
        if not content.strip():
            return
        sections.append(
            Section(
                level=cur_level,
                heading=cur_heading,
                heading_path=cur_path,
                start_line=cur_start + offset + 1,
                end_line=max(cur_start + offset + 1, end_idx + offset),
                content=content,
                kind=_kind_of(block),
            )
        )

    for i, line in enumerate(body):
        stripped = line.strip()
        inside_fence = fence is not None
        if not inside_fence and FENCE_RE.match(stripped):
            fence = stripped[:3]
            continue
        if inside_fence:
            if stripped.startswith(fence or ""):
                fence = None
            continue
        match = HEADING_RE.match(line)
        if not match:
            continue
        flush(i)
        level = len(match.group(1))
        heading = match.group(2).strip()
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, heading))
        cur_start = i
        cur_level = level
        cur_heading = heading
        cur_path = tuple(item[1] for item in stack)

    flush(len(body))
    return sections


def _split_oversized(section: Section, max_tokens: int) -> list[str]:
    """把超预算的块按段落边界再切；围栏代码块与表格内部不切。"""
    lines = section.content.splitlines()
    pieces: list[str] = []
    buf: list[str] = []
    used = 0
    fence: str | None = None
    prev_table = False

    for line in lines:
        stripped = line.strip()
        inside_fence = fence is not None
        is_table = stripped.startswith("|")

        buf.append(line)
        used += estimate_tokens(line) + 1

        at_boundary = (
            not inside_fence
            and fence is None
            and not stripped
            and not prev_table
            and used >= max_tokens
        )
        if at_boundary:
            pieces.append("\n".join(buf).rstrip())
            buf = []
            used = 0

        if not inside_fence and FENCE_RE.match(stripped):
            fence = stripped[:3]
        elif inside_fence and stripped.startswith(fence or ""):
            fence = None
        prev_table = is_table

    if buf and "".join(buf).strip():
        pieces.append("\n".join(buf).rstrip())

    # 合并过短的碎片，避免出现只有一行的块
    merged: list[str] = []
    for piece in pieces:
        if merged and estimate_tokens(piece) < 60:
            merged[-1] = merged[-1] + "\n\n" + piece
        else:
            merged.append(piece)
    return [p for p in merged if p.strip()]


def expand_sections(sections: list[Section], max_tokens: int) -> list[Section]:
    """把超长块展开成多个同标题的块，保持标题路径不变。"""
    out: list[Section] = []
    for section in sections:
        if estimate_tokens(section.content) <= max_tokens:
            out.append(section)
            continue
        for piece in _split_oversized(section, max_tokens):
            out.append(
                Section(
                    level=section.level,
                    heading=section.heading,
                    heading_path=section.heading_path,
                    start_line=section.start_line,
                    end_line=section.end_line,
                    content=piece,
                    kind=section.kind,
                )
            )
    return out


def _summary(content: str, limit: int = 28) -> str:
    """取正文第一句做目录摘要；跳过标题、表格行、引用与围栏，避免摘要变成符号噪声。"""
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or HEADING_RE.match(stripped):
            continue
        if stripped.startswith(("|", "```", "~~~", ">", "<!--")):
            continue
        if stripped.startswith(("-", "*", "+")):
            stripped = stripped.lstrip("-*+ ").strip()
            if not stripped:
                continue
        cut = re.split(r"[。！？.!?]\s*", stripped, maxsplit=1)[0].strip()
        return cut[:limit] if len(cut) <= limit else cut[:limit].rstrip() + "…"
    return ""


# ---------------------------------------------------------------------------
# 索引
# ---------------------------------------------------------------------------


# 文档扫描额外跳过的目录：它们是界面/资源而不是文档，索引进来只会污染检索
_DOC_SKIP_DIRS = frozenset({"static", "templates", "public", "assets", "uploads"})


def iter_docs(root: Path | None = None) -> Iterator[Path]:
    base = (root or doc_root()).resolve()
    if not base.exists():
        return
    for dirpath, dirnames, filenames in base.walk():
        dirnames[:] = [
            d for d in dirnames
            if d not in IGNORED_DIRS and d not in _DOC_SKIP_DIRS and not d.startswith(".")
        ]
        for filename in filenames:
            path = dirpath / filename
            if path.suffix.lower() not in (docextract.SCAN_EXTS | docextract.WORD_LEGACY_EXTS):
                continue
            # Office 的 ~$xxx.docx 是打开时的锁文件，不是文档
            if filename.startswith("~$") or filename.startswith(".~"):
                continue
            try:
                if path.is_file() and path.stat().st_size <= DOC_MAX_BYTES:
                    yield path
            except OSError:
                continue


def index_docs(force: bool = False, ws: int | str | None = None) -> dict[str, Any]:
    """增量索引**当前工作空间**的文档（md / txt / rst / docx / html / pdf）。

    每个空间各一份索引，互不干扰；切换空间后看到的目录与检索结果只属于该空间。
    """
    conn = index_connection()
    ws_id = ws_id_of(ws)
    root = doc_root(ws_id)
    indexed_files = indexed_chunks = skipped = 0
    total_tokens = 0
    unsupported: list[dict[str, str]] = []
    indexed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for path in iter_docs(root):
        try:
            stat = path.stat()
            rel = str(path.relative_to(root)).replace("\\", "/")
        except (OSError, ValueError):
            skipped += 1
            continue

        old = conn.execute(
            "SELECT mtime,size,digest FROM doc_files WHERE ws_id=? AND path=?",
            (ws_id, rel),
        ).fetchone()
        if (
            not force
            and old
            and abs(old["mtime"] - stat.st_mtime) < 1e-6
            and old["size"] == stat.st_size
        ):
            skipped += 1
            continue

        try:
            parsed = docextract.extract(path)
        except docextract.UnsupportedDocument as exc:
            unsupported.append({"path": rel, "reason": str(exc)})
            continue
        except OSError:
            skipped += 1
            continue

        text = parsed.text
        if not text.strip():
            skipped += 1
            continue

        digest = hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()
        if not force and old and old["digest"] == digest:
            with index_transaction() as tx:
                tx.execute(
                    "UPDATE doc_files SET mtime=?, size=?, doc_type=? WHERE ws_id=? AND path=?",
                    (stat.st_mtime, stat.st_size, parsed.kind, ws_id, rel),
                )
            skipped += 1
            continue

        chunks = expand_sections(split_sections(text), settings.doc_chunk_tokens)
        rows: list[tuple[Any, ...]] = []
        file_tokens = 0
        for ord_, section in enumerate(chunks):
            tokens = estimate_tokens(section.content)
            file_tokens += tokens
            rows.append(
                (
                    ws_id, rel, ord_, section.level, section.heading,
                    json.dumps(list(section.heading_path), ensure_ascii=False),
                    section.start_line, section.end_line, section.content,
                    tokens, section.kind, _summary(section.content),
                )
            )

        with index_transaction() as tx:
            tx.execute("DELETE FROM doc_chunks WHERE ws_id=? AND path=?", (ws_id, rel))
            tx.executemany(
                "INSERT INTO doc_chunks(ws_id,path,ord,level,heading,heading_path,start_line,"
                "end_line,content,token_count,kind,summary) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            tx.execute(
                "INSERT INTO doc_files(ws_id,path,doc_type,mtime,size,digest,chunk_count,"
                "token_count,indexed_at) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(ws_id,path) DO UPDATE SET "
                "doc_type=excluded.doc_type,mtime=excluded.mtime,size=excluded.size,"
                "digest=excluded.digest,chunk_count=excluded.chunk_count,"
                "token_count=excluded.token_count,indexed_at=excluded.indexed_at",
                (
                    ws_id, rel, parsed.kind, stat.st_mtime, stat.st_size, digest,
                    len(rows), file_tokens, indexed_at,
                ),
            )
        indexed_files += 1
        indexed_chunks += len(rows)
        total_tokens += file_tokens

    known = {str(path.relative_to(root)).replace("\\", "/") for path in iter_docs(root)}
    stale = [
        row["path"]
        for row in conn.execute(
            "SELECT path FROM doc_files WHERE ws_id=?", (ws_id,)
        ).fetchall()
        if row["path"] not in known
    ]
    if stale:
        with index_transaction() as tx:
            tx.executemany(
                "DELETE FROM doc_chunks WHERE ws_id=? AND path=?",
                [(ws_id, p) for p in stale],
            )
            tx.executemany(
                "DELETE FROM doc_files WHERE ws_id=? AND path=?",
                [(ws_id, p) for p in stale],
            )

    if indexed_files:
        index_kv_set(f"doc_index_at:{ws_id}", indexed_at)
    index_kv_set(f"doc_index_root:{ws_id}", str(root))
    return {
        "indexed_files": indexed_files,
        "indexed_chunks": indexed_chunks,
        "skipped_files": skipped,
        "removed_files": len(stale),
        "tokens": total_tokens,
        "unsupported": unsupported[:20],
        "unsupported_count": len(unsupported),
        "ws_id": ws_id,
        "space": spaces.get_space(ws_id)["name"],
        "root": str(root),
        "indexed_at": indexed_at,
        "status": status(ws_id),
    }


def status(ws: int | str | None = None) -> dict[str, Any]:
    conn = index_connection()
    ws_id = ws_id_of(ws)
    files = conn.execute(
        "SELECT COUNT(*) AS n FROM doc_files WHERE ws_id=?", (ws_id,)
    ).fetchone()["n"]
    row = conn.execute(
        "SELECT COUNT(*) AS chunks, COALESCE(SUM(token_count),0) AS tokens "
        "FROM doc_chunks WHERE ws_id=?",
        (ws_id,),
    ).fetchone()
    by_kind = {
        item["kind"]: item["n"]
        for item in conn.execute(
            "SELECT kind, COUNT(*) AS n FROM doc_chunks WHERE ws_id=? "
            "GROUP BY kind ORDER BY n DESC",
            (ws_id,),
        ).fetchall()
    }
    by_type = {
        (item["doc_type"] or "text"): item["n"]
        for item in conn.execute(
            "SELECT doc_type, COUNT(*) AS n FROM doc_files WHERE ws_id=? GROUP BY doc_type",
            (ws_id,),
        ).fetchall()
    }
    return {
        "files": files,
        "chunks": row["chunks"],
        "tokens": row["tokens"],
        "by_kind": by_kind,
        "by_type": by_type,
        "indexed_at": index_kv_get(f"doc_index_at:{ws_id}", ""),
        "root": str(doc_root(ws_id)),
        "ws_id": ws_id,
        "space": spaces.get_space(ws_id)["name"],
        "follows_space": not settings.doc_root_pinned,
        "formats": sorted(ext.lstrip(".") for ext in docextract.SCAN_EXTS),
    }


# ---------------------------------------------------------------------------
# 文档清单
# ---------------------------------------------------------------------------


def list_docs(ws: int | str | None = None) -> list[dict[str, Any]]:
    """已索引文档清单：路径、格式、节数、token、索引时间，按 token 降序。"""
    rows = index_connection().execute(
        "SELECT path, doc_type, chunk_count, token_count, indexed_at FROM doc_files "
        "WHERE ws_id=? ORDER BY token_count DESC, path",
        (ws_id_of(ws),),
    ).fetchall()
    return [
        {
            "path": row["path"],
            "name": Path(row["path"]).name,
            "doc_type": row["doc_type"] or docextract.label_of(Path(row["path"])),
            "sections": row["chunk_count"],
            "tokens": row["token_count"],
            "indexed_at": row["indexed_at"],
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------


def _resolve_doc(doc: str, ws: int | str | None = None) -> tuple[str, Path]:
    """把输入解析为 (相对路径, 绝对路径)，越界拒绝，可回退到索引后缀匹配。"""
    raw = (doc or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("缺少文档路径")
    root = doc_root(ws)
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise PathDenied(f"路径越出文档根目录：{root}") from exc
    if resolved.is_file():
        return str(resolved.relative_to(root)).replace("\\", "/"), resolved

    needle = raw.replace("\\", "/").lstrip("/")
    row = index_connection().execute(
        "SELECT path FROM doc_files WHERE ws_id=? AND (path=? OR path LIKE ?) "
        "ORDER BY LENGTH(path) LIMIT 1",
        (ws_id_of(ws), needle, "%/" + needle),
    ).fetchone()
    if row:
        return row["path"], (root / row["path"]).resolve()
    raise FileNotFoundError(f"文档不存在：{doc}（先运行 wb.cmd docs index）")


def _rows_of(rel: str, ws: int | str | None = None) -> list[Any]:
    return index_connection().execute(
        "SELECT ord,level,heading,heading_path,start_line,end_line,content,token_count,"
        "kind,summary FROM doc_chunks WHERE ws_id=? AND path=? ORDER BY ord",
        (ws_id_of(ws), rel),
    ).fetchall()


def _path_of(row: Any) -> tuple[str, ...]:
    try:
        return tuple(json.loads(row["heading_path"]))
    except (ValueError, TypeError):
        return ()


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------


def _fallback_read(rel: str, ws: int | str | None = None) -> str | None:
    """文档空间未索引时，直接读文件内容兜底（限文本类，最多 8000 行）。

    代码空间和文档空间往往同一个根目录，.md/.txt 也在代码索引里；但文档
    索引（doc_chunks）默认没建，doc_toc/doc_section 会报「尚未索引」，模型
    只能反复空转。这里回退为按文件系统读原文，让文档工具始终可用。
    """
    root = doc_root(ws)
    path = root / rel
    if not path.is_file():
        return None
    suffix = path.suffix.lower()
    if suffix not in (".md", ".txt", ".rst", ".markdown", ".mdx"):
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.splitlines()
    if len(lines) > 8000:
        lines = lines[:8000]
    return "\n".join(lines)


def toc(doc: str, max_entries: int = 80, ws: int | str | None = None) -> dict[str, Any]:
    """返回文档目录：每节标题、层级、token 数、行号范围、一句话摘要。"""
    rel, _ = _resolve_doc(doc, ws)
    rows = _rows_of(rel, ws)
    if not rows:
        # 未索引时回退：直接读原文，按 markdown 标题切出「伪目录」返回，
        # 让 doc_toc 也能给模型一份可用的章节清单，而不是直接报错。
        raw = _fallback_read(rel, ws)
        if raw is None:
            raise ValueError(f"文档尚未索引：{rel}（先运行 wb.cmd docs index）")
        headings: list[str] = []
        for line in raw.splitlines():
            m = re.match(r"^(#{1,6})\s+(.*)$", line.strip())
            if m:
                headings.append(f"{'  ' * (len(m.group(1)) - 1)}{m.group(2).strip()}")
        entries = [
            {"level": 1, "heading": h.strip(), "tokens": 0,
             "start_line": 0, "end_line": 0, "summary": "", "kind": "md"}
            for h in headings[:max_entries]
        ]
        return {
            "doc": rel,
            "title": Path(rel).stem,
            "tokens": estimate_tokens(raw),
            "chunks": 1,
            "entries": entries,
            "truncated": len(headings) > max_entries,
            "hidden": max(0, len(headings) - max_entries),
            "_fallback": True,
        }

    entries: list[dict[str, Any]] = []
    by_key: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in rows:
        key = _path_of(row)
        existing = by_key.get(key)
        if existing is not None:
            existing["tokens"] += row["token_count"]
            existing["end_line"] = row["end_line"]
            continue
        entry = {
            "level": row["level"],
            "heading": row["heading"] or "(文档开头)",
            "tokens": row["token_count"],
            "start_line": row["start_line"],
            "end_line": row["end_line"],
            "summary": row["summary"],
            "kind": row["kind"],
        }
        by_key[key] = entry
        entries.append(entry)

    total = sum(row["token_count"] for row in rows)
    truncated = len(entries) > max_entries
    return {
        "doc": rel,
        "title": next((e["heading"] for e in entries if e["level"] > 0), Path(rel).stem),
        "tokens": total,
        "chunks": len(rows),
        "entries": entries[:max_entries],
        "truncated": truncated,
        "hidden": max(0, len(entries) - max_entries),
    }


def render_toc(result: dict[str, Any]) -> str:
    lines = [
        f"{result['doc']} · {len(result['entries'])} 节 · 约 {result['tokens']} token",
    ]
    for entry in result["entries"]:
        indent = "  " * max(0, entry["level"] - 1)
        summary = f"　{entry['summary']}" if entry["summary"] else ""
        lines.append(f"{indent}{entry['heading']}　~{entry['tokens']}t{summary}")
    if result["truncated"]:
        lines.append(f"…还有 {result['hidden']} 节未显示，用 doc_search 定位具体位置")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 取节
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    return re.sub(r"[\s#`*_]+", "", (text or "")).lower()


def section(
    doc: str,
    heading: str = "",
    budget: int = 0,
    include_children: bool = True,
    ws: int | str | None = None,
) -> dict[str, Any]:
    """读取指定标题下的正文；默认含子节，按 token 预算截断。"""
    rel, _ = _resolve_doc(doc, ws)
    rows = _rows_of(rel, ws)
    if not rows:
        # 未索引时回退：按标题粗略定位，找不到就返回开头一段。
        raw = _fallback_read(rel, ws)
        if raw is None:
            raise ValueError(f"文档尚未索引：{rel}（先运行 wb.cmd docs index）")
        content = raw
        heading_text = ""
        if (heading or "").strip():
            needle = _norm(heading)
            for line in raw.splitlines():
                m = re.match(r"^(#{1,6})\s+(.*)$", line.strip())
                if m and needle and needle in _norm(m.group(2)):
                    heading_text = m.group(2).strip()
                    break
        text, truncated = truncate_to_tokens(content, budget or settings.doc_section_tokens)
        return {
            "doc": rel,
            "heading": heading_text or "(文档开头)",
            "heading_path": [heading_text] if heading_text else [],
            "start_line": 1,
            "end_line": min(len(raw.splitlines()), 8000),
            "tokens": estimate_tokens(text),
            "truncated": truncated,
            "matched_by": "fallback",
            "content": text,
        }

    # 目录里「(文档开头)」是占位标题，按空标题处理，取第一块
    if (heading or "").strip() in ("(文档开头)", "文档开头"):
        heading = ""
    needle = _norm(heading)
    index = 0
    matched_by = "head"
    if needle:
        for i, row in enumerate(rows):
            if _norm(row["heading"]) == needle:
                index, matched_by = i, "heading"
                break
        else:
            for i, row in enumerate(rows):
                if needle and needle in _norm(" ".join(_path_of(row))):
                    index, matched_by = i, "path"
                    break
            else:
                raise KeyError(
                    f"未找到标题「{heading}」。可用 doc_toc 查看目录，或用 doc_search 检索。"
                )

    target = rows[index]
    parts = [target["content"]]
    if include_children:
        base = _path_of(target)
        for row in rows[index + 1:]:
            path = _path_of(row)
            if len(path) > len(base) and path[: len(base)] == base:
                parts.append(row["content"])
            else:
                break

    text = "\n\n".join(parts)
    limit = budget if budget and budget > 0 else settings.doc_section_tokens
    text, truncated = truncate_to_tokens(text, limit)
    return {
        "doc": rel,
        "heading": target["heading"] or "(文档开头)",
        "heading_path": list(_path_of(target)),
        "start_line": target["start_line"],
        "end_line": target["end_line"],
        "tokens": estimate_tokens(text),
        "truncated": truncated,
        "matched_by": matched_by,
        "content": text,
    }


def render_section(result: dict[str, Any]) -> str:
    locator = f"{result['doc']}#{' / '.join(result['heading_path']) or result['heading']}"
    tail = "（已按预算截断，可用 budget 调大或改用 doc_toc 定位子节）" if result["truncated"] else ""
    return (
        f"{locator}　L{result['start_line']}-{result['end_line']}　约 {result['tokens']} token\n\n"
        f"{result['content']}{tail}"
    )


# ---------------------------------------------------------------------------
# 检索（BM25 + 标题加权）
# ---------------------------------------------------------------------------


def search(
    query: str,
    k: int = 5,
    budget: int = 0,
    doc: str = "",
    ws: int | str | None = None,
) -> list[dict[str, Any]]:
    text = (query or "").strip()
    if not text:
        return []
    conn = index_connection()
    sql = (
        "SELECT path,heading,heading_path,start_line,end_line,content,token_count "
        "FROM doc_chunks WHERE ws_id=?"
    )
    if doc:
        rel, _ = _resolve_doc(doc, ws)
        rows = conn.execute(sql + " AND path=?", (ws_id_of(ws), rel)).fetchall()
    else:
        rows = _prefilter_chunks(conn, sql, ws_id_of(ws), text)
    if not rows:
        return []

    query_tokens = [t for t in tokenize(text) if len(t) >= 1]
    if not query_tokens:
        return []
    query_set = set(query_tokens)

    corpus: list[list[str]] = []
    df: Counter[str] = Counter()
    total_len = 0
    for row in rows:
        tokens = tokenize(row["heading"] + "\n" + row["content"])
        corpus.append(tokens)
        total_len += len(tokens)
        for token in set(tokens):
            df[token] += 1

    total_docs = len(rows)
    avg_len = (total_len / total_docs) if total_docs else 1.0
    title_terms = max(1, len([t for t in query_set if len(t) >= 2]))

    scored: list[tuple[float, int]] = []
    for i, row in enumerate(rows):
        tokens = corpus[i]
        if not tokens:
            continue
        tf = Counter(token for token in tokens if token in query_set)
        if not tf:
            continue
        dl = len(tokens)
        score = 0.0
        for token, freq in tf.items():
            idf = math.log(1 + (total_docs - df[token] + 0.5) / (df[token] + 0.5))
            score += idf * (freq * (_BM25_K1 + 1)) / (
                freq + _BM25_K1 * (1 - _BM25_B + _BM25_B * dl / avg_len)
            )
        heading = (row["heading"] or "").lower()
        hits = sum(1 for token in query_set if len(token) >= 2 and token in heading)
        if hits:
            score *= 1.0 + _TITLE_BOOST * min(1.0, hits / title_terms)
        if any(token in row["path"].lower() for token in query_set if len(token) >= 2):
            score += 0.1
        if score > 0.01:
            scored.append((score, i))

    scored.sort(key=lambda item: -item[0])
    top_k = max(1, min(int(k), 20))
    per_hit = max(120, (budget or 1200) // top_k)

    results: list[dict[str, Any]] = []
    for score, i in scored[:top_k]:
        row = rows[i]
        path = list(_path_of(row))
        snippet, cut = truncate_to_tokens(row["content"], per_hit)
        results.append(
            {
                "doc": row["path"],
                "heading": row["heading"] or "(文档开头)",
                "heading_path": path,
                "start_line": row["start_line"],
                "end_line": row["end_line"],
                "locator": f"{row['path']}#{' / '.join(path) or row['heading']}",
                "score": round(score, 3),
                "snippet": snippet,
                "truncated": cut,
            }
        )
    return results


_MAX_CANDIDATES = 1500


def _prefilter_chunks(conn: Any, sql: str, ws_id: int, text: str) -> list[Any]:
    """先用 SQL LIKE 圈出候选块，再在本地算 BM25。

    为什么必须预筛：远端 MySQL 一次拉全空间正文（4 MB / 9000 余块）要 13 秒，
    而 ``LIKE`` 在服务端扫一遍只要几十毫秒，只回传命中的块。
    中文分词产物是「单字 + 双字」二元组，双字本身就是子串，``LIKE`` 不会漏召回。
    """
    tokens = list(dict.fromkeys(tokenize(text)))
    terms = [t for t in tokens if len(t) >= 2][:6] or [t for t in tokens if len(t) == 1][:2]
    if not terms:
        return []
    clauses = " OR ".join(["heading LIKE ?"] * len(terms) + ["content LIKE ?"] * len(terms))
    params = [f"%{t}%" for t in terms] * 2
    return conn.execute(
        sql + f" AND ({clauses}) LIMIT {_MAX_CANDIDATES}", (ws_id, *params)
    ).fetchall()


def render_search(results: list[dict[str, Any]]) -> str:
    if not results:
        return "没有命中任何文档。可先运行 wb.cmd docs index 建索引，或换更具体的词。"
    lines = [f"命中 {len(results)} 节："]
    for item in results:
        lines.append(
            f"\n· {item['locator']}　L{item['start_line']}-{item['end_line']}"
            f"　score={item['score']}\n{item['snippet']}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 引用校验
# ---------------------------------------------------------------------------


def verify_refs(doc: str = "", ws: int | str | None = None) -> dict[str, Any]:
    """校验文档里的 ``path:line`` 引用是否仍然成立。"""
    conn = index_connection()
    root = doc_root(ws)
    if doc:
        rel, _ = _resolve_doc(doc, ws)
        targets = [rel]
    else:
        targets = [
            row["path"]
            for row in conn.execute(
                "SELECT path FROM doc_files WHERE ws_id=?", (ws_id_of(ws),)
            ).fetchall()
        ]

    line_cache: dict[Path, int] = {}
    results: list[dict[str, Any]] = []
    missing = out_of_range = ok = ambiguous = 0

    for rel in targets:
        rows = _rows_of(rel, ws)
        doc_path = (root / rel).resolve()
        extra_bases = _declared_ref_bases(doc_path, root)
        bases = _candidate_bases(doc_path, extra_bases, root)
        for row in rows:
            for offset, line in enumerate(row["content"].splitlines()):
                for match in REF_RE.finditer(line):
                    ref, raw_line = match.group(1), int(match.group(2))
                    target = _resolve_ref(ref, doc_path, extra_bases)
                    entry = {
                        "doc": rel,
                        "line": row["start_line"] + offset,
                        "ref": f"{ref}:{raw_line}",
                    }
                    if target is None:
                        if "/" not in ref.replace("\\", "/") and len(
                            _find_by_name(ref, bases)
                        ) > 1:
                            entry["status"] = "ambiguous"
                            ambiguous += 1
                        else:
                            entry["status"] = "missing"
                            missing += 1
                    else:
                        total = line_cache.get(target)
                        if total is None:
                            try:
                                total = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
                            except OSError:
                                total = 0
                            line_cache[target] = total
                        if total == 0 or raw_line > total:
                            entry["status"] = "out_of_range"
                            entry["detail"] = f"文件共 {total} 行"
                            out_of_range += 1
                        else:
                            entry["status"] = "ok"
                            ok += 1
                    results.append(entry)

    bad = [item for item in results if item["status"] != "ok"]
    return {
        "checked": len(results),
        "ok": ok,
        "missing": missing,
        "out_of_range": out_of_range,
        "ambiguous": ambiguous,
        "bad": bad[:50],
    }


def _declared_ref_bases(doc_path: Path, root: Path | None = None) -> list[Path]:
    """读取 front-matter 里的 ``ref_bases``，作为引用解析的额外基准目录。

    例：
        ---
        ref_bases:
          - .venv/Lib/site-packages/openharness
        ---
    用于文档引用了「不在项目内」的源码（如第三方包）时仍可校验。
    """
    try:
        text = doc_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if not text.startswith("---"):
        return []
    end = text.find("\n---", 3)
    if end < 0:
        return []
    block = text[3:end]
    raw: list[str] = []
    capturing = False
    for line in block.splitlines():
        if re.match(r"^ref_bases?\s*:", line):
            capturing = True
            inline = line.split(":", 1)[1].strip()
            if inline:
                raw.append(inline)
            continue
        if capturing:
            item = re.match(r"^\s*-\s*(.+)$", line)
            if item:
                raw.append(item.group(1).strip().strip("\"'"))
            elif line.strip() and not line.startswith((" ", "\t")):
                capturing = False
    bases: list[Path] = []
    for value in raw:
        for base in (doc_path.parent, root or doc_root(), PROJECT_ROOT):
            candidate = (base / value).resolve()
            if candidate.is_dir() and candidate not in bases:
                bases.append(candidate)
    return bases


_name_index_cache: dict[str, dict[str, list[Path]]] = {}


def _candidate_bases(
    doc_path: Path,
    extra_bases: list[Path] | None = None,
    root: Path | None = None,
) -> list[Path]:
    """按优先级给出引用解析的基准目录（去重、已 resolve）。"""
    bases: list[Path] = []
    base_root = root or doc_root()
    candidates = [*(extra_bases or []), base_root, doc_path.parent]
    # 项目根始终作为回退基准（文档里的 workbench/docs.py:12 这类相对仓库根的写法），
    # 但不再沿文档路径向上补祖先目录——那会把整块盘拉进遍历范围。
    try:
        candidates.append(PROJECT_ROOT.resolve())
    except OSError:
        pass
    for base in candidates:
        try:
            resolved = base.resolve()
        except OSError:
            continue
        if resolved not in bases:
            bases.append(resolved)
    return bases


def _name_index(base: Path, per_name: int = 4) -> dict[str, list[Path]]:
    """一个基准目录只遍历一次，建「文件名 → 路径列表」索引。

    按名字逐个 walk 会把大工程反复扫几十遍（lims-all 15k 文件时校验要 160 s），
    建一次索引后每个名字都是 O(1)。
    """
    key = str(base)
    cached = _name_index_cache.get(key)
    if cached is not None:
        return cached
    index: dict[str, list[Path]] = {}
    try:
        for dirpath, dirnames, filenames in base.walk():
            dirnames[:] = [
                d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")
            ]
            for filename in filenames:
                bucket = index.setdefault(filename, [])
                if len(bucket) < per_name:
                    bucket.append(dirpath / filename)
    except OSError:
        pass
    _name_index_cache[key] = index
    return index


def _find_by_name(name: str, bases: list[Path], limit: int = 4) -> list[Path]:
    """在基准目录下按文件名查找（剪掉忽略目录），用于 ``query.py:733`` 这类裸文件名引用。"""
    hits: list[Path] = []
    for base in bases:
        # 盘符根（D://）不建索引：遍历整块盘没有意义
        if len(base.parts) <= 1:
            continue
        hits.extend(_name_index(base).get(name, []))
        if len(hits) > limit:
            break
    return hits[: limit + 1]


def _resolve_ref(ref: str, doc_path: Path, extra_bases: list[Path] | None = None) -> Path | None:
    """解析 ``path:line`` 中的路径；裸文件名只在唯一命中时返回。"""
    cleaned = ref.replace("\\", "/")
    bases = _candidate_bases(doc_path, extra_bases)

    if "/" not in cleaned:
        hits = _find_by_name(cleaned, bases)
        return hits[0] if len(hits) == 1 else None

    for base in bases:
        target = (base / cleaned).resolve()
        try:
            if target.is_file():
                return target
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# 收益度量
# ---------------------------------------------------------------------------


def measure(doc: str, heading: str = "", ws: int | str | None = None) -> dict[str, Any]:
    """对比「整篇进上下文」与「目录 + 命中节」的 token 差。"""
    rel, path = _resolve_doc(doc, ws)
    try:
        full = estimate_tokens(docextract.extract(path).text)
    except (OSError, docextract.UnsupportedDocument):
        full = 0
    toc_result = toc(rel, ws=ws)
    section_result = section(rel, heading, ws=ws) if heading else None
    compact = estimate_tokens(render_toc(toc_result))
    if section_result:
        compact += section_result["tokens"]
    return {
        "doc": rel,
        "full_tokens": full,
        "toc_tokens": estimate_tokens(render_toc(toc_result)),
        "section_tokens": section_result["tokens"] if section_result else 0,
        "compact_tokens": compact,
        "saved_ratio": round(1 - compact / full, 3) if full else 0.0,
    }
