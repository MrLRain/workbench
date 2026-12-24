"""Replay independent acceptance checks against real, locally recorded runs.

No model calls or Git operations. A stale checkout counts as unassessable.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from workbench import codewrite, db, isolation, project, runner, spaces


def assess(case):
    run_id = int(case["run_id"])
    commands = case["checks"]
    if not isinstance(commands, list) or not commands:
        raise ValueError("每个用例必须有独立的 checks 验证命令")
    for command in commands:
        codewrite.parse_command(command)
    run = runner.get_run(run_id, step_limit=1)
    row = {"id": run_id, "model": run["model"], "status": run["status"],
           "seconds": run["duration_seconds"], "usage": run["usage_total"], "checks": []}
    root = spaces.space_root(run["ws_id"])
    hashes = json.loads(db.kv_get(f"verified:{run_id}", "{}"))
    if run["mode"] != "live":
        raise ValueError(f"#{run_id} 不是实际编程运行")
    if run["status"] != "done":
        return {**row, "result": "incomplete"}
    if not hashes or project.fingerprint(root, hashes) != hashes:
        return {**row, "result": "stale"}
    if not set(case.get("expected_files", [])).issubset(hashes):
        return {**row, "result": "missing_files"}
    for command in commands:
        argv, subdir = codewrite.parse_command(command)
        try:
            proc = isolation.execute(root, root / subdir, argv, 180)
            passed = proc.returncode == 0 and "Ran 0 tests" not in proc.stdout + proc.stderr
            row["checks"].append({"command": command, "passed": passed, "exit": proc.returncode})
        except Exception as exc:
            row["checks"].append({"command": command, "passed": False, "error": str(exc)[:300]})
    return {**row, "result": "passed" if all(c["passed"] for c in row["checks"]) else "failed"}


def report(cases):
    if not cases:
        raise ValueError("需要至少一个用例")
    rows = [assess(case) for case in cases]
    measured = [r for r in rows if r["result"] != "stale"]
    passed = sum(r["result"] == "passed" for r in measured)
    return {"total": len(rows), "measured": len(measured), "passed": passed,
            "success_rate": passed / len(measured) if measured else None, "runs": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="在沙箱内复测指定的真实运行，输出 JSON 成功率")
    parser.add_argument("cases", type=Path, help="JSON 数组，每项包含 run_id、checks，可选 expected_files")
    args = parser.parse_args()
    db.init_db()
    output = report(json.loads(args.cases.read_text(encoding="utf8")))
    print(json.dumps(output, ensure_ascii=False, indent=2))
    raise SystemExit(0 if output["total"] == output["passed"] else 1)
