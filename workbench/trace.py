"""任务链路：一条任务 → 它的运行 → 改了什么、产出了什么、凭什么这么改。

只有两个数据来源，职责不重叠：

- ``code_writes``：所有落盘改动，修改项的唯一真相（run_id/task_id 在写入时打上）；
- ``run_artifacts``：依据（命中的代码 / 文档段落）与验证结果，不落盘的那部分记录。

所以「任务 → 修改项」是一次 ``WHERE task_id=?`` 的查询，不需要靠时间窗猜；
「修改项 → 任务」反过来用 write_id 也能回指。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from workbench import codewrite, repo, spaces
from workbench.db import connection

# 算作「产出文档」的后缀：任务链路里单独列一组
DOC_SUFFIXES = (".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".org")

# detail 里「首个第 N 行」/「行 N」→ 结构化 line，供前端弹窗定位
_LINE_RE = re.compile(r"首个第\s*(\d+)\s*行")
_DOC_LINE_RE = re.compile(r"^行\s*(\d+)")


def _ref_line(detail: str) -> int:
    """从 ref 的 detail 文本里抠出可定位的行号，没有则 0。"""
    d = str(detail or "")
    m = _LINE_RE.search(d) or _DOC_LINE_RE.search(d)
    return int(m.group(1)) if m else 0

# 修改项：真正改动文件的 op（run / revert 不进修改项）
CHANGE_OPS = ("write", "patch", "delete", "move", "mkdir")


class TraceError(ValueError):
    pass


def _is_doc(path: str) -> bool:
    return str(path or "").lower().endswith(DOC_SUFFIXES)


def _change_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    op = str(item.get("op") or "")
    backup = str(item.get("backup") or "")
    item["is_doc"] = _is_doc(item.get("path", ""))
    item["can_revert"] = bool(
        (backup and Path(backup).exists()) or op in ("write", "mkdir", "move")
    )
    return item


def _rows(sql: str, args: tuple[Any, ...]) -> list[dict[str, Any]]:
    return [dict(r) for r in connection().execute(sql, args).fetchall()]


# ---------------------------------------------------------------------------
# 编队（agent 运行情况）与模型/工具调用汇总
# ---------------------------------------------------------------------------

# agent 名 → 它跑在哪个波次；总结 agent 主总结走 summary、评审走 review，两个都列
_AGENT_WAVES: dict[str, tuple[str, ...]] = {
    "主agent": ("exec",),
    "规划agent": ("plan",),
    "检索子agent": ("search",),
    "总结agent": ("summary", "review"),
    "决策模型": ("decision",),
}
_WAVE_TITLES = ("plan", "search", "exec", "summary", "review", "decision")


def _wave_models(steps: list[dict[str, Any]]) -> dict[str, str]:
    """从「波次模型 X」note 行解析 波次 → 已解析模型名（detail 形如 `glm → GLM-5.3（…）`）。"""
    out: dict[str, str] = {}
    for s in steps:
        if s.get("kind") != "note":
            continue
        wave = str(s.get("title") or "").replace("波次模型", "").strip().lower()
        if wave not in _WAVE_TITLES:
            continue
        detail = str(s.get("detail") or "")
        piece = detail.split("→", 1)[1] if "→" in detail else detail
        piece = piece.split("（", 1)[0].strip()
        if piece:
            out[wave] = piece
    return out


def _agents_payload(runs: list[dict[str, Any]], models: dict[str, str]) -> list[dict[str, Any]]:
    """编队视角：任务里各 agent 的轮次 / token / 参与运行，模型按波次映射回显。"""
    agg: dict[str, dict[str, Any]] = {}
    for r in runs:
        try:
            usage = json.loads(r.get("token_usage") or "{}")
        except json.JSONDecodeError:
            usage = {}
        if not isinstance(usage, dict):
            usage = {}
        rid = int(r.get("id") or 0)
        for label, bucket in usage.items():
            if not isinstance(bucket, dict):
                continue
            name = str(label or "主agent").split("·", 1)[0].strip() or "主agent"
            a = agg.setdefault(
                name,
                {"name": name, "turns": 0, "input": 0, "output": 0, "runs": set()},
            )
            a["turns"] += int(bucket.get("turns") or 0)
            a["input"] += int(bucket.get("input") or 0)
            a["output"] += int(bucket.get("output") or 0)
            a["runs"].add(rid)
    out = []
    for name, a in agg.items():
        waves = _AGENT_WAVES.get(name, ())
        names = [models[w] for w in waves if models.get(w)]
        fallback = str(runs[0].get("model") or "") if runs else ""
        out.append({
            "name": name,
            "model": "、".join(dict.fromkeys(names)) or fallback,
            "turns": a["turns"],
            "input": a["input"],
            "output": a["output"],
            "run_count": len(a["runs"]),
            "run_ids": sorted(a["runs"], reverse=True)[:8],
        })
    order = {"主agent": 0, "规划agent": 1, "检索子agent": 2, "总结agent": 3, "决策模型": 4}
    out.sort(key=lambda x: (order.get(x["name"], 9), -x["input"]))
    return out


_BRACKET_AGENT = re.compile(r"^\[([^\]]+)\]")


def _tools_payload(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """工具调用计数：按工具名聚合，附主要使用方（标题里的 [X] 前缀，无前缀算主agent）。"""
    agg: dict[str, dict[str, Any]] = {}
    for s in steps:
        if s.get("kind") != "tool":
            continue
        name = str(s.get("tool") or "").strip()
        if not name:
            m = re.match(r"调用\s+(\S+)", str(s.get("title") or ""))
            name = m.group(1) if m else "未知工具"
        t = agg.setdefault(name, {"name": name, "count": 0, "agents": set()})
        t["count"] += 1
        m2 = _BRACKET_AGENT.match(str(s.get("title") or ""))
        t["agents"].add(m2.group(1) if m2 else "主agent")
    out = [
        {"name": t["name"], "count": t["count"], "agents": sorted(t["agents"])}
        for t in agg.values()
    ]
    out.sort(key=lambda x: -x["count"])
    return out


def task_trace(task_id: int, include_refs: bool = True) -> dict[str, Any]:
    """一条任务的完整链路：运行、修改项、产出文档、依据与验证。"""
    try:
        task = repo.get_task(int(task_id))
    except KeyError as exc:
        raise TraceError(f"任务 {task_id} 不存在") from exc

    runs = _rows(
        "SELECT id, task_id, ws_id, title, status, phase, mode, model, progress, plan, summary,"
        " error, tool_calls, write_count, token_usage, created_at, started_at, finished_at"
        " FROM task_runs WHERE task_id=? ORDER BY id DESC",
        (int(task_id),),
    )

    # 编队 / 模型 / 工具汇总：数据都在 run_steps + token_usage，一次查完
    agent_steps: list[dict[str, Any]] = []
    if runs:
        ids = [int(r["id"]) for r in runs]
        marks = ",".join("?" for _ in ids)
        agent_steps = _rows(
            f"SELECT run_id, seq, kind, tool, title, detail FROM run_steps"
            f" WHERE run_id IN ({marks}) AND kind IN ('tool','note') ORDER BY id",
            tuple(ids),
        )
    wave_models = _wave_models(agent_steps)
    agents = _agents_payload(runs, wave_models)
    tools = _tools_payload(agent_steps)

    changes = [
        _change_row(r)
        for r in _rows(
            "SELECT id, ts, run_id, task_id, ws_id, actor, op, path, backup, bytes, detail"
            " FROM code_writes WHERE task_id=? AND op IN ('write','patch','delete','move','mkdir')"
            " ORDER BY id DESC",
            (int(task_id),),
        )
    ]

    # 老数据的 run_id 没回填但有 actor='run:N'，按 actor 再捞一次并去重
    if runs:
        seen_ids = {int(c["id"]) for c in changes}
        ids = [int(r["id"]) for r in runs]
        marks = ",".join("?" for _ in ids)
        extra = _rows(
            f"SELECT id, ts, run_id, task_id, ws_id, actor, op, path, backup, bytes, detail"
            f" FROM code_writes WHERE run_id=0 AND actor IN ({marks})"
            f" AND op IN ('write','patch','delete','move','mkdir') ORDER BY id DESC",
            tuple(f"run:{i}" for i in ids),
        )
        for r in extra:
            if int(r["id"]) not in seen_ids:
                changes.append(_change_row(r))
        changes.sort(key=lambda x: int(x["id"]), reverse=True)

    docs: list[dict[str, Any]] = []
    seen_docs: set[str] = set()
    for c in changes:
        if not c["is_doc"]:
            continue
        if c["path"] in seen_docs:
            continue
        seen_docs.add(c["path"])
        docs.append(
            {
                "path": c["path"],
                "op": c["op"],
                "write_id": c["id"],
                "run_id": c["run_id"],
                "ws_id": c["ws_id"],
                "ts": c["ts"],
                "bytes": c["bytes"],
                "created": c["op"] == "write" and not c["backup"],
            }
        )

    refs: dict[str, list[dict[str, Any]]] = {"code": [], "doc": []}
    verifies: list[dict[str, Any]] = []
    if include_refs:
        arts = _rows(
            "SELECT id, run_id, task_id, ws_id, kind, op, path, title, write_id, score,"
            " detail, ts FROM run_artifacts WHERE task_id=? ORDER BY id DESC",
            (int(task_id),),
        )
        seen_code: set[str] = set()
        seen_doc: set[str] = set()
        for a in arts:
            key = str(a.get("path") or "")
            a["line"] = _ref_line(a.get("detail") or "")
            if a["kind"] == "ref_code":
                if key and key not in seen_code:
                    seen_code.add(key)
                    refs["code"].append(a)
            elif a["kind"] == "ref_doc":
                if key and key not in seen_doc:
                    seen_doc.add(key)
                    refs["doc"].append(a)
            elif a["kind"] == "verify":
                verifies.append(a)

    by_run: dict[int, dict[str, int]] = {}
    for c in changes:
        bucket = by_run.setdefault(int(c["run_id"] or 0), {"changes": 0, "docs": 0})
        bucket["changes"] += 1
        if c["is_doc"]:
            bucket["docs"] += 1
    for a in verifies:
        by_run.setdefault(int(a["run_id"] or 0), {"changes": 0, "docs": 0})["verify"] = (
            by_run.get(int(a["run_id"] or 0), {}).get("verify", 0) + 1
        )

    for r in runs:
        stat = by_run.get(int(r["id"]), {})
        r["change_count"] = int(stat.get("changes", 0))
        r["doc_count"] = int(stat.get("docs", 0))
        r["verify_count"] = int(stat.get("verify", 0))

    space_names: dict[int, str] = {}
    for item in changes + refs["code"] + refs["doc"]:
        ws_id = int(item.get("ws_id") or 0)
        if ws_id and ws_id not in space_names:
            try:
                space_names[ws_id] = str(spaces.get_space(ws_id).get("name") or "")
            except Exception:
                space_names[ws_id] = ""
    for c in changes:
        c["space"] = space_names.get(int(c.get("ws_id") or 0), "")
    for item in refs["code"] + refs["doc"]:
        item["space"] = space_names.get(int(item.get("ws_id") or 0), "")

    return {
        "task": task,
        "runs": runs,
        "changes": changes,
        "docs": docs,
        "refs": refs,
        "verify": verifies,
        "agents": agents,
        "tools": tools,
        "models": wave_models,
        "stats": {
            "runs": len(runs),
            "changes": len(changes),
            "files": len({c["path"] for c in changes if c["path"]}),
            "docs": len(docs),
            "refs": len(refs["code"]) + len(refs["doc"]),
            "verify": len(verifies),
        },
    }


def list_changes(
    task_id: int = 0,
    run_id: int = 0,
    query: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    """修改项清单（可按任务 / 运行 / 路径过滤），每条带任务标题，反查也方便。"""
    where = ["op IN ('write','patch','delete','move','mkdir')"]
    args: list[Any] = []
    if task_id:
        where.append("task_id=?")
        args.append(int(task_id))
    if run_id:
        where.append("run_id=?")
        args.append(int(run_id))
    q = (query or "").strip()
    if q:
        where.append("path LIKE ?")
        args.append(f"%{q}%")
    sql = (
        "SELECT id, ts, run_id, task_id, ws_id, actor, op, path, backup, bytes, detail"
        f" FROM code_writes WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?"
    )
    args.append(max(1, min(int(limit), 500)))
    rows = [_change_row(r) for r in _rows(sql, tuple(args))]

    titles: dict[int, str] = {}
    for tid in {int(r["task_id"] or 0) for r in rows if r["task_id"]}:
        try:
            titles[tid] = str(repo.get_task(tid).get("title") or "")
        except Exception:
            titles[tid] = ""
    for r in rows:
        r["task_title"] = titles.get(int(r["task_id"] or 0), "")

    return {
        "changes": rows,
        "count": len(rows),
        "tasks": sorted({int(r["task_id"]) for r in rows if r["task_id"]}),
    }


def list_traced_tasks(limit: int = 50) -> list[dict[str, Any]]:
    """有链路可看的任务：跑过、或有过归属改动的，按最近活动倒序。"""
    rows = _rows(
        "SELECT * FROM ("
        " SELECT t.id, t.title, t.status, t.priority,"
        "  (SELECT COUNT(*) FROM task_runs r WHERE r.task_id=t.id) AS run_count,"
        "  (SELECT COUNT(*) FROM code_writes w WHERE w.task_id=t.id"
        "    AND w.op IN ('write','patch','delete','move','mkdir')) AS change_count,"
        "  (SELECT MAX(r2.created_at) FROM task_runs r2 WHERE r2.task_id=t.id) AS last_run_at"
        " FROM tasks t) x"
        " WHERE x.run_count > 0 OR x.change_count > 0"
        " ORDER BY COALESCE(x.last_run_at, '') DESC, x.id DESC LIMIT ?",
        (max(1, min(int(limit), 200)),),
    )
    out = []
    for r in rows:
        item = dict(r)
        item["run_count"] = int(item.get("run_count") or 0)
        item["change_count"] = int(item.get("change_count") or 0)
        out.append(item)
    return out


def diff(write_id: int) -> dict[str, Any]:
    """单个修改项的前后差异，直接看「改了什么」。"""
    try:
        return codewrite.diff(int(write_id))
    except codewrite.CodeWriteError as exc:
        raise TraceError(str(exc)) from exc
