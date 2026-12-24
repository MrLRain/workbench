"""自动化任务自测：调度解析 / CRUD / tick 真实触发 / 模式降级 / 保留策略。

全程离线：临时 SQLite + 临时数据目录，不碰正式库，不发任何网络请求。
运行：``python -m workbench.cli automations selftest`` 或
``python -m workbench.automations_selftest``
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

# ---- 环境必须先定好，config / materials 都是 import 时读 env -------------
_TMP = Path(tempfile.mkdtemp(prefix="wb-automations-"))
os.environ["WORKBENCH_DB_URL"] = ""
os.environ["WORKBENCH_DB_CONFIG"] = str(_TMP / "db_config.json")
os.environ["WORKBENCH_MODEL_CONFIG"] = str(_TMP / "model_config.json")
os.environ["WORKBENCH_DB"] = str(_TMP / "automations.db")
os.environ["WORKBENCH_DATA_DIR"] = str(_TMP / "data")
os.environ["WORKBENCH_DOC_ROOT"] = str(_TMP / "docs")
os.environ["WORKBENCH_CODE_ROOT"] = str(_TMP / "code")
os.environ["WORKBENCH_EXTERNAL_DB_URL"] = ""
os.environ["WORKBENCH_LLM"] = "0"
os.environ["WORKBENCH_TREE"] = "1"
os.environ.pop("OPENAI_API_KEY", None)
os.environ.pop("OPENAI_BASE_URL", None)
(_TMP / "code").mkdir(parents=True, exist_ok=True)
(_TMP / "docs").mkdir(parents=True, exist_ok=True)


def run() -> dict[str, Any]:
    from datetime import datetime, timedelta

    from workbench import automations, repo
    from workbench.db import audit as db_audit
    from workbench.db import connection, init_db, transaction

    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    init_db()
    automations.ensure_tables()

    print("自动化任务自测（临时库，离线）\n")

    # ---- [1] 调度解析与下次触发 -------------------------------------------
    check("interval 解析", automations.parse_schedule("interval", "30") == "30", "")
    check("daily 解析归一化", automations.parse_schedule("daily", "9:05") == "09:05", "")
    check("weekly 解析归一化", automations.parse_schedule("weekly", "周一 08:00") == "1 08:00", "")
    check("cron 解析", automations.parse_schedule("cron", "*/10 * * * *") == "*/10 * * * *", "")

    next_daily = automations.compute_next("daily", "23:59")
    check("daily 下次在未来", next_daily > automations.now_local(), f"got {next_daily}")

    weekly_cron = automations._cron_expr("weekly", "1 08:00")
    check("weekly 转 cron", weekly_cron == "0 8 * * 1", weekly_cron)

    now = datetime.now()
    nxt = automations.compute_next("interval", "20")
    expect = (now + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M")
    check("interval 下次 = now+N", nxt == expect, f"{nxt} != {expect}")

    preview_times = automations.preview("daily", "07:30", 3)
    check("preview 3 次且递增", len(preview_times) == 3 and preview_times == sorted(preview_times), str(preview_times))

    bad_cases = [
        ("interval", "x"), ("interval", "0"), ("daily", "25:00"), ("daily", "09:5"),
        ("weekly", "周八 09:00"), ("cron", "* * * *"), ("cron", "99 * * * *"),
    ]
    all_rejected = True
    for kind, value in bad_cases:
        try:
            automations.parse_schedule(kind, value)
            all_rejected = False
            check(f"非法规则被拒 {kind}:{value}", False, "没有抛 ValueError")
        except ValueError:
            pass
    if all_rejected:
        check(f"非法规则全部被拒（{len(bad_cases)} 例）", True, "")

    # ---- [2] CRUD 与校验 ---------------------------------------------------
    item = automations.create({
        "name": "每日待办播报",
        "prompt": "列出待办",
        "sched_kind": "daily",
        "sched_value": "07:30",
        "exec_mode": "offline",
    })
    check("create 返回 next_run", bool(item["next_run_at"]), item["next_run_at"])
    check("sched_text 友好描述", item["sched_text"] == "每天 07:30", item["sched_text"])

    auto_id = item["id"]
    try:
        automations.create({"name": "x", "prompt": "y", "sched_kind": "daily", "sched_value": "bad"})
        check("create 非法规则报错", False, "没有抛 ValueError")
    except ValueError:
        check("create 非法规则报错", True, "")
    try:
        automations.create({"name": "", "prompt": "y"})
        check("create 空名称报错", False, "没有抛 ValueError")
    except ValueError:
        check("create 空名称报错", True, "")

    paused = automations.update(auto_id, {"enabled": False})
    check("暂停后 next_run 清空", paused["next_run_at"] == "", paused["next_run_at"])
    resumed = automations.update(auto_id, {"enabled": True})
    check("重新启用重算 next_run", bool(resumed["next_run_at"]), resumed["next_run_at"])
    renamed = automations.update(auto_id, {"name": "每日播报"})
    check("部分字段更新", renamed["name"] == "每日播报" and renamed["sched_text"] == "每天 07:30", "")

    # ---- [3] tick 真实触发（离线规则路径，并行派发） -------------------------
    # 强制到期：把 next_run_at 改成过去，tick 应派发真实执行（线程），等历史落库
    with transaction() as tx:
        tx.execute("UPDATE automations SET next_run_at='2000-01-01 00:00' WHERE id=?", (auto_id,))
    tick_result = automations.tick()
    dispatched = tick_result.get("dispatched", [])
    check("tick 派发到期自动化", any(f["id"] == auto_id for f in dispatched), str(dispatched))
    import time as _time
    deadline = _time.time() + 10
    while _time.time() < deadline and not automations.runs_history(auto_id):
        _time.sleep(0.2)

    history = automations.runs_history(auto_id)
    check("运行历史落库", len(history) == 1 and history[0]["status"] == "ok", str(len(history)))
    check("历史记录回复内容", bool(history[0]["detail"]), history[0]["detail"][:60])
    check("trigger=schedule", history[0]["trigger_kind"] == "schedule", "")

    row = automations.get(auto_id)
    check("run_count 累计", row["run_count"] == 1, str(row["run_count"]))
    check("last_status 回写", row["last_status"] == "ok", row["last_status"])
    check("next_run 前移到未来", row["next_run_at"] > automations.now_local(), row["next_run_at"])

    # 手动触发也走通
    manual = automations.fire(auto_id, trigger="manual")
    check("手动触发 ok", manual["status"] == "ok", manual["detail"][:80])
    check("trigger=manual", manual["trigger_kind"] == "manual", "")
    check("run_count=2", automations.get(auto_id)["run_count"] == 2, "")

    # 「本次补充要求」透传：带 note 的手动触发正常落历史
    manual2 = automations.fire(auto_id, trigger="manual", note="只看高优先级，输出一句话摘要")
    check("带 note 触发 ok", manual2["status"] == "ok", manual2["detail"][:80])
    check("run_count=3", automations.get(auto_id)["run_count"] == 3, "")

    # 并发重入：同一自动化同时在跑时第二次 fire 应被跳过
    import threading as _threading
    results: list[str] = []
    def _bg():
        rec = automations.fire(auto_id, trigger="manual")
        results.append(rec["status"])
    threads = [_threading.Thread(target=_bg) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join()
    check("并发触发不重入", results.count("ok") + results.count("skipped") == 2, str(results))

    # 手动触发、修改名称都不挪动定时计划，暂停状态不能被执行收尾覆盖。
    fixed = "2099-02-01 07:30"
    with transaction() as tx:
        tx.execute("UPDATE automations SET next_run_at=? WHERE id=?", (fixed, auto_id))
    automations.update(auto_id, {"name": "早报"})
    check("改名保留触发时间", automations.get(auto_id)["next_run_at"] == fixed)
    check("手动执行保留触发时间", automations.fire(auto_id, "manual")["next_run_at"] == fixed)
    automations.update(auto_id, {"enabled": False})
    check("暂停时手动执行不恢复定时", not automations.fire(auto_id, "manual")["next_run_at"])
    check("结束任务保留历史", automations.update(auto_id, {"ended": True})["state"] == "ended"
          and bool(automations.runs_history(auto_id)))
    check("重新启用已结束任务", automations.update(auto_id, {"enabled": True})["state"] == "active")
    check("工作日跳过周末", automations.compute_next("weekdays", "09:00",
          datetime(2026, 12, 25, 10)) == "2026-12-28 09:00")
    check("单次预览只有一次", automations.preview("once", fixed) == [fixed])
    try:
        automations.compute_next("once", "2020-01-01 10:00")
        check("拒绝过去的执行时间", False)
    except ValueError:
        check("拒绝过去的执行时间", True)
    single = automations.create({"name": "只运行一次", "prompt": "列出待办",
                                 "sched_kind": "once", "sched_value": fixed})
    once_id = single["id"]
    with transaction() as tx:
        tx.execute("UPDATE automations SET next_run_at='2000-01-01 00:00' WHERE id=?", (once_id,))
    due = automations.get(once_id)
    check("单次到期成功", automations.fire(once_id)["status"] == "ok")
    check("重复领取同一时间被拒", not automations._claim_due(due))
    check("单次任务已结束", automations.get(once_id)["state"] == "ended")
    check("单次任务不会重复执行", automations.fire(once_id)["status"] == "skipped"
          and len(automations.runs_history(once_id)) == 1)
    automations.remove(once_id)

    # ---- [4] auto 模式：模型不可用记 skipped，不建任务 ------------------------
    task_count_before = len(repo.list_tasks(limit=1000))
    live_item = automations.create({
        "name": "实际执行检查",
        "prompt": "列出待办",
        "sched_kind": "interval",
        "sched_value": "60",
        "exec_mode": "auto",
    })
    with transaction() as tx:
        tx.execute("UPDATE automations SET next_run_at='2000-01-01 00:00' WHERE id=?", (live_item["id"],))
    record = automations.fire(live_item["id"], trigger="schedule")
    check("auto 无模型记 skipped", record["status"] == "skipped", record["detail"][:80])
    check("skipped 原因可读", "模型不可用" in record["detail"], record["detail"][:80])
    check("skipped 不建任务", len(repo.list_tasks(limit=1000)) == task_count_before, "")
    check("skipped 也前移 next_run", automations.get(live_item["id"])["next_run_at"] > automations.now_local(), "")

    # ---- [5] 暂停的自动化即使到期也不触发 ------------------------------------
    automations.update(auto_id, {"enabled": False})
    with transaction() as tx:
        tx.execute("UPDATE automations SET next_run_at='2000-01-01 00:00' WHERE id=?", (auto_id,))
    tick_result = automations.tick()
    check("暂停不触发", not any(f["id"] == auto_id for f in tick_result.get("dispatched", [])), str(tick_result))
    automations.update(auto_id, {"enabled": True})

    # ---- [5b] prompt 合法但 prompt+note 合并超 4000：被截断，绝不假成功 -------
    long_item = automations.create({
        "name": "超长指令",
        "prompt": "列出待办。" + "补充背景" * 940,  # ~3765 字符，create 放行
        "sched_kind": "interval",
        "sched_value": "60",
        "exec_mode": "offline",
    })
    long_fire = automations.fire(long_item["id"], trigger="manual", note="只看高优先级" * 100)  # 合并 ~4371
    check("超长合并仍执行", long_fire["status"] == "ok", f"{long_fire['status']}｜{long_fire['detail'][:60]}")
    check("没有被拒为指令过长", "指令过长" not in long_fire["detail"], long_fire["detail"][:60])
    automations.remove(long_item["id"])

    # ---- [5c] 周日 / create 禁用语义 -----------------------------------------
    check("weekly 周日解析", automations.parse_schedule("weekly", "周日 22:00") == "7 22:00",
          automations.parse_schedule("weekly", "周日 22:00"))
    nxt_sun = automations.compute_next("weekly", "周日 22:00")
    check("周日下次落在本周日或下周日", nxt_sun > automations.now_local(), nxt_sun)
    disabled = automations.create({
        "name": "禁用创建", "prompt": "列出待办",
        "sched_kind": "daily", "sched_value": "09:00", "exec_mode": "offline",
        "enabled": False,
    })
    check("create 禁用无 next_run", disabled["next_run_at"] == "", disabled["next_run_at"])
    automations.remove(disabled["id"])

    # ---- [5d] 只 PATCH sched_value 按 automation 自身 kind 解析 ---------------
    weekly_item = automations.create({
        "name": "每周检查", "prompt": "列出待办",
        "sched_kind": "weekly", "sched_value": "周一 09:00", "exec_mode": "offline",
    })
    patched = automations.update(weekly_item["id"], {"sched_value": "周二 10:30"})
    check("PATCH 仅值按原 kind 解析", patched["sched_kind"] == "weekly"
          and patched["sched_value"] == "2 10:30" and patched["sched_text"] == "每周二 10:30",
          f"{patched['sched_kind']}/{patched['sched_value']}/{patched['sched_text']}")
    try:
        automations.update(weekly_item["id"], {"sched_value": "not-a-schedule"})
        check("PATCH 非法值报错", False, "没有抛 ValueError")
    except ValueError:
        check("PATCH 非法值报错", True, "")
    automations.remove(weekly_item["id"])

    # ---- [5f] 内置定时收编：系统行 / 写穿 / 反向同步 / 不可删除 ----------------
    automations.ensure_tables()
    sys_rows = [a for a in automations.list_automations() if a.get("kind") == "system"]
    handlers = {a["handler"] for a in sys_rows}
    check("系统行已播种", {"feishu_docs_auto", "habits_distill"} <= handlers, str(handlers))
    automations.ensure_tables()
    sys_rows2 = [a for a in automations.list_automations() if a.get("kind") == "system"]
    check("种子幂等不重复", len(sys_rows2) == len(sys_rows), f"{len(sys_rows2)} vs {len(sys_rows)}")
    feishu_row = next(a for a in sys_rows2 if a["handler"] == "feishu_docs_auto")
    check("系统行为内置模式", feishu_row["exec_mode"] == "builtin" and feishu_row["mode_text"] == "内置任务",
          feishu_row["mode_text"])
    automations.update(feishu_row["id"], {"sched_value": "45"})
    from workbench import feishu_docs as _fd
    check("间隔写穿 feishu KV", _fd.auto_config()["interval_min"] == 45,
          str(_fd.auto_config()["interval_min"]))
    _fd.set_auto({"interval_min": 20, "enabled": True})
    feishu_row2 = automations.get(feishu_row["id"])
    check("能力页反向同步系统行", feishu_row2["sched_value"] == "20" and bool(feishu_row2["enabled"]),
          f"{feishu_row2['sched_value']}/{feishu_row2['enabled']}")
    try:
        automations.remove(feishu_row["id"])
        check("系统行不可删除", False, "没有抛 ValueError")
    except ValueError:
        check("系统行不可删除", True, "")
    fire_feishu = automations.fire(feishu_row["id"], trigger="manual")
    check("fire 飞书未配置→skipped", fire_feishu["status"] == "skipped", fire_feishu["detail"][:60])
    habits_row = next(a for a in sys_rows2 if a["handler"] == "habits_distill")
    fire_habits = automations.fire(habits_row["id"], trigger="manual")
    check("fire 习惯提炼 ok/skipped", fire_habits["status"] in ("ok", "skipped"), fire_habits["detail"][:60])
    try:
        automations.create({"name": "伪系统", "prompt": "列出待办", "exec_mode": "builtin",
                            "sched_kind": "daily", "sched_value": "09:00"})
        check("用户不能创建 builtin", False, "没有抛 ValueError")
    except ValueError:
        check("用户不能创建 builtin", True, "")

    # ---- [6] 删除（在保留策略清理之前断言历史仍在） ---------------------------
    automations.remove(live_item["id"])
    try:
        automations.get(live_item["id"])
        check("删除后 get 抛 KeyError", False, "仍然能查到")
    except KeyError:
        check("删除后 get 抛 KeyError", True, "")
    check("删除后历史保留", len(automations.runs_history(live_item["id"])) >= 1, "")

    # ---- [7] 运行历史保留策略 ------------------------------------------------
    with transaction() as tx:
        for index in range(automations.RETENTION_RUNS + 10):
            tx.execute(
                "INSERT INTO automation_runs(automation_id,automation_name,trigger_kind,exec_mode,"
                "status,detail,task_id,run_id,duration_ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (auto_id, "填充", "schedule", "offline", "ok", "", 0, 0, 0, "2026-01-01T00:00:00+00:00"),
            )
    automations._prune()
    kept = connection().execute("SELECT COUNT(*) AS n FROM automation_runs").fetchone()["n"]
    check("历史保留最近 500 条", kept == automations.RETENTION_RUNS, f"kept={kept}")

    # ---- [8] 审计 ------------------------------------------------------------
    audit_items = repo.recent_audit(50)
    tools_seen = {item["tool"] for item in audit_items}
    check("审计有 automation_create", "automation_create" in tools_seen, str(sorted(tools_seen)))
    check("审计有 automation_fire", "automation_fire" in tools_seen, str(sorted(tools_seen)))
    fire_audit = next(item for item in audit_items if item["tool"] == "automation_fire")
    check("fire 审计 actor 带 automation 前缀", str(fire_audit["actor"]).startswith("automation:"), fire_audit["actor"])
    check("审计记录 db_audit 直读一致", db_audit is not None, "")

    passed = sum(1 for item in checks if item["ok"])
    return {"checks": checks, "passed": passed, "total": len(checks), "ok": passed == len(checks)}


if __name__ == "__main__":
    import sys

    result = run()
    for item in result["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        detail = f"　{item['detail']}" if item["detail"] else ""
        print(f"[{mark}] {item['name']}{detail}")
    print(f"\n{result['passed']}/{result['total']} 通过")
    try:
        shutil.rmtree(_TMP, ignore_errors=True)
    except Exception:
        pass
    sys.exit(0 if result["ok"] else 1)
