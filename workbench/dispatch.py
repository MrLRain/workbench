"""统一事件分发器：一处事件发生，微信 + 飞书多个通道同时触达。

之前任务/讨论事件只推微信（ilink.notify），飞书通道只回消息不主动推。
现在把「事件 → 通道」收敛成一张矩阵（imstore.dispatch）：

    事件源                          分发内容                     通道
    ─────────────────────────────────────────────────────────────────
    任务变更（建/改/完成/删）        task 变更卡片               wechat / feishu
    验收进展（提交/通过/打回）       review 结论卡片             wechat / feishu
    讨论进展（每轮主持人总结）       discussion 总结卡片         wechat / feishu
    执行完成（群里/后台执行结束）    run 结果卡片                wechat / feishu

设计原则：
- 各通道独立失败互不影响：微信挂了不影响飞书，飞书挂了不影响主流程。
- 复用通道各自的文案组装：微信文案沿用 ilink.dispatch_*，飞书用同一段文本，
  未来要差异化再拆。分发器只做「矩阵判定 + 多路投递」，不重复造文案。
- 同一 run 完成事件可能由（群内 watcher / runner worker）两处触发：run_id 去重。
- 事件源调用全部 try/except 包裹，推送失败绝不拖垮业务主流程。

对外入口（全部同步函数，调用方在 asyncio.to_thread 里跑）：

    notify(event, text)                 → 矩阵判定后多路投递一段文本
    task_change(kind, task, source)     → 任务变更（复用 ilink 文案）
    review_change(action, task, note)   → 验收进展
    discussion(gid, group, summary, msgs, member_total) → 讨论进展
    run_finished(run, source)           → 执行完成（run_id 去重）
    auto_review_enabled()               → 执行完自动提交验收开关
    submit_auto_review(task_id, note)   → 执行完 doing→review
"""

from __future__ import annotations

import threading
import time
from typing import Any

from workbench import imstore

# run 完成事件去重：run_id → 投递时间戳（群 watcher 与 runner worker 都可能触发）
_seen_runs: dict[int, float] = {}
_seen_lock = threading.Lock()
_RUN_DEDUP_WINDOW = 600  # 秒：10 分钟内同一 run 只投递一次


def _enabled(event: str) -> list[str]:
    """矩阵判定：该事件在哪些通道开启。"""
    return [ch for ch in imstore.DISPATCH_CHANNELS if imstore.dispatch_enabled(event, ch)]


