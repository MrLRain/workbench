"""Workbench 命令行入口。

    python -m workbench.cli init              初始化数据库
    python -m workbench.cli demo              灌入演示任务
    python -m workbench.cli index [--force]   向量化代码空间
    python -m workbench.cli chat "指令"       执行一条聊天指令
    python -m workbench.cli chat              进入交互式会话
    python -m workbench.cli stats             打印统计
    python -m workbench.cli export --format print
    python -m workbench.cli check             集成自检（详细对象）
    python -m workbench.cli doctor            安装后自检（人类可读 / --json）
    python -m workbench.cli serve             启动 Web 工作台
    python -m workbench.cli people            列出人员与每人 Agent 总结
    python -m workbench.cli people analyze   重新分析三份材料并重建人员模型
    python -m workbench.cli people matrix    打印能力矩阵
    python -m workbench.cli people prompt 张三    查看某人的 Agent 定义
    python -m workbench.cli people chat 张三 列出待办
    python -m workbench.cli docs index        建立文档索引
    python -m workbench.cli docs toc docs/x.md   查看文档目录
    python -m workbench.cli docs search --query "token 估算"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from workbench.config import settings
from workbench.db import init_db


def _print(value: Any) -> None:
    if isinstance(value, (dict, list)):
        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))
    else:
        print(value)


_STEP_MARK = {
    "ok": "✓", "err": "✗", "warn": "!", "tool": "→", "file": "▤",
    "plan": "▦", "done": "★", "phase": "◈", "think": "…", "note": "·",
}


def _print_run(run: dict[str, Any]) -> None:
    """把一次运行打成人能读的时间线，而不是一坨 JSON。"""
    print(f"运行 #{run['id']} · {run['title']}")
    print(
        f"  任务 #{run['task_id']}　{run['mode_label']}　{run['status_label']}"
        f"　{run['progress']}%　阶段：{run['phase_label']}"
    )
    print(
        f"  开始 {run.get('started_at') or '—'}　结束 {run.get('finished_at') or '—'}"
        f"　工具 {run.get('tool_calls', 0)} 次　改动 {run.get('write_count', 0)} 个文件"
    )
    if run.get("error"):
        print(f"  错误：{run['error']}")

    plan = run.get("plan") or []
    if plan:
        print("\n执行计划：")
        for i, item in enumerate(plan, 1):
            print(f"  {i}. {item}")

    steps = run.get("steps") or []
    if steps:
        print(f"\n时间线（{len(steps)} 步）：")
        for s in steps:
            mark = _STEP_MARK.get(s.get("kind", ""), "·")
            stamp = (s.get("ts") or "")[11:19]
            extra = f"（{s['ms']}ms）" if s.get("ms") else ""
            tool = f" [{s['tool']}]" if s.get("tool") else ""
            print(f"  {mark} [{stamp}] {s['title']}{tool}{extra}")
            detail = str(s.get("detail") or "")
            if detail:
                lines = detail.splitlines()
                for line in lines[:12]:
                    print(f"        {line[:180]}")
                if len(lines) > 12:
                    print(f"        …（还有 {len(lines) - 12} 行，完整内容看页面或导出 Markdown）")

    if run.get("summary"):
        print("\n运行汇总：\n" + run["summary"])


def cmd_init(args: argparse.Namespace) -> None:
    _print(init_db())


def cmd_db(args: argparse.Namespace) -> None:
    """存储后端：信息 / 建表 / 从 SQLite 搬迁。"""
    from workbench import dbio
    from workbench.dbmigrate import inspect, migrate

    action = args.action or "info"
    if action == "migrate":
        report = migrate(
            args.source or str(settings.db_path),
            target_url=args.to or "",
            replace=args.replace,
            dry_run=args.dry_run,
        )
        _print(report)
        return

    info = dbio.describe()
    conn = dbio.connection()
    tables = conn.tables()
    payload: dict[str, Any] = {
        **info,
        "tables": len(tables),
        "rows": {t: conn.count_rows(t) for t in tables},
    }
    if info["backend"] == "mysql":
        row = conn.execute("SELECT VERSION() AS v").fetchone()
        payload["server_version"] = row["v"]
    else:
        local = Path(settings.db_path)
        payload["exists"] = local.is_file()
        payload["size_kb"] = round(local.stat().st_size / 1024) if local.is_file() else 0
    if action == "tables":
        _print(tables)
        return
    if action == "source":
        payload["source_rows"] = inspect(Path(settings.db_path))
    _print(payload)


def cmd_demo(args: argparse.Namespace) -> None:
    from workbench import repo

    init_db()
    if repo.list_tasks(limit=1) and not args.force:
        print("已有任务数据，跳过演示灌入（加 --force 可追加）。")
        return
    samples = [
        ("梳理客户聊天指令的意图规则", "覆盖新建、完成、汇总、导出、代码检索", "done", "high", "张三", ["需求", "后端"], "已梳理 14 类指令并落地规则解析"),
        ("接通外部业务数据库只读查询", "配置 WORKBENCH_EXTERNAL_DB_URL，限制单条 SELECT", "done", "high", "李四", ["数据库"], "已实现 SQLite / Postgres 两种后端与关键字拦截"),
        ("完成代码空间向量化索引", "本地 hashed TF-IDF，无需模型与 API Key", "done", "medium", "张三", ["代码空间", "向量"], "增量索引 + 余弦检索已跑通"),
        ("实现汇总页 A4 打印排版", "分组不跨页、表格行不跨页", "done", "medium", "王五", ["页面"], "已输出独立可打印 HTML，支持另存 PDF"),
        ("补齐任务统计图表", "完成率、优先级、负责人、趋势、标签", "doing", "medium", "王五", ["页面", "统计"], ""),
        ("支持导出 CSV / JSON / Markdown", "CSV 带 BOM，Excel 直接打开不乱码", "todo", "medium", "", ["导出"], ""),
        ("给写操作加审批钩子", "readonly 模式禁写，default 模式逐条审计", "todo", "low", "", ["安全"], ""),
        ("评估是否切换到 LLM 主循环", "WORKBENCH_LLM=1 用 OpenHarness QueryEngine", "todo", "low", "张三", ["架构"], ""),
        ("修复登录超时", "客户反馈偶发 30s 超时，需要复现", "todo", "urgent", "李四", ["缺陷", "后端"], ""),
    ]
    from datetime import datetime, timedelta, timezone

    from workbench.db import transaction

    created: list[tuple[int, str]] = []
    for title, desc, status, priority, assignee, tags, summary in samples:
        task = repo.create_task(
            title=title, description=desc, priority=priority, assignee=assignee,
            tags=tags, summary=summary, source="demo",
        )
        created.append((task["id"], status))
        if status == "done":
            repo.complete_task(task["id"], summary)
        elif status == "doing":
            repo.update_task(task["id"], status="doing")

    # 把时间戳摊到近两周，让统计页的完成趋势和平均耗时有真实分布
    base = datetime.now(timezone.utc)
    with transaction() as conn:
        for i, (task_id, status) in enumerate(created):
            started = base - timedelta(days=13 - i, hours=i % 5)
            finished = started + timedelta(hours=8 + i * 3) if status == "done" else None
            conn.execute(
                "UPDATE tasks SET created_at=?, updated_at=?, completed_at=? WHERE id=?",
                (
                    started.isoformat(timespec="seconds"),
                    (finished or started).isoformat(timespec="seconds"),
                    finished.isoformat(timespec="seconds") if finished else "",
                    task_id,
                ),
            )
    print(f"演示数据已写入 {len(samples)} 条任务（时间戳分布在近 14 天）。")


def cmd_index(args: argparse.Namespace) -> None:
    from workbench import codebase

    init_db()
    _print(codebase.index_codebase(args.force))


def cmd_chat(args: argparse.Namespace) -> None:
    from workbench import engine

    async def one(text: str) -> None:
        result = await engine.handle(text, "cli", use_llm=args.llm or None)
        print(f"\n[{result.mode}] {result.reply}\n")

    if args.message:
        asyncio.run(one(" ".join(args.message)))
        return
    print("Workbench 交互模式（输入 exit / quit 退出，help 查看能力）")
    print(f"模式：{'LLM' if settings.use_llm else '离线规则'}　权限：{settings.permission_mode}")
    while True:
        try:
            text = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if text.lower() in ("exit", "quit", "q"):
            break
        if text:
            asyncio.run(one(text))


def cmd_stats(args: argparse.Namespace) -> None:
    from workbench import repo

    init_db()
    _print(repo.stats())


def cmd_export(args: argparse.Namespace) -> None:
    from workbench.exports import export_tasks

    init_db()
    result = export_tasks(args.format, args.status, save=not args.stdout)
    if args.stdout:
        print(result["content"])
    else:
        _print({k: v for k, v in result.items() if k != "content"})


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    host = args.host or settings.host
    port = args.port or settings.port
    print(f"Workbench: http://{host}:{port}　（打印页 /print，API 文档 /docs）")
    uvicorn.run("workbench.web:app", host=host, port=port, log_level="info")


def cmd_desktop(args: argparse.Namespace) -> None:
    """桌面端：本地服务 + 原生 WebView 窗口。"""
    from workbench.desktop import run

    run(args.port or 0, attach_only=bool(getattr(args, "attach_only", False)))


def cmd_run(args: argparse.Namespace) -> None:
    """任务执行台：派发一条任务给 Agent，跟随打印进度。"""
    from workbench import repo, runner

    init_db()
    action = args.action or "start"

    if action == "selftest":
        from workbench import runner_selftest

        result = runner_selftest.run()
        for item in result["checks"]:
            mark = "PASS" if item["ok"] else "FAIL"
            detail = f"　{item['detail']}" if item["detail"] else ""
            print(f"[{mark}] {item['name']}{detail}")
        print(f"\n{result['passed']}/{result['total']} 通过")
        if not result["ok"]:
            raise SystemExit(1)
        return

    if action == "list":
        rows = runner.list_runs(args.task or None, args.limit)
        if not rows:
            print("还没有执行记录。用法：wb.cmd run start 3 --follow")
            return
        for r in rows:
            print(
                f"#{r['id']:<4} 任务 #{r['task_id']:<4} {r['status']:<9} "
                f"{r['progress']:>3}%  {r['mode_label']}  {r['title'][:44]}"
            )
        return

    if action == "show":
        if not args.task:
            print("用法：wb.cmd run show <运行ID>")
            return
        _print_run(runner.get_run(int(args.task)))
        return

    if action == "cancel":
        if not args.task:
            print("用法：wb.cmd run cancel <运行ID>")
            return
        _print(runner.cancel(int(args.task)))
        return

    if action == "recover":
        result = runner.recover_stale()
        if result["recovered"]:
            print(f"已收尾 {result['recovered']} 条中断的运行：{result['ids']}")
        else:
            print("没有残留的进行中运行。")
        return

    # action == start
    if not args.task:
        print("用法：wb.cmd run start <任务ID> [--mode dry|live|auto] [--follow]")
        return
    try:
        task = repo.get_task(int(args.task))
    except KeyError:
        print(f"任务 #{args.task} 不存在。用 wb.cmd chat 列表 看一下。")
        return
    try:
        started = runner.start(int(args.task), args.mode, getattr(args, "space", "") or None,
                               worktree=args.worktree)
    except (ValueError, OSError) as exc:
        print(f"启动失败：{exc}")
        return
    run_id = int(started["id"])
    print(f"运行 #{run_id} 已启动：{task['title'][:50]}（{started['mode_label']}）")
    if not args.follow:
        print(f"跟进度：wb.cmd run show {run_id}")
        return

    seen = 0

    def show_step(step: dict[str, Any]) -> None:
        nonlocal seen
        seen += 1
        mark = {"ok": "✓", "err": "✗", "warn": "!", "tool": "→", "file": "▤",
                "plan": "▦", "done": "★", "phase": "◈"}.get(step["kind"], "·")
        stamp = (step["ts"] or "")[11:19]
        print(f"  {mark} [{stamp}] {step['title']}")

    final = runner.wait(run_id, timeout=args.timeout, on_step=show_step)
    print(f"\n状态：{final['status_label']}　进度 {final['progress']}%　"
          f"工具 {final['tool_calls']} 次　改动 {final['write_count']} 个文件　共 {seen} 步")
    if final.get("error"):
        print(f"错误：{final['error']}")
    if final.get("summary"):
        print("\n" + final["summary"])
    if final["status"] == "failed":
        raise SystemExit(1)


def cmd_trace(args: argparse.Namespace) -> None:
    """任务链路：一条任务 → 它的运行 → 改了什么、产出了什么、凭什么这么改。"""
    from workbench import repo, trace as tr

    init_db()
    action = args.action or "task"

    if action == "selftest":
        from workbench import trace_selftest

        result = trace_selftest.run()
        for item in result["checks"]:
            mark = "PASS" if item["ok"] else "FAIL"
            detail = f"　{item['detail']}" if item["detail"] else ""
            print(f"[{mark}] {item['name']}{detail}")
        print(f"\n{result['passed']}/{result['total']} 通过")
        if not result["ok"]:
            raise SystemExit(1)
        return

    if action == "tasks":
        rows = tr.list_traced_tasks(args.limit)
        if not rows:
            print("还没有可追溯的任务：先跑一次 wb.cmd run start <任务ID>")
            return
        for r in rows:
            print(
                f"#{r['id']:<4} {r['status']:<7} 运行 {r['run_count']:<3} "
                f"改动 {r['change_count']:<3} {r['title'][:52]}"
            )
        return

    if action == "list":
        data = tr.list_changes(
            task_id=int(args.task) if args.task.isdigit() else 0,
            run_id=int(args.run or 0),
            query=args.q,
            limit=args.limit,
        )
        if not data["changes"]:
            print("没有匹配的修改项。")
            return
        for c in data["changes"]:
            mark = "文档" if c["is_doc"] else "代码"
            print(
                f"写入 #{c['id']:<5} 任务 #{c['task_id']:<4} 运行 #{c['run_id']:<4} "
                f"{mark} {c['op']:<7} {c['path'][:64]}"
            )
        print(f"\n共 {data['count']} 条")
        return

    if action == "diff":
        if not args.task.isdigit():
            print("用法：wb.cmd trace diff <写入ID>")
            return
        d = tr.diff(int(args.task))
        print(f"# {d['path']}　{d['op']}　+{d['added']} -{d['removed']}　({d['kind']})")
        if d.get("note"):
            print(f"（{d['note']}）")
        print(d["diff"] or "（没有文本差异）")
        return

    # action == task
    if not args.task.isdigit():
        print("用法：wb.cmd trace task <任务ID>")
        return
    d = tr.task_trace(int(args.task))
    t = d["task"]
    s = d["stats"]
    print(f"任务 #{t['id']}　{t['title']}")
    print(
        f"状态：{t['status']}　优先级：{t['priority_label']}　"
        f"人天：{t.get('act_days', 0)}/{t.get('est_days', 0)}"
    )
    print(
        f"链路：运行 {s['runs']} 次　修改 {s['changes']} 项（{s['files']} 个文件）　"
        f"产出文档 {s['docs']} 篇　依据 {s['refs']} 条　验证 {s['verify']} 次"
    )

    print(f"\n运行（{len(d['runs'])}）")
    for r in d["runs"]:
        print(
            f"  #{r['id']:<4} {r['status']:<9} {r['mode']:<5} {r['progress']:>3}%　"
            f"改动 {r['change_count']}　文档 {r['doc_count']}　{r['created_at'][:19]}"
        )

    print(f"\n修改项（{len(d['changes'])}）")
    for c in d["changes"]:
        mark = "文档" if c["is_doc"] else "代码"
        print(f"  #{c['id']:<5} {mark} {c['op']:<7} {c['path'][:70]}　运行 #{c['run_id']}")
    if not d["changes"]:
        print("  （还没有落盘改动。只读演练不会改文件，跑 live 才会产生修改项）")

    print(f"\n产出文档（{len(d['docs'])}）")
    for x in d["docs"]:
        print(f"  {x['path'][:70]}　{'新建' if x['created'] else '更新'}　写入 #{x['write_id']}")

    print(f"\n依据：代码 {len(d['refs']['code'])} / 文档 {len(d['refs']['doc'])}")
    for x in d["refs"]["code"][:6]:
        print(f"  代码 {x['path'][:66]}　{x['detail']}")
    for x in d["refs"]["doc"][:6]:
        print(f"  文档 {x['path'][:66]}　{x['title']}")

    if d["verify"]:
        print(f"\n验证（{len(d['verify'])}）")
        for v in d["verify"]:
            print(f"  {v['title']}：{v['detail']}")


def cmd_check(args: argparse.Namespace) -> None:
    from workbench import codebase, docs, engine, runner, spaces

    info: dict[str, Any] = {"python": sys.version.split()[0], "integrations": {}}
    checks = [
        ("openharness.tools.base", "BaseTool / ToolRegistry / ToolResult"),
        ("openharness.permissions.checker", "PermissionChecker"),
        ("openharness.api.openai_client", "OpenAICompatibleClient（可选 LLM）"),
        ("workbench.llm", "CompatOpenAIClient（流式工具碎片兼容）"),
        ("openharness.engine.query_engine", "QueryEngine（可选 LLM）"),
        ("openharness.memory.manager", "跨会话记忆"),
    ]
    for module, label in checks:
        try:
            __import__(module)
            info["integrations"][label] = "OK"
        except Exception as exc:
            info["integrations"][label] = f"FAIL: {type(exc).__name__}: {exc}"
    init_db()
    from workbench import dbio

    info["database"] = dbio.describe()["target"]
    info["db_backend"] = dbio.describe()["backend"]
    active = spaces.active_space()
    info["code_space"] = f"{active['name']}（{active['root']}）"
    info["last_space"] = spaces.last_space_info()
    info["spaces"] = [
        {
            "id": s["id"], "name": s["name"], "root": s["root"],
            "files": s["files"], "active": s["active"],
        }
        for s in spaces.list_spaces()
    ]
    info["codebase"] = codebase.status()
    info["docs"] = docs.status()
    info["permission_mode"] = settings.permission_mode
    info["mode"] = engine.capabilities()["mode"]
    info["tools"] = len(engine.capabilities()["tools"])
    live_ready, live_why = runner._live_ready()
    info["executor"] = {
        "live_ready": live_ready,
        "why": live_why,
        "max_turns": runner.LIVE_MAX_TURNS,
        "runs": len(runner.list_runs(limit=200)),
        "active": len(runner.list_runs(limit=200, active_only=True)),
    }
    from workbench import models, roles, rules, trace

    info["models"] = models.summary()
    info["model_list"] = [
        {"key": m["key"], "model": m["model"], "ready": m["ready"], "default": bool(m.get("is_default"))}
        for m in models.list_models()
    ]
    info["portal"] = {
        "people": len(roles.list_people()),
        "rules": len(rules.list_rules(include_disabled=False)),
        "llm_allowed": models.llm_allowed(),
    }
    info["trace"] = {
        "traced_tasks": len(trace.list_traced_tasks(200)),
        "changes": trace.list_changes(limit=1)["count"],
        "artifacts": dbio.connection().count_rows("run_artifacts"),
    }
    _print(info)


def cmd_doctor(args: argparse.Namespace) -> None:
    """安装后自检：Python / 依赖 / 数据目录 / 数据库 / 空间 / 端口 / DSH。"""
    from workbench import doctor

    report = doctor.run_checks()
    if getattr(args, "json", False):
        _print(report)
        return
    print(doctor.format_report(report))
    if not report["ok"]:
        raise SystemExit(1)


def _resolve_person(name: str) -> dict[str, Any] | None:
    from workbench import roles

    if not name:
        people = roles.list_people()
        return people[0] if people else None
    hit = roles.get_person(name)
    if hit:
        return hit
    return next((p for p in roles.list_people() if name in p["name"]), None)


def cmd_model(args: argparse.Namespace) -> None:
    """模型台账：列出 / 新增 / 设默认 / 删除 / 连通性测试 / 门户开关。"""
    from workbench import models

    init_db()
    action = args.action or "list"

    if action == "list":
        items = models.list_models()
        default = next((m["key"] for m in items if m.get("is_default")), models.ENV_KEY)
        print(f"允许人员 Agent 调用模型：{'是' if models.llm_allowed() else '否'}"
              f"（wb model on 打开）\n")
        for m in items:
            flag = "*" if m["key"] == default else " "
            state = "可用" if m["ready"] else f"不可用：{m['why']}"
            print(f"{flag} {m['key']:<12} {m['model']:<26} {state}")
            print(f"    {m['name']}｜{m['source']}｜{m['base_url'] or '默认端点'}"
                  f"｜key={m['api_key_masked'] or '未配置'}")
        return

    if action == "add":
        item = models.upsert_model({
            "key": args.key, "name": args.name or args.key,
            "model": args.model, "base_url": args.base_url,
            "api_key": args.api_key, "temperature": args.temperature,
            "max_turns": args.max_turns, "is_default": args.default,
            "note": args.note, "enabled": True,
        })
        print(f"已保存模型 {item['key']}（{item['model']}）"
              f"{'，并设为默认' if item.get('is_default') else ''}")
        return

    if action in ("use", "default"):
        models.set_default(args.key)
        print(f"默认模型已切换为 {args.key}")
        return

    if action == "rm":
        models.delete_model(args.key)
        print(f"已删除模型 {args.key}")
        return

    if action == "test":
        result = models.probe(args.key)
        if result["ok"]:
            print(f"连通正常：{result['model']} → {result.get('reply', '')!r}"
                  f"（tokens {result['usage']}）")
        else:
            print(f"连不通：{result.get('error')}")
        return

    if action in ("on", "off"):
        models.set_llm_allowed(action == "on")
        print("人员 Agent 现在" + ("可以" if action == "on" else "不会") + "调用真实模型")
        return

    if action == "wave":
        mapping = models.wave_map()
        wave_name = args.key if args.key in models.WAVES else ""
        if not wave_name:
            print("波次路由（未配置的波次跟随默认模型，改完即时生效）：")
            for wv in models.WAVES:
                cfg = models.resolve_wave(wv)
                tag = mapping.get(wv) or "默认"
                state = "可用" if cfg["ready"] else f"不可用：{cfg['why']}"
                print(f"  {wv:<8} → {tag:<12} {cfg['model']:<26} {state}")
            print("\n设置：wb model wave decision <模型标识>；清除：wb model wave decision -")
            return
        value = (args.value or "").strip()
        key = "" if value in ("", "-") else value
        models.set_wave(wave_name, key)
        cfg = models.resolve_wave(wave_name)
        print(f"波次 {wave_name} → {key or '默认'}（{cfg['model']}）")
        return


def cmd_rule(args: argparse.Namespace) -> None:
    """组内规则：全员 / 角色 / 本人 三层继承。"""
    from workbench import rules

    init_db()
    action = args.action or "list"

    if action == "list":
        items = rules.list_rules()
        if not items:
            print("还没有规则。示例：wb rule add --scope global --title 口径 --content \"回答要给依据\"")
            return
        for scope in rules.SCOPES:
            group = [i for i in items if i["scope"] == scope]
            if not group:
                continue
            print(f"【{rules.SCOPE_LABELS[scope]}】")
            for i in group:
                target = f" · {i['target']}" if i["target"] else ""
                state = "" if i["enabled"] else "（停用）"
                print(f"  #{i['id']} [{i['priority']}] {i['title'] or '未命名'}{target}{state}")
                print(f"      {i['content']}")
        return

    if action == "add":
        item = rules.add_rule({
            "scope": args.scope, "target": args.target, "title": args.title,
            "content": args.content, "priority": args.priority,
        })
        where = rules.SCOPE_LABELS[item["scope"]] + (f"·{item['target']}" if item["target"] else "")
        print(f"已添加规则 #{item['id']}（{where}）：{item['content']}")
        return

    if action == "rm":
        rules.delete_rule(args.id)
        print(f"已删除规则 #{args.id}")
        return

    if action == "export":
        print(rules.export_text())
        return


def cmd_people(args: argparse.Namespace) -> None:
    from workbench import persona, roles, rules

    init_db()
    action = args.action or "list"

    if action in ("add", "set"):
        payload: dict = {"name": args.name}
        if args.role:
            payload["role"] = args.role
        if args.dept:
            payload["department"] = args.dept
        if args.duty:
            payload["duty"] = args.duty
        if args.scope:
            payload["scope"] = args.scope
        if args.model:
            payload["model_key"] = args.model
        if args.llm:
            payload["llm_mode"] = args.llm
        if args.disable:
            payload["enabled"] = False
        elif action == "add":
            payload["enabled"] = True
        try:
            person = roles.upsert_person(payload, "" if action == "add" else args.name)
        except (ValueError, KeyError) as exc:
            print(f"失败：{exc}")
            return
        mode = {"on": "用模型", "off": "只用规则", "inherit": "跟随门户"}[person["llm_mode"]]
        print(
            f"{'已新增' if action == 'add' else '已更新'} [{person['id']}] {person['name']}"
            f" · {person['role_name']} · {person['department'] or '未分组'}"
        )
        print(f"  能力：{len(person['pages'])} 页面 / {len(person['tools'])} 工具；"
              f"范围 {person['data_scope']['label']}；模型 {person['model_key'] or '默认'}（{mode}）；"
              f"{'启用' if person['enabled'] else '停用'}")
        print(f"  {person['summary']}")
        return

    if action in ("skill-add", "skill-remove", "skill-list"):
        from workbench import skills

        if action == "skill-list":
            rows = skills.role_bindings(args.role or None)
            if not rows:
                print("还没有角色技能绑定。用 wb people skill-add --role <key> <skill_id> 绑定。")
                return
            for b in rows:
                print(f"  {b['role_key']:<14} {b['skill_name']}（{b['skill_id']}）"
                      f" · 优先级 {b['priority']} · {'启用' if b['enabled'] else '停用'}")
            return
        if not args.role:
            print("请用 --role 指定角色 key，例如 --role member")
            raise SystemExit(2)
        if not args.name:
            print("请提供技能 id（wb people skill-list 查看已绑定，或看 /api/skills 目录）")
            raise SystemExit(2)
        if action == "skill-add":
            try:
                bindings = skills.bind_role_skill(args.role, args.name)
            except ValueError as exc:
                print(f"失败：{exc}")
                return
            print(f"已绑定角色技能：{args.role} ← {args.name}（当前 {len(bindings)} 项）")
            print("  该角色人员的 Agent 运行任务时按配方执行，新建任务自动附加。")
            return
        skills.unbind_role_skill(args.role, args.name)
        print(f"已移除角色技能：{args.role} ← {args.name}")
        return

    if action == "rules":
        person = _resolve_person(args.name)
        if person is None:
            print("没有找到人员档案")
            return
        detail = rules.detail(person)
        print(f"{person['name']} 生效规则：全员 {detail['counts']['global']} / "
              f"角色 {detail['counts']['role']} / 本人 {detail['counts']['person']}")
        print(detail["text"] or "（无）")
        return

    if action == "model":
        person = _resolve_person(args.name)
        if person is None:
            print("没有找到人员档案")
            return
        try:
            person = roles.upsert_person(
                {"name": person["name"], "model_key": args.model or "",
                 "llm_mode": args.llm or "on"},
                person["id"],
            )
        except (ValueError, KeyError) as exc:
            print(f"失败：{exc}")
            return
        print(f"{person['name']} 绑定模型 {person['model_key'] or '默认'}（{person['llm_mode']}）")
        return

    if action == "disable":
        person = _resolve_person(args.name)
        if person is None:
            print("没有找到人员档案")
            return
        result = roles.delete_person(person["id"])
        print(f"{result['name']}：{result.get('action')} {result.get('message', '')}")
        return

    if action == "selftest":
        import subprocess
        import sys

        raise SystemExit(subprocess.call([sys.executable, "-m", "workbench.portal_selftest"]))

    if action == "analyze":
        result = roles.analyze(force=True)
        print(
            f"已重建 {result['people_count']} 位人员 / "
            f"{result['facts']['pages']} 页面 / {result['facts']['tools']} 工具 / "
            f"{result['facts']['tables']} 张表"
        )
        for warning in result["warnings"]:
            print("  ⚠ " + warning)
        for p in result["people"]:
            print(f"  · {p['name']}（{p['role_name']}）：{p['summary']}")
        return

    if action == "matrix":
        m = roles.matrix()
        labels = " ".join(f"{p['label']:<6}" for p in m["pages"])
        print(f"{'姓名':<8}{'角色':<10} {labels}")
        for r in m["rows"]:
            cells = " ".join(
                f"{('✓' if p['key'] in r['pages'] else '—'):<6}" for p in m["pages"]
            )
            print(f"{r['name']:<8}{r['role_name']:<10} {cells}")
        return

    if action == "export":
        result = roles.export_matrix(args.format)
        if args.stdout:
            print(result["content"])
        else:
            from workbench.config import DATA_DIR

            out = DATA_DIR / "exports" / result["filename"]
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(result["content"], encoding="utf-8")
            print(f"已导出 {result['count']} 人 → {out}")
        return

    person = _resolve_person(args.name)
    if person is None:
        print("没有找到人员档案，先运行：python -m workbench.cli people analyze")
        return

    if action == "prompt":
        print(persona.system_prompt(person))
        return

    if action == "chat":
        message = " ".join(args.message or []).strip()
        if not message:
            print('用法：python -m workbench.cli people chat 张三 "列出待办"')
            return
        result = asyncio.run(persona.PersonaAgent(person).handle(message, "cli"))
        print(f"[{person['name']} 的 Agent] {result['reply']}\n")
        for item in result["actions"]:
            print(f"  · {item['tool']}: {'OK' if item.get('ok') else 'DENY'}")
        if result["navigation"]:
            nav = result["navigation"]
            print(f"  · 页面跳转：{nav['label']} → {nav['url']}（{'允许' if nav['allowed'] else '已拦截'}）")
        for d in result["denied"]:
            print(f"  ⛔ {d['type']} {d['target']}: {d['reason']}")
        return

    people = roles.list_people()
    print(f"共 {len(people)} 位人员（材料：业务需求 + 代码空间 + 数据库）\n")
    for p in people:
        k = p["kpis"] or {}
        print(f"[{p['id']}] {p['name']} · {p['role_name']} · {p['department'] or '未分组'}")
        print(f"    {p['summary']}")
        print(
            f"    Agent：{p['agent_card']['name']}｜{len(p['pages'])} 页面｜{len(p['tools'])} 工具｜"
            f"{k.get('total', 0)} 任务 / {k.get('completion_rate', 0)}% 完成"
        )
        print(f"    来源：{', '.join(p['sources'][:2])}\n")


def cmd_docs(args: argparse.Namespace) -> None:
    from workbench import docs

    init_db()
    action = args.action or "status"
    ws = getattr(args, "space", "") or None

    if action == "index":
        _print(docs.index_docs(args.force, ws=ws))
        return

    if action == "status":
        _print({**docs.status(ws), "docs": docs.list_docs(ws)})
        return

    if action == "selftest":
        from workbench import docs_selftest

        result = docs_selftest.run()
        for item in result["checks"]:
            mark = "PASS" if item["ok"] else "FAIL"
            detail = f"　{item['detail']}" if item["detail"] else ""
            print(f"[{mark}] {item['name']}{detail}")
        print(f"\n{result['passed']}/{result['total']} 通过")
        if not result["ok"]:
            raise SystemExit(1)
        return

    if action == "search":
        query = (args.query or args.doc or "").strip()
        if not query:
            print('缺少检索词。用法：wb.cmd docs search --query "token 估算"')
            return
        print(docs.render_search(docs.search(query, args.k, args.budget, ws=ws)))
        return

    if action == "verify":
        _print(docs.verify_refs((args.doc or "").strip(), ws=ws))
        return

    doc = (args.doc or "").strip()
    if not doc:
        print("缺少文档路径。先用 wb.cmd docs status 看已索引文档，或 wb.cmd docs index 建索引。")
        return

    if action == "toc":
        print(docs.render_toc(docs.toc(doc, ws=ws)))
        return

    if action == "section":
        print(docs.render_section(docs.section(doc, args.heading, args.budget, ws=ws)))
        return

    if action == "measure":
        _print(docs.measure(doc, args.heading, ws=ws))
        return


def cmd_code(args: argparse.Namespace) -> None:
    from workbench import codebase, codewrite, spaces

    init_db()
    action = args.action or "spaces"
    target = (getattr(args, "target", "") or getattr(args, "path", "") or "").strip()

    if action == "selftest":
        from workbench import spaces_selftest

        result = spaces_selftest.run()
        for item in result["checks"]:
            mark = "PASS" if item["ok"] else "FAIL"
            detail = f"　{item['detail']}" if item["detail"] else ""
            print(f"[{mark}] {item['name']}{detail}")
        print(f"\n{result['passed']}/{result['total']} 通过")
        if not result["ok"]:
            raise SystemExit(1)
        return

    if action == "backups":
        r = codewrite.prune_backups(days=args.days, dry_run=not args.prune)
        mode = "已清理" if args.prune else "仅列出未删（加 --prune 真删）"
        print(f"备份保留 {r['days']} 天：过期 {r['count']} 个目录 / "
              f"{r['bytes']/1024/1024:.2f} MB，{mode}")
        for item in r["items"][:20]:
            print(f"  {item['dir']}  {item['bytes']/1024:.1f} KB")
        if len(r["items"]) > 20:
            print(f"  … 其余 {len(r['items'])-20} 个")
        return

    if action == "spaces":
        rows = spaces.list_spaces()
        active = next((r for r in rows if r["active"]), None)
        if active:
            print(f"当前空间：{active['name']}（{active['root']}）")
        last = spaces.last_space_info()
        if last["id"]:
            print(f"上次操作：{last['name']} · {last['at'] or '时间未知'}（重启后仍默认进入）")
        for r in rows:
            mark = "●" if r["active"] else "○"
            state = "" if r["exists"] else "  [目录不存在]"
            print(f"  {mark} #{r['id']:<3} {r['name']:<18} {r['root']}{state}")
            print(f"      {r['files']} 文件 / {r['chunks']} 片段　索引：{r['indexed_at'] or '未索引'}")
        return

    if action == "add":
        if not target:
            print("用法：wb.cmd code add <目录> [--name 名称] [--kind repo|dir|docs] [--no-activate]")
            return
        try:
            sp = spaces.create_space(
                args.name or target, target, kind=args.kind or "repo",
                note=args.note or "", activate=not args.no_activate,
            )
        except spaces.SpaceError as exc:
            print(f"注册失败：{exc}")
            raise SystemExit(1) from exc
        print(f"已注册空间「{sp['name']}」：{sp['root']}" + ("（已切换）" if sp["active"] else ""))
        return

    if action == "use":
        if not target:
            print("用法：wb.cmd code use <空间名称或 ID>")
            return
        try:
            sp = spaces.activate_space(target)
        except spaces.SpaceError as exc:
            print(f"切换失败：{exc}")
            raise SystemExit(1) from exc
        print(f"已切换到「{sp['name']}」：{sp['root']}（{sp['files']} 文件 / {sp['chunks']} 片段）")
        return

    if action == "rm":
        if not target:
            print("用法：wb.cmd code rm <空间名称或 ID>")
            return
        try:
            result = spaces.delete_space(target)
        except spaces.SpaceError as exc:
            print(f"删除失败：{exc}")
            raise SystemExit(1) from exc
        print(f"已删除空间「{result['deleted']['name']}」，当前空间：{result['active']['name']}")
        return

    if action == "index":
        result = codebase.index_codebase(True, target or None)
        print(
            f"索引完成：{result['indexed_files']} 文件 / {result['indexed_chunks']} 片段；"
            f"当前 {result['status']['files']} 文件 / {result['status']['chunks']} 片段"
        )
        return

    if action == "writes":
        for row in codewrite.list_writes(20, target or None):
            flag = "可回滚" if row["can_revert"] else ""
            print(f"#{row['id']:<4} {row['ts'][:19]} {row['op']:<7} {row['path'] or '-':<40} {flag}")
        return

    if action == "run":
        command = (args.command or "").strip()
        if not command:
            print("用法：wb.cmd code run --command \"python -m compileall -q workbench\"")
            return
        try:
            result = codewrite.run_command(command, target or None)
        except codewrite.CodeWriteError as exc:
            print(f"执行失败：{exc}")
            raise SystemExit(1) from exc
        print(result["stdout"] or result["stderr"] or f"exit {result['returncode']}")
        return

    print(f"未知动作：{action}")


def cmd_tree(args: argparse.Namespace) -> None:
    """工作树日志：每次询问落一份 tree.md；习惯从这些记录里离线提炼。"""
    from workbench import habits, tree

    action = args.action or "list"
    if action == "selftest":
        from workbench import tree_selftest

        result = tree_selftest.run()
        for item in result["checks"]:
            mark = "PASS" if item["ok"] else "FAIL"
            detail = f"　{item['detail']}" if item["detail"] else ""
            print(f"[{mark}] {item['name']}{detail}")
        print(f"\n{result['passed']}/{result['total']} 通过")
        if not result["ok"]:
            raise SystemExit(1)
        return

    if not tree.enabled():
        print("工作树日志已关闭（.env 里 WORKBENCH_TREE=0）。")
        return
    init_db()

    if action == "list":
        counts = tree.count_entries()
        print(f"工作树目录：{settings.tree_dir}")
        print(f"运行 {counts['runs']} 棵 · 聊天 {counts['chat']} 个日子\n")
        for e in tree.list_entries(args.limit):
            if e["kind"] == "chat":
                print(f"  {e['mtime']}  聊天 · {e['status_label']}  {e['path']}")
            else:
                state = e["status_label"] or e["status"] or "?"
                print(f"  {e['mtime']}  运行 #{e['run_id']:<5} {state:<5} "
                      f"{e['title'][:44]}  {e['path']}")
        return

    if action == "show":
        target = (args.path or "").strip()
        if not target:
            print("用法：wb.cmd tree show <条目路径 | run:运行ID>，路径用 wb.cmd tree list 查")
            return
        try:
            if target.startswith("run:"):
                out = tree.ensure_run_tree(int(target[4:]))
            else:
                out = tree.read_entry(target)
        except (tree.TreeError, ValueError) as exc:
            print(f"读取失败：{exc}")
            return
        print(out["content"])
        return

    if action == "backfill":
        result = tree.backfill(args.limit)
        print(f"回溯 {result['scanned']} 次已结束的运行：新写 {result['written']} 棵，"
              f"已有 {result['skipped']} 棵。索引：{settings.tree_dir / 'INDEX.md'}")
        return

    # action == habits
    out = habits.distill()
    print((settings.tree_dir / "habits.md").read_text(encoding="utf-8"))
    print(f"样本：{out['sample']}")


def cmd_automations(args: argparse.Namespace) -> None:
    """自动化任务：定时规则 + 服务端真实到点执行（automations.py）。"""
    from workbench import automations

    action = args.action or "list"

    if action == "selftest":
        from workbench import automations_selftest

        result = automations_selftest.run()
        for item in result["checks"]:
            mark = "PASS" if item["ok"] else "FAIL"
            detail = f"　{item['detail']}" if item["detail"] else ""
            print(f"[{mark}] {item['name']}{detail}")
        print(f"\n{result['passed']}/{result['total']} 通过")
        if not result["ok"]:
            raise SystemExit(1)
        return

    init_db()

    if action == "add":
        try:
            item = automations.create({
                "name": args.target or "",
                "prompt": args.prompt or "",
                "sched_kind": args.kind,
                "sched_value": args.value,
                "exec_mode": args.mode,
                "enabled": True,
            })
        except ValueError as exc:
            print(f"创建失败：{exc}")
            raise SystemExit(2) from exc
        print(f"已创建 #{item['id']} {item['name']}")
        print(f"  规则：{item['sched_text']}  模式：{item['mode_text']}")
        print(f"  下次触发：{item['next_run_at'] or '（已暂停）'}")
        return

    if action in ("pause", "enable", "run", "remove") and not args.target:
        print("请提供自动化 ID：wb automations <action> <id>")
        raise SystemExit(2)

    if action == "run":
        record = automations.fire(int(args.target), trigger="manual", note=getattr(args, "note", "") or "")
        mark = {"ok": "完成", "failed": "失败", "skipped": "跳过"}.get(record["status"], record["status"])
        print(f"[{mark}] #{record['automation_id']} {record['automation_name']}（{record['duration_ms']}ms）")
        if record.get("task_id"):
            print(f"  任务 #{record['task_id']} / 运行 #{record['run_id']}")
        print(f"  {record['detail'][:400]}")
        print(f"  下次触发：{record.get('next_run_at', '')}")
        return

    if action == "pause":
        item = automations.update(int(args.target), {"enabled": False})
        print(f"已暂停 #{item['id']} {item['name']}")
        return

    if action == "enable":
        item = automations.update(int(args.target), {"enabled": True})
        print(f"已启用 #{item['id']} {item['name']}，下次触发：{item['next_run_at']}")
        return

    if action == "remove":
        automations.remove(int(args.target))
        print(f"已删除 #{args.target}（运行历史保留）")
        return

    # list
    items = automations.list_automations()
    if not items:
        print("还没有自动化。用 wb automations add <名称> --prompt \"指令\" --kind daily --value 09:00 创建。")
        return
    for item in items:
        state = "▶ 运行中" if item["running"] else {"active":"启用","paused":"暂停","ended":"已结束"}[item["state"]]
        last = ""
        if item["last_status"]:
            last = f"  上次：{item['last_status']} @{item['last_run_at']}"
        print(f"#{item['id']:<4} [{state}] {item['name']}")
        print(f"      {item['sched_text']} · {item['mode_text']} · 共 {item['run_count']} 次{last}")
        print(f"      下次：{item['next_run_at'] or '—'}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="wb", description="Workbench · OpenHarness 任务工作台")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化数据库").set_defaults(func=cmd_init)

    p = sub.add_parser("demo", help="灌入演示任务")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("index", help="向量化代码空间")
    p.add_argument("--force", action="store_true", help="强制全量重建")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("chat", help="执行聊天指令 / 进入交互模式")
    p.add_argument("message", nargs="*")
    p.add_argument("--llm", action="store_true", help="强制使用 LLM 主循环（会产生费用）")
    p.set_defaults(func=cmd_chat)

    sub.add_parser("stats", help="打印统计").set_defaults(func=cmd_stats)

    p = sub.add_parser("export", help="导出任务")
    p.add_argument("--format", default="csv", choices=["csv", "json", "markdown", "print"])
    p.add_argument("--status", default="all")
    p.add_argument("--stdout", action="store_true", help="只把内容打到标准输出，不落盘")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("serve", help="启动 Web 工作台")
    p.add_argument("--host", default="")
    p.add_argument("--port", type=int, default=0)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("desktop", help="启动桌面端（原生 WebView 窗口）")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--attach-only", action="store_true", help="只连接已有服务")
    p.set_defaults(func=cmd_desktop)

    sub.add_parser("check", help="集成自检").set_defaults(func=cmd_check)
    p = sub.add_parser("doctor", help="安装后自检：依赖 / 数据库 / 空间 / 端口 / DSH")
    p.add_argument("--json", action="store_true", help="输出 JSON 报告")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("db", help="存储后端：后端信息 / 从 SQLite 迁移到 MySQL")
    p.add_argument("action", nargs="?", default="info", choices=["info", "tables", "source", "migrate"])
    p.add_argument("--from", dest="source", default="", help="迁移源 SQLite 文件，默认内置库")
    p.add_argument("--to", dest="to", default="", help="目标 MySQL URL，默认读 WORKBENCH_DB_URL")
    p.add_argument("--replace", action="store_true", help="目标非空时先清空")
    p.add_argument("--dry-run", action="store_true", help="只统计源库行数，不写目标")
    p.set_defaults(func=cmd_db)

    p = sub.add_parser("people", help="人员 Agent 门户：材料分析 / 能力矩阵 / 每人对话 / 新增与配置")
    p.add_argument(
        "action", nargs="?", default="list",
        choices=["list", "analyze", "matrix", "prompt", "chat", "export",
                 "add", "set", "rules", "model", "disable", "selftest",
                 "skill-add", "skill-remove", "skill-list"],
    )
    p.add_argument("name", nargs="?", default="", help="人员姓名或 ID（add 时是新人员姓名）")
    p.add_argument("message", nargs="*", help="chat 时的自然语言指令")
    p.add_argument("--format", default="csv", choices=["csv", "markdown", "print"])
    p.add_argument("--stdout", action="store_true", help="导出内容打到标准输出，不落盘")
    p.add_argument("--role", default="", help="角色 key，如 member / lead / analyst")
    p.add_argument("--dept", default="", help="部门")
    p.add_argument("--duty", default="", help="职责一句话")
    p.add_argument("--scope", default="", choices=["", "own", "team", "all"], help="数据范围")
    p.add_argument("--model", default="", help="绑定的模型 key（wb model list 查看）")
    p.add_argument("--llm", default="", choices=["", "inherit", "on", "off"],
                   help="模型开关：on 用模型 / off 只用规则 / inherit 跟随门户")
    p.add_argument("--disable", action="store_true", help="停用该人员")
    p.set_defaults(func=cmd_people)

    p = sub.add_parser("model", help="模型台账：列出 / 新增 / 设默认 / 测试 / 门户开关")
    p.add_argument(
        "action", nargs="?", default="list",
        choices=["list", "add", "use", "default", "rm", "test", "on", "off", "wave"],
    )
    p.add_argument("key", nargs="?", default="env", help="模型标识")
    p.add_argument("value", nargs="?", default="", help="wave 动作的模型标识（- 表示清除）")
    p.add_argument("--name", default="", help="显示名，如 DeepSeek V3")
    p.add_argument("--model", default="", help="模型名，如 deepseek-chat")
    p.add_argument("--base-url", default="", help="OpenAI 兼容端点，如 https://api.deepseek.com")
    p.add_argument("--api-key", default="", help="API Key（只存在本地库）")
    p.add_argument("--temperature", type=float, default=0.2)
    p.add_argument("--max-turns", type=int, default=6)
    p.add_argument("--default", action="store_true", help="保存后设为默认模型")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_model)

    p = sub.add_parser("rule", help="组内规则：全员 / 角色 / 本人 三层继承")
    p.add_argument("action", nargs="?", default="list", choices=["list", "add", "rm", "export"])
    p.add_argument("id", nargs="?", type=int, default=0, help="规则 ID（rm 用）")
    p.add_argument("--scope", default="global", choices=["global", "role", "person"])
    p.add_argument("--target", default="", help="scope=role 时是角色 key；=person 时是人员 ID 或姓名")
    p.add_argument("--title", default="", help="规则标题，如「先结论后明细」")
    p.add_argument("--content", default="", help="规则正文")
    p.add_argument("--priority", type=int, default=50, help="同层内排序，0-100，越大越靠前")
    p.set_defaults(func=cmd_rule)

    p = sub.add_parser("docs", help="文档空间：索引 / 目录 / 取节 / 检索 / 引用校验")
    p.add_argument(
        "action", nargs="?", default="status",
        choices=["index", "status", "toc", "section", "search", "measure", "verify", "selftest"],
    )
    p.add_argument("doc", nargs="?", default="", help="文档路径（search 时可当检索词）")
    p.add_argument("--heading", default="", help="章节标题关键字")
    p.add_argument("--query", default="", help="检索词")
    p.add_argument("--k", type=int, default=5, help="检索返回条数")
    p.add_argument("--budget", type=int, default=0, help="token 预算，0 用默认值")
    p.add_argument("--force", action="store_true", help="强制全量重建索引")
    p.add_argument("--space", default="", help="空间名称或 ID，默认当前工作空间")
    p.set_defaults(func=cmd_docs)

    p = sub.add_parser("code", help="代码空间：列出 / 增加 / 切换 / 删除 / 索引 / 写记录 / 命令")
    p.add_argument(
        "action", nargs="?", default="spaces",
        choices=["spaces", "add", "use", "rm", "index", "writes", "run", "selftest", "backups"],
    )
    p.add_argument("path", nargs="?", default="", help="目录路径或空间名称/ID")
    p.add_argument("--name", default="", help="空间名称，默认用目录名")
    p.add_argument("--kind", default="repo", choices=["repo", "dir", "docs"])
    p.add_argument("--note", default="")
    p.add_argument("--no-activate", action="store_true", help="注册后不切换")
    p.add_argument("--target", default="", help="目标空间名称/ID（index / writes / run 用）")
    p.add_argument("--command", default="", help="run 的白名单命令")
    p.add_argument("--days", type=int, default=14, help="backups 保留天数")
    p.add_argument("--prune", action="store_true", help="backups 真删（默认只列不删）")
    p.set_defaults(func=cmd_code)

    p = sub.add_parser("run", help="执行台：把任务派给 Agent，跟进进度 / 停止 / 自测")
    p.add_argument(
        "action", nargs="?", default="start",
        choices=["start", "list", "show", "cancel", "recover", "selftest"],
    )
    p.add_argument("task", nargs="?", default="", help="任务 ID（list/show/cancel 时是运行 ID）")
    p.add_argument("--mode", default="auto", choices=["auto", "dry", "live"],
                   help="auto=能执行就执行；dry=只读演练；live=真改代码")
    p.add_argument("--space", default="", help="空间名称或 ID，默认当前工作空间")
    p.add_argument("--worktree", action="store_true", help="从当前 HEAD 创建独立工作区执行")
    p.add_argument("--follow", action="store_true", help="跟随打印每一步进度")
    p.add_argument("--limit", type=int, default=20, help="list 返回条数")
    p.add_argument("--timeout", type=float, default=900, help="follow 最长等待秒数")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("trace", help="链路：通过任务查修改项 / 产出文档 / 依据")
    p.add_argument(
        "action", nargs="?", default="task",
        choices=["task", "list", "diff", "tasks", "selftest"],
    )
    p.add_argument("task", nargs="?", default="", help="任务 ID（diff 时是写入 ID）")
    p.add_argument("--run", type=int, default=0, help="按运行 ID 过滤")
    p.add_argument("--q", default="", help="按文件路径过滤")
    p.add_argument("--limit", type=int, default=50, help="list/tasks 返回条数")
    p.set_defaults(func=cmd_trace)

    p = sub.add_parser("tree", help="工作树日志：每次询问落一份 tree.md；习惯从这里提炼")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "show", "backfill", "habits", "selftest"])
    p.add_argument("path", nargs="?", default="", help="show 用：条目相对路径，或 run:运行ID")
    p.add_argument("--limit", type=int, default=40, help="list 的条数 / backfill 最多回溯多少次运行")
    p.set_defaults(func=cmd_tree)

    p = sub.add_parser("automations", help="自动化任务：定时规则 + 服务端真实到点执行")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "add", "pause", "enable", "run", "remove", "selftest"])
    p.add_argument("target", nargs="?", default="", help="pause/enable/run/remove 用：自动化 ID；add 用：名称")
    p.add_argument("--prompt", default="", help="add 用：到点执行的指令（走聊天指令同一套解析）")
    p.add_argument("--kind", default="daily", choices=["interval", "daily", "weekdays", "weekly", "once", "cron"], help="add 用：调度类型")
    p.add_argument("--value", default="09:00", help="add 用：调度值（30 / 09:30 / 周一 09:30 / cron 表达式）")
    p.add_argument("--mode", default="offline", choices=["offline", "auto"], help="add 用：执行模式")
    p.add_argument("--note", default="", help="run 用：本次补充要求（offline 拼进指令，auto 注入执行 prompt）")
    p.set_defaults(func=cmd_automations)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
