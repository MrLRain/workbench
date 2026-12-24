"""离线检索基准：用历史运行真实改过的文件当 ground truth，量 recall@k。

用法：python -m workbench.retrieval_bench [ws_id]
只读 DB + 本地索引，不起服务、不调模型。
"""
from __future__ import annotations

import sys

from workbench import runner, spaces
from workbench.dbio import connection, index_connection

# 历史上完成过、且改动文件可核对的任务（ws_id, task_id）
DEFAULT_CASES = [(4, 13), (4, 14)]


def truth_files(ws_id: int, task_id: int) -> list[str]:
    rows = connection().execute(
        "SELECT DISTINCT w.path FROM code_writes w JOIN task_runs r ON r.id=w.run_id "
        "WHERE r.task_id=? AND r.ws_id=? AND r.status='done' "
        "AND w.op IN ('write','patch') AND w.path!=''",
        (task_id, ws_id),
    ).fetchall()
    out = []
    for r in rows:
        p = runner._norm_rel(r["path"])
        # 任务自己生成的测试/filler 文件不算检索目标
        if p and not runner._is_doc_path(p) and "/test/" not in p.lower():
            out.append(p)
    return sorted(out)


def _rank_of(found: list[dict], truth: set[str], k: int | None = None) -> tuple[int, int]:
    paths = [runner._norm_rel(f["path"]) for f in (found[:k] if k else found)]
    return len(set(paths) & truth), len(truth)


def _index_ready(ws_id: int) -> bool:
    try:
        row = index_connection().execute(
            "SELECT COUNT(*) AS n FROM code_chunks WHERE ws_id=?", (ws_id,)
        ).fetchone()
        return bool(row and int(row["n"]) > 0)
    except Exception:
        return False


def run_case(ws_id: int, task_id: int) -> dict | None:
    row = connection().execute(
        "SELECT id, title, description FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    if not row:
        print(f"  task #{task_id}: 不存在，跳过")
        return None
    task = dict(row)
    truth = set(truth_files(ws_id, task_id))
    if not truth:
        print(f"  task #{task_id}: 没有历史代码改动，跳过")
        return None
    keys = runner.keywords_of(task)
    base = runner.locate(ws_id, keys)
    root = spaces.space_root(ws_id)
    expanded, added = runner._expand_symbols(ws_id, base, root)
    r8b, n = _rank_of(base, truth, 8)
    r18b, _ = _rank_of(base, truth, runner.MAX_CANDIDATES)
    r8e, _ = _rank_of(expanded, truth, 8)
    r18e, _ = _rank_of(expanded, truth, runner.MAX_CANDIDATES)
    ranks = sorted(
        (i for i, f in enumerate(expanded[:runner.MAX_CANDIDATES], 1)
         if runner._norm_rel(f["path"]) in truth)
    )
    print(f"  task #{task_id} {str(task['title'])[:36]}  truth={n}  "
          f"recall@8 {r8b}→{r8e}  recall@{runner.MAX_CANDIDATES} {r18b}→{r18e}"
          f"  符号补充={len(added)}  ranks={ranks}")
    return {"task": task_id, "n": n, "r8b": r8b, "r18b": r18b,
            "r8e": r8e, "r18e": r18e, "ranks": ranks}


def main(argv: list[str]) -> int:
    ws_id = int(argv[1]) if len(argv) > 1 else 4
    if not _index_ready(ws_id):
        print(f"ws={ws_id} 没有本地索引，跳过（先建索引再跑基准）")
        return 0
    print(f"检索基准 ws={ws_id}  MAX_CANDIDATES={runner.MAX_CANDIDATES}")
    cases = [(w, t) for w, t in DEFAULT_CASES if w == ws_id]
    results = [r for r in (run_case(ws_id, tid) for _, tid in cases) if r]
    if not results:
        print("没有可评估的任务")
        return 0
    tot_n = sum(r["n"] for r in results)
    print(f"合计 truth={tot_n}  recall@8 {sum(r['r8e'] for r in results)}/{tot_n}"
          f"  recall@{runner.MAX_CANDIDATES} {sum(r['r18e'] for r in results)}/{tot_n}")
    # 基准只做体检：召回过低时提醒，不作为 CI 失败条件
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))