def _deliver(
    event: str, head: str, text: str,
    feishu_at: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """多路投递：每个通道独立尝试，各自记录结果。系统通知与应用内通知中心也在这里落一条。

    feishu_at 是要在飞书 @ 的人（[{"open_id": "ou_…", "name": "张三"}]），只对飞书
    通道生效：用 text 消息的 <at> 语法拼在正文前，其它通道不受影响。
    """
    out: list[dict[str, Any]] = []
    body = (head + "\n" + str(text or "").strip())[: imstore.MAX_TEXT] if head else str(text or "").strip()[: imstore.MAX_TEXT]
    _system_notify(event, head, body)
    # 飞书正文：把 @ 标签拼在最前面（<at open_id> 是飞书 text 消息的官方 @ 语法）
    feishu_body = body
    if feishu_at:
        at_prefix = " ".join(
            f'<at open_id="{a["open_id"]}">@{a.get("name") or "成员"}</at>'
            for a in feishu_at if a.get("open_id")
        )
        if at_prefix:
            feishu_body = (at_prefix + "\n" + body)[: imstore.MAX_TEXT]
    for ch in _enabled(event):
        try:
            if ch == "wechat":
                from workbench import ilink

                res = ilink.notify(body, event)
            elif ch == "feishu":
                from workbench import imgateway

                res = imgateway.push_text("feishu", feishu_body)
            else:
                res = {"ok": False, "why": f"unknown-channel:{ch}"}
        except Exception as exc:
            res = {"ok": False, "why": f"{type(exc).__name__}: {exc}"[:200]}
        res = dict(res)
        res["channel"] = ch
        res["event"] = event
        out.append(res)
    return out


def notify(event: str, text: str, head: str = "") -> list[dict[str, Any]]:
    """通用分发：矩阵判定 + 多路投递。返回每个通道的结果列表。"""
    event = str(event or "").strip().lower()
    if event not in imstore.DISPATCH_EVENTS:
        return []
    return _deliver(event, head, text)


# ---------------------------------------------------------------------------
# 任务变更
# ---------------------------------------------------------------------------

_KIND_LABELS = {
    "created": "新建", "updated": "更新", "completed": "完成", "deleted": "删除",
}


def task_change(kind: str, task: dict[str, Any] | None, source: str = "") -> list[dict[str, Any]]:
    """任务变更分发：文案复用 ilink.dispatch_task_change 的组装逻辑。"""
    from workbench import ilink

    task = task or {}
    tid = task.get("id") or "?"
    title = str(task.get("title") or f"任务 #{tid}")[:120]
    lines = [f"#{tid} {_KIND_LABELS.get(kind, kind)}：{title}"]
    detail = []
    for key, label in (
        ("status_label", "状态"), ("priority_label", "优先级"),
        ("assignee", "负责人"), ("plan_date", "计划日"), ("summary", "说明"),
    ):
        val = task.get(key)
        if val:
            detail.append(f"{label} {str(val)[:60]}")
    if detail:
        lines.append(" · ".join(detail[:4]))
    if source == "web":
        lines.append("来源：网页端")
    elif source == "chat":
        lines.append("来源：对话指令")
    elif source == "ilink":
        lines.append("来源：微信")
    elif source == "feishu":
        lines.append("来源：飞书")
    # 微信通道保持「手机自己发的指令不回推」语义
    if _wechat_skip_source(source):
        channels = [ch for ch in _enabled("task") if ch != "wechat"]
        if not channels:
            return []
        return _deliver_channels("task", channels, "", "\n".join(lines))
    return _deliver("task", "", "\n".join(lines))


def _wechat_skip_source(source: str) -> bool:
    """微信通道里，来自微信自己的指令不再推回微信（回复已经发回去了）。"""
    return str(source or "") in ("ilink",)


def _system_notify(event: str, head: str, body: str) -> None:
    """写一条系统通知（页面铃铛 + 本机原生通知）；失败绝不拖垮业务主流程。"""
    try:
        from workbench import notify as notify_mod

        notify_mod.from_dispatch(event, body, head)
    except Exception:
        pass


def _deliver_channels(event: str, channels: list[str], head: str, text: str) -> list[dict[str, Any]]:
    """只投递指定通道子集（矩阵开关仍要在 _enabled 里成立）。"""
    enabled = _enabled(event)
    targets = [ch for ch in channels if ch in enabled]
    body = (head + "\n" + str(text or "").strip())[: imstore.MAX_TEXT] if head else str(text or "").strip()[: imstore.MAX_TEXT]
    _system_notify(event, head, body)
    out: list[dict[str, Any]] = []
    for ch in targets:
        try:
            if ch == "wechat":
                from workbench import ilink

                res = ilink.notify(body, event)
            elif ch == "feishu":
                from workbench import imgateway

                res = imgateway.push_text("feishu", body)
            else:
                res = {"ok": False, "why": f"unknown-channel:{ch}"}
        except Exception as exc:
            res = {"ok": False, "why": f"{type(exc).__name__}: {exc}"[:200]}
        res = dict(res)
        res["channel"] = ch
        res["event"] = event
        out.append(res)
    return out


def task_result(result: Any, session_id: str = "") -> list[dict[str, Any]]:
    """从一次对话的执行轨迹里提炼任务变更并分发（engine.handle 收尾调用）。"""
    import re

    task_tools = {"task_create", "task_complete", "task_delete", "task_update"}
    # automation: 会话是定时任务自动产生的变更，推 IM 会变成每次触发都骚扰手机
    if str(session_id or "").startswith(("ilink:", "feishu:", "automation:")):
        return []
    actions = result.get("actions") if isinstance(result, dict) else getattr(result, "actions", None)
    out: list[dict[str, Any]] = []
    for act in actions or []:
        if not isinstance(act, dict) or not act.get("ok"):
            continue
        tool = str(act.get("tool") or "")
        if tool not in task_tools:
            continue
        data = act.get("data") or {}
        task = data.get("task") or {}
        if not task:
            found = re.search(r"#(\d+)(?:[：:]\s*([^\n，,。]{1,80}))?", str(act.get("output") or ""))
            if not found:
                continue
            task = {"id": int(found.group(1)), "title": (found.group(2) or "任务").strip()}
        if tool == "task_create":
            kind = "created"
        elif tool == "task_complete":
            kind = "completed"
        elif tool == "task_delete":
            kind = "deleted"
            if not task.get("id"):
                task = {"id": data.get("deleted"), "title": "已删除任务"}
        else:
            kind = "updated"
        out += task_change(kind, task, source="chat")
    return out


# ---------------------------------------------------------------------------
# 验收进展
# ---------------------------------------------------------------------------

_REVIEW_ACTION_LABELS = {
    "submitted": "提交验收", "accepted": "验收通过", "rejected": "验收打回",
}


def review_change(action: str, task: dict[str, Any] | None, note: str = "") -> list[dict[str, Any]]:
    """验收进展分发：提交验收 / 验收通过 / 验收打回。"""
    task = task or {}
    tid = task.get("id") or "?"
    title = str(task.get("title") or f"任务 #{tid}")[:120]
    lines = [f"#{tid} {_REVIEW_ACTION_LABELS.get(action, action)}：{title}"]
    assignee = task.get("assignee")
    if assignee:
        lines.append(f"负责人 {str(assignee)[:60]}")
    review_note = str(task.get("review_note") or note or "").strip()
    if review_note:
        label = "验收意见" if action == "rejected" else "验收说明"
        lines.append(f"{label}：{review_note[:600]}")
    if action == "rejected":
        lines.append("状态已回到「进行中」，按验收意见修改后重新提交")
    elif action == "accepted":
        lines.append("任务已完成归档")
    elif action == "submitted":
        lines.append("等待验收：回复「验收通过 N」或「打回 N：意见」")
    return _deliver("review", "【验收】", "\n".join(lines))


# ---------------------------------------------------------------------------
# 讨论进展
# ---------------------------------------------------------------------------

def discussion(
    gid: int, group: dict[str, Any] | None, summary: dict[str, Any] | None,
    messages: list[dict[str, Any]] | None = None, member_total: int = 0,
) -> list[dict[str, Any]]:
    """一轮讨论收尾分发：复用 ilink.dispatch_discussion 的文案组装。"""
    group, summary, msgs = group or {}, summary or {}, messages or []
    speakers = [
        m.get("speaker") for m in msgs
        if isinstance(m, dict) and m.get("kind") in ("speech", "host")
    ]
    replies = sum(1 for m in msgs if isinstance(m, dict) and m.get("kind") == "reply")
    personal = sum(1 for m in msgs if isinstance(m, dict) and m.get("kind") == "personal")
    attention = sum(
        1 for m in msgs
        if isinstance(m, dict) and (m.get("payload") or {}).get("needs_attention")
    )
    status = "已结束" if group.get("status") == "closed" else "进行中"
    summary_text = str(summary.get("content") or "").strip()
    if summary_text:
        last_line = "主持人总结：" + summary_text[:1200]
    else:
        # 点名直答轮没有主持人总结：直接把被 @ 成员的回复作为本轮内容
        said = [
            m for m in msgs
            if isinstance(m, dict) and m.get("kind") in ("speech", "reply", "host")
            and str(m.get("content") or "").strip()
        ]
        last_line = "点名回应：" + ("；".join(
            f"{m.get('speaker') or '成员'}：{str(m.get('content') or '').strip()}" for m in said
        ) or "（无内容）")[:1200]
    lines = [
        f"群 #{gid}「{str(group.get('topic') or '')[:120] or '（无话题）'}」",
        f"第 {group.get('current_round', 0)} 轮 · {status} · 发言 {len(speakers)} 条 · 组内追问 {replies} 条 · "
        f"个人总结 {personal}/{member_total or '?'} · 待介入 {attention} 人",
        last_line,
    ]
    # 飞书 @ 通知：本轮发言/被追问的成员，绑定了飞书 open_id 的才 @
    feishu_at: list[dict[str, str]] = []
    try:
        from workbench import roles

        at_tokens: list[str] = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            if m.get("kind") in ("speech", "host", "reply", "personal"):
                nm = str(m.get("speaker") or "").strip()
                if nm and nm not in at_tokens:
                    at_tokens.append(nm)
        for nm in at_tokens:
            person = roles.find_by_name(nm)
            if person and person.get("feishu_open_id"):
                feishu_at.append({"open_id": person["feishu_open_id"], "name": nm})
    except Exception:
        pass
    return _deliver("discussion", "【讨论】", "\n".join(lines), feishu_at=feishu_at)


# ---------------------------------------------------------------------------
# 执行完成
# ---------------------------------------------------------------------------

def run_finished(run: dict[str, Any], source: str = "") -> list[dict[str, Any]]:
    """执行完成分发：run_id 去重（群 watcher 与 runner worker 双触发）。"""
    run_id = int(run.get("id") or 0)
    if run_id:
        now = time.time()
        with _seen_lock:
            if now - _seen_runs.get(run_id, 0) < _RUN_DEDUP_WINDOW:
                return []
            _seen_runs[run_id] = now
            if len(_seen_runs) > 500:
                for k in list(_seen_runs)[:200]:
                    _seen_runs.pop(k, None)
    status = str(run.get("status") or "")
    if status not in ("done", "failed", "cancelled"):
        return []
    tid = int(run.get("task_id") or 0)
    label = str(run.get("status_label") or status)
    lines = [
        f"任务 #{tid}「{str(run.get('title') or '')[:80]}」执行{label}",
        f"运行 #{run_id} · {run.get('mode_label') or ''} · "
        f"工具调用 {int(run.get('tool_calls') or 0)} 次 · "
        f"改动 {int(run.get('write_count') or 0)} 个文件 · "
        f"用时 {int(run.get('duration_seconds') or 0)} 秒",
    ]
    summary = str(run.get("summary") or "").strip()
    error = str(run.get("error") or "").strip()
    if summary:
        lines += ["", "交付摘要：", summary[:1500]]
    if error:
        lines += ["", "失败原因：" + error[:600]]
    head = "【执行完成】" if status == "done" else "【执行结束】"
    return _deliver("run", head, "\n".join(lines))


# ---------------------------------------------------------------------------
# 自动验收：执行完成后任务 doing → review
# ---------------------------------------------------------------------------

def auto_review_enabled() -> bool:
    return bool(imstore.get_dispatch().get("auto_review", True))


def submit_auto_review(task_id: int, note: str = "") -> dict[str, Any] | None:
    """执行完成后自动提交验收：doing → review（待验收）。

    任务不在 doing 状态（人工已流转 / 已完成）时返回 None，不抛错不阻塞。
    """
    from workbench import repo

    try:
        task = repo.get_task(int(task_id))
    except KeyError:
        return None
    try:
        if task["status"] == "todo":
            # 任务还没流转过：先置进行中再提交验收，保证状态机路径完整
            task = repo.update_task(int(task_id), status="doing")
        if task["status"] != "doing":
            return None
        return repo.submit_review(int(task_id), str(note or "")[:2000])
    except ValueError:
        return None
