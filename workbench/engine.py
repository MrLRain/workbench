"""聊天指令调度：把自然语言映射到 OpenHarness 工具注册表。

默认走**离线规则模式**（零 API 费用、确定性、可回归测试）。
设置 ``WORKBENCH_LLM=1`` 且配置 ``OPENAI_API_KEY`` 后，切换到
**OpenHarness QueryEngine + OpenAICompatibleClient** 的真实 agent loop，
两条路径共用同一个 ToolRegistry / PermissionChecker / 审计层。
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from workbench import repo, spaces, tree
from workbench.config import settings
from workbench.db import audit
from workbench.tools import runtime

SYSTEM_PROMPT = """你是 Workbench 任务助理，服务于一个本地 Agent 工作台。
你可以管理待办与已完成任务、生成汇总与统计、导出与打印排版、
查询数据库、读写代码空间、读写跨会话记忆。

代码空间是可选、可增加的：先用 code_spaces 查看，必要时用 code_space_use 切换，
或用 code_space_add 把新目录注册成空间。
改代码的流程：code_search / code_read 定位 → 优先用 code_patch 做局部替换
（old 必须唯一匹配），整文件重写才用 code_write → 用 code_run 跑编译或测试验证
（只支持白名单命令）→ 改错时用 code_writes 找到写入 ID，再 code_revert 回滚。
所有写入都有备份，删除进回收站。不要绕过工具直接操作文件系统。
用中文简洁回答。需要改变数据或了解实际情况时必须调用工具，不要编造。
"""

EXAMPLES = [
    "今天做什么",
    "本周计划",
    "把 修复登录超时 排到明天",
    "加个任务：修复登录超时 #后端 高优先级 2人天",
    "开群：接口超时治理 成员：张三、李四",
    "群 话题：网关超时怎么分级",
    "推进群",
    "执行 23 / 跑一下任务 修复登录",
    "提交验收 23 说明：接口已测完",
    "验收通过 23",
    "打回 23 意见：重试逻辑没做幂等",
    "完成 3，汇总：已定位并修复",
    "列出待办",
    "看看已完成",
    "汇总",
    "统计",
    "导出 csv / 导出打印页",
    "索引代码空间",
    "有哪些代码空间",
    "切到 py-agent-shell 空间",
    "搜代码 权限判定",
    "读文件 workbench/config.py",
    "把 tools.py 里的超时改成 30 秒",
    "跑一遍编译验证",
    "查数据库 SELECT * FROM tasks LIMIT 5",
    "记住 客户偏好 A4 打印排版",
    "帮助",
]


@dataclass
class CommandResult:
    reply: str
    actions: list[dict[str, Any]] = field(default_factory=list)
    view: str = ""
    session_id: str = "default"
    mode: str = "rules"
    error: str = ""
    message_id: int = 0     # 这次回复在 messages 表里的编号


# ---------------------------------------------------------------------------
# 离线规则解析
# ---------------------------------------------------------------------------

_PRIORITY_MAP = {"紧急": "urgent", "高": "high", "中": "medium", "低": "low"}
_STATUS_HINT = re.compile(r"(urgent|high|medium|low)", re.I)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" 　:：,，。!！?？")


def _extract_meta(text: str) -> tuple[str, dict[str, Any]]:
    """从指令里剥离 #标签 / 负责人 / 优先级 / 日期。

    删除只用「切片替换匹配区间」，不用 str.replace 全局替换——否则
    「中文乱码」里的「中」会被当成中优先级，把整句话里的「中」全删掉。
    """
    meta: dict[str, Any] = {}
    tags = re.findall(r"#([\w\u4e00-\u9fff-]{1,20})", text)
    if tags:
        meta["tags"] = tags[:6]
        text = re.sub(r"#[\w\u4e00-\u9fff-]{1,20}", " ", text)

    patterns = (
        ("assignee", r"(?:负责人|指派给|assigned\s+to)\s*[:：]?\s*([\w\u4e00-\u9fff-]{1,20})", 1),
        ("due_date", r"(\d{4}-\d{2}-\d{2})", 0),
        # 先认「高优先级」这种显式写法，再认独立成词的「紧急 / 高 / 中 / 低」
        ("priority", r"(紧急|高|中|低)\s*优先级", 0),
        ("priority", r"(?:^|[\s,，、])(紧急|高|中|低)(?=[\s,，、]|$)", 0),
    )
    for key, pattern, group in patterns:
        if key in meta and key != "priority":
            continue
        m = re.search(pattern, text)
        if not m:
            continue
        raw = m.group(group) if group else m.group(1)
        if key == "priority":
            if "priority" in meta:
                continue
            meta["priority"] = _PRIORITY_MAP.get(raw, "medium")
        else:
            meta[key] = raw
        text = text[:m.start()] + " " + text[m.end():]
    return _clean(text), meta


_WEEKDAY_CN = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6, "七": 6}


def _parse_day(text: str) -> str:
    """把「今天 / 明天 / 后天 / 周四 / 下周三 / 11-20」解析成 YYYY-MM-DD，认不出返回空串。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", raw)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return ""
    m = re.search(r"(\d{1,2})\s*[-/月]\s*(\d{1,2})", raw)
    if m:
        try:
            return date(base.year, int(m.group(1)), int(m.group(2))).isoformat()
        except ValueError:
            return ""
    if "大后天" in raw:
        return (base + timedelta(days=3)).strftime("%Y-%m-%d")
    if "后天" in raw:
        return (base + timedelta(days=2)).strftime("%Y-%m-%d")
    if "明天" in raw or "明日" in raw:
        return (base + timedelta(days=1)).strftime("%Y-%m-%d")
    if "今天" in raw or "今日" in raw:
        return base.strftime("%Y-%m-%d")
    m = re.search(r"(下)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天七])", raw)
    if m:
        delta = _WEEKDAY_CN.get(m.group(2), 0) - base.weekday()
        if m.group(1):
            delta += 7
        elif delta < 0:
            delta += 7  # 本周已过，按下一周同一天算
        return (base + timedelta(days=delta)).strftime("%Y-%m-%d")
    return ""


def _plan_one(text: str) -> list[tuple[str, dict[str, Any]]]:
    t = _clean(text)
    if not t:
        return []

    # --- 帮助 / 元信息 ---
    if re.fullmatch(r"(帮助|help|/?help|能做什么|怎么用|指令|命令列表|功能)", t, re.I):
        return [("__help__", {})]
    if re.search(r"(几点|当前时间|现在几点|current time)", t, re.I):
        return [("current_time", {})]

    # --- 长期记忆 ---
    m = re.search(r"(?:记住|记一下|记下来|remember)\s*[:：]?\s*(.+)", t, re.I)
    if m:
        content = m.group(1).strip()
        return [("memory_remember", {"title": content[:24], "content": content})]
    if re.search(r"(回忆|想起|记过什么|记忆里|recall)", t, re.I):
        return [("memory_recall", {"query": re.sub(r"回忆|想起|记过什么|记忆里|recall", "", t, flags=re.I).strip() or "全部"})]

    # --- 数据库 ---
    if re.match(r"^\s*(select|with|show|describe|explain)\b", t, re.I):
        return [("db_query", {"sql": t})]
    m = re.search(
        r"(?:查数据库|查一下数据库|查询数据库|数据库查询|执行\s*sql|run\s+sql|sql|查询|执行)"
        r"\s*[:：]?\s*((?:select|with|show|describe|explain)\b.+)",
        t, re.I,
    )
    if m:
        return [("db_query", {"sql": m.group(1).strip()})]
    if re.search(r"(有哪些表|表结构|表列表|数据库.*(?:表|状态)|db tables)", t, re.I):
        return [("db_tables", {})]

    # --- 导出 / 打印 ---
    # 必须以导出类动词开头，否则「修复导出中文乱码」这类任务标题会被误判。
    m = re.match(r"^(?:请|帮我|麻烦)?\s*(导出|export|打印|生成打印页|print)\s*(.*)$", t, re.I)
    if m and not re.search(r"^(新建|新增|创建|添加|加个|待办|todo)", t, re.I):
        head, tail = m.group(1).lower(), m.group(2).strip().lower()
        if head.startswith("打印") or head.startswith("print") or re.search(r"(打印|排版|pdf|html)", tail):
            return [("task_export", {"format": "print", "status": "all"})]
        found = re.search(r"(csv|json|markdown|md)", tail)
        raw = found.group(1) if found else "csv"
        fmt = {"md": "markdown", "csv": "csv", "json": "json", "markdown": "markdown"}[raw]
        return [("task_export", {"format": fmt, "status": "all"})]

    # --- 代码空间索引（动词须在句首，避免「搜代码 向量化」被当成重建索引） ---
    if re.match(r"^(?:请|帮我|麻烦)?\s*(索引|重建索引|重新索引|重新扫描|向量化|重新向量化|index|code\s*index)", t, re.I):
        return [("code_index", {"force": bool(re.search(r"(强制|全量|force)", t, re.I))})]

    # --- 新建任务：放在查询 / 汇总规则之前，否则「待办：写周报」会被「周报」抢走 ---
    m = re.match(
        r"^(?:请|帮我|麻烦)?\s*(新建|新增|创建|添加|加个|加一个|建个|建一个|来个|下任务|下达任务|派个任务|待办|todo|add task)"
        r"\s*[:：]?\s*(.+)",
        t, re.I,
    )
    if m and not re.fullmatch(r"(列表|清单|有哪些|有什么|全部|所有|呢|吗|\?|？)", m.group(2).strip()):
        body, meta = _extract_meta(m.group(2))
        body = re.sub(r"^(一个|个)?\s*(任务|待办事项|待办)\s*[:：,，]?\s*", "", body).strip()
        if body:
            desc_m = re.search(r"(?:描述|说明)\s*[:：]\s*(.+)", body)
            description = ""
            if desc_m:
                description = desc_m.group(1).strip()
                body = body[:desc_m.start()].strip()
            # 「2 人天」「1.5人天」→ est_days
            est_days = 0.0
            days_m = re.search(r"(\d+(?:\.\d+)?)\s*个?\s*人天", body)
            if days_m:
                est_days = float(days_m.group(1))
                body = (body[:days_m.start()] + body[days_m.end():]).strip(" 　,，、")
            # 「今天 / 明天 / 周四」→ plan_date
            plan_date = ""
            day_m = re.search(r"(今天|明天|明日|后天|大后天|下?\s*(?:周|星期|礼拜)[一二三四五六日天])", body)
            if day_m:
                plan_date = _parse_day(day_m.group(1))
                if plan_date:
                    body = (body[:day_m.start()] + body[day_m.end():]).strip(" 　,，、")
            return [("task_create", {
                "title": body[:200], "description": description,
                "est_days": est_days, "plan_date": plan_date, **meta,
            })]

    # --- 文档空间：目录 / 检索（放在代码规则之前，避免「查文档」被当成搜代码） ---
    if re.search(r"(文档目录|文档大纲|文档结构|看目录|doc\s*toc)", t, re.I):
        found = re.search(r"([\w./\\-]+\.(?:md|markdown|txt|rst))", t, re.I)
        if found:
            return [("doc_toc", {"doc": found.group(1)})]
    if re.search(r"(搜文档|文档里找|文档检索|查文档|文档中查|doc\s*search)", t, re.I):
        q = re.sub(r"(搜文档|文档里找|文档检索|查文档|文档中查|帮我|请问|一下|的|吗|？|\?)", " ", t)
        q = _clean(q) or t
        return [("doc_search", {"query": q, "k": 5})]

    # --- 代码空间注册表：列空间 / 切换 ---
    if re.search(r"(有哪些|列出|查看|显示|所有).{0,4}空间|空间列表|代码空间在哪", t, re.I):
        return [("code_spaces", {})]
    m = re.search(r"(?:切换?到|使用|进入|换成)\s*([\w\u4e00-\u9fa5.@-]+)\s*(?:代码)?空间", t)
    if m:
        return [("code_space_use", {"space": _clean(m.group(1))})]

    # --- 代码空间：读 / 精确查 / 列文件 / 概览 ---
    m = re.search(r"(?:读取?|打开|查看|cat|read)\s*(?:文件)?\s*[:：]?\s*([\w./\\-]+\.[A-Za-z0-9]+)", t, re.I)
    if m:
        return [("code_read", {"path": m.group(1)})]
    m = re.search(r"(?:grep|精确查找|精确搜索)\s*[:：]?\s*(.+)", t, re.I)
    if m:
        return [("code_grep", {"query": m.group(1).strip()})]
    if re.search(r"(有哪些文件|文件列表|列出文件|glob|代码空间.*(?:多少|概览|统计|分布))", t, re.I):
        tool = "code_outline" if re.search(r"概览|分布|多少", t) else "code_glob"
        pattern = re.search(r"([\w./-]+\.\w+|[\w-]{3,})", re.sub(r"有哪些文件|文件列表|列出文件|glob|代码空间|的|概览|统计|分布", "", t))
        return [(tool, {"pattern": pattern.group(1)} if pattern and tool == "code_glob" else {})]

    # --- 任务：完成 / 删除 / 更新 ---
    m = re.search(r"(?:完成|搞定|做完|关闭|标记.*(?:完成|已完)|done|finish)\s*#?(\d+)?\s*(.*)", t, re.I)
    if m and re.search(r"完成|搞定|做完|关闭|done|finish|标记", t, re.I):
        summary_m = re.search(r"(?:汇总|说明|备注)\s*[:：]\s*(.+)", t)
        args: dict[str, Any] = {}
        if m.group(1):
            args["task_id"] = int(m.group(1))
        rest = _clean(re.sub(r"(?:汇总|说明|备注)\s*[:：].*", "", m.group(2) or ""))
        rest = re.sub(r"^(?:任务|把|将|标记为|标为|标记|为?已完成|一下|了)\s*", "", rest).strip()
        if rest and "task_id" not in args:
            args["query"] = rest
        if summary_m:
            args["summary"] = summary_m.group(1).strip()
        if "task_id" in args or args.get("query"):
            return [("task_complete", args)]
    m = re.search(r"(?:删除|移除|删掉)\s*(?:任务)?\s*#?(\d+)", t)
    if m:
        return [("task_delete", {"task_id": int(m.group(1))})]
    m = re.search(r"(?:把|将)\s*#?(\d+)\s*(?:改|设|设置|更新|调整)\s*为?\s*(.+)", t)
    if m:
        target, tail = int(m.group(1)), m.group(2)
        fields: dict[str, Any] = {"task_id": target}
        for word, value in _PRIORITY_MAP.items():
            if word in tail:
                fields["priority"] = value
                break
        if "已完成" in tail or "done" in tail.lower():
            fields["status"] = "done"
        elif "进行中" in tail:
            fields["status"] = "doing"
        elif "待办" in tail:
            fields["status"] = "todo"
        who = re.search(r"(?:负责人|指派给)\s*([\w\u4e00-\u9fff-]{1,20})", tail)
        if who:
            fields["assignee"] = who.group(1)
        if len(fields) > 1:
            return [("task_update", fields)]

    # --- 计划：看今天 / 排期（放在任务 CRUD 之后，避免抢「加个任务…排到明天」） ---
    if re.search(r"(计划|排期|安排|有什么活|做什么|干啥)", t) and re.search(
        r"(今天|今日|明天|本周|这周|这礼拜|周计划|下周)", t
    ):
        if re.search(r"(本周|这周|这礼拜|周计划|下周)", t):
            return [("plan_view", {"week": True, "day": _parse_day(t)})]
        return [("plan_view", {"day": _parse_day(t)})]

    # 移出计划 / 取消排期
    m = re.match(
        r"^(?:请|帮我|麻烦)?\s*(?:把|将)?\s*(.+?)\s*"
        r"(?:移出计划|移出排期|取消排期|取消计划|不排了|从计划里(?:拿掉|去掉|删掉))",
        t,
    )
    if m:
        return [("plan_move", {"target": m.group(1).strip(" ：:，,"), "day": ""})]

    m = re.match(
        r"^(?:请|帮我|麻烦)?\s*(?:把|将)?\s*(.+?)\s*"
        r"(?:排到|安排到|排进|挪到|移到|放到|改到|排|安排)\s*(.*)$",
        t,
    )
    if m:
        target = m.group(1).strip(" ：:，,")
        tail = m.group(2).strip()
        if re.search(r"(移出|取消|清空|不排)", tail):
            return [("plan_move", {"target": target, "day": ""})]
        day = _parse_day(tail)
        if day:
            return [("plan_move", {"target": target, "day": day})]

    # --- 汇总 / 统计（同样要求动词在句首） ---
    m = re.match(
        r"^(?:请|帮我|麻烦|看看|查看|显示|给我|生成|输出|来个)?\s*"
        r"(汇总|总结|周报|日报|报告|summary)",
        t, re.I,
    )
    if m:
        days = re.search(r"最近\s*(\d+)\s*天", t)
        return [("task_summary", {"days": int(days.group(1)) if days else None})]
    if re.match(
        r"^(?:请|帮我|麻烦|看看|查看|显示|给我|生成|输出|来个)?\s*"
        r"(统计|报表|看板|趋势|完成率|stats|chart|统计图)",
        t, re.I,
    ):
        return [("task_stats", {})]

    # --- 查询任务 ---
    if re.search(r"(已完成|做完的|历史任务|done list)", t, re.I):
        return [("task_list", {"status": "done"})]
    if re.search(r"(待办|任务列表|列出任务|有什么任务|看看任务|显示任务|list tasks|所有任务|全部任务)", t, re.I):
        status = "all" if re.search(r"所有|全部", t) else "todo"
        return [("task_list", {"status": status})]

    # --- IM 下活：群讨论遥控（开群 / 发话题 / 推进） ---
    m = re.match(
        r"^(?:请|帮我|麻烦)?\s*(?:开个?群|建个?群|开群讨论|开群|拉个?群|建群)"
        r"\s*[:：]?\s*(.*)",
        t,
    )
    if m:
        rest = (m.group(1) or "").strip()
        # 「开群：话题 成员：张三、李四」里的成员部分
        members: list[str] = []
        mem_m = re.search(r"(?:成员|成员名单|参与人?|找人?)\s*[:：]\s*([^\n]+)", rest)
        if mem_m:
            members = [x.strip() for x in re.split(r"[、,，/和\s]+", mem_m.group(1)) if x.strip()]
            rest = (rest[: mem_m.start()] + rest[mem_m.end():]).strip()
        rounds = 0 if re.search(r"(无限聊|不限轮)", rest) else 3
        return [("group_create", {
            "topic": re.sub(r"(?:无限聊|不限轮)", "", rest).strip()[:200],
            "members": members, "max_rounds": rounds,
        })]
    m = re.match(
        r"^(?:群\s*(?:#?(\d+))?\s*)?(?:话题|发话题|群话题|说个?话题|topic)\s*[:：]\s*(.+)",
        t,
    )
    if m:
        gid = int(m.group(1) or 0)
        return [("group_topic", {"gid": gid, "content": m.group(2).strip()[:1000]})]
    if re.match(r"^(?:请|帮我|麻烦)?\s*(?:推进群|群推进|推进一轮|推一轮|让群里聊聊|群讨论.*(?:推进|继续))", t):
        focus_m = re.search(r"(?:重点|要求|聚焦|focus)\s*[:：]\s*(.+)", t)
        gid_m = re.search(r"群\s*#?(\d+)", t)
        return [("group_step", {
            "gid": int(gid_m.group(1)) if gid_m else 0,
            "focus": (focus_m.group(1).strip()[:400] if focus_m else ""),
        })]

    # --- IM 下活：任务执行 + 验收 ---
    m = re.match(
        r"^(?:请|帮我|麻烦)?\s*(?:执行|跑一下?|运行|开工|跑任务|执行任务)"
        r"\s*(?:任务)?\s*#?(\d+)?\s*[:：]?\s*(.*)",
        t,
    )
    if m and not re.search(r"(测试|test)", t):
        args: dict[str, Any] = {}
        if m.group(1):
            args["task_id"] = int(m.group(1))
        elif m.group(2).strip():
            args["query"] = m.group(2).strip()[:120]
        return [("task_run", args)]
    m = re.match(
        r"^(?:提交验收|提交?复核|submit review)\s*#?(\d+)?\s*(.*)", t, re.I,
    )
    if m:
        return [("task_review", {
            "action": "submit",
            **({"task_id": int(m.group(1))} if m.group(1) else {"query": (m.group(2) or "").strip()[:120]}),
            **({"note": note} if (note := re.search(r"(?:说明|备注)\s*[:：]\s*(.+)", t)) else {}),
        })]
    m = re.match(
        r"^(?:验收通过|通过验收|验收\s*#?(\d+)|accept)\s*#?(\d+)?", t, re.I,
    )
    if m and re.search(r"验收通过|通过验收|accept", t, re.I):
        tid = int(m.group(1) or m.group(2) or 0)
        return [("task_review", {"action": "accept", "task_id": tid})]
    m = re.match(
        r"^(?:打回|验收打回|驳回|reject)\s*#?(\d+)?\s*[:：]?\s*(.*)", t, re.I,
    )
    if m and re.search(r"打回|驳回|reject", t, re.I):
        note_m = re.search(r"(?:意见|理由|原因)\s*[:：]\s*(.+)", t)
        note = (note_m.group(1).strip() if note_m else (m.group(2) or "").strip())[:800]
        return [("task_review", {
            "action": "reject",
            **({"task_id": int(m.group(1))} if m.group(1) else {}),
            "note": note,
        })]

    # --- 代码语义检索（也是兜底：直接问代码问题） ---
    if re.search(r"(搜代码|找代码|代码里|代码.*(?:在哪|哪里|怎么|如何)|搜一下|查找代码|code search|实现|函数|类|模块)", t, re.I):
        q = re.sub(r"(搜代码|找代码|代码里|代码|搜一下|查找|在哪|哪里|帮我|请问|一下|的|吗|？|\?)", " ", t)
        q = _clean(q) or t
        return [("code_search", {"query": q, "top_k": 6})]

    # 兜底：把整句当检索词，尽量给出有用结果
    return [("code_search", {"query": t[:120], "top_k": 5})]


def plan(message: str) -> list[tuple[str, dict[str, Any]]]:
    segments = [
        s.strip() for s in re.split(r"[；;]|，然后|然后再|接着|, then ", message)
        if s.strip()
    ][:3]
    plans: list[tuple[str, dict[str, Any]]] = []
    for seg in segments:
        plans.extend(_plan_one(seg))
    return plans[:5]


def _help_text() -> str:
    catalog = runtime.catalog()
    lines = ["Workbench 可以做这些事（聊天框直接说就行）：", ""]
    lines += [f"  {i + 1}. {e}" for i, e in enumerate(EXAMPLES)]
    lines += ["", f"已注册 {len(catalog)} 个 OpenHarness 工具："]
    groups: dict[str, list[str]] = {}
    for item in catalog:
        prefix = item["name"].split("_")[0]
        groups.setdefault(prefix, []).append(item["name"])
    for prefix, names in groups.items():
        lines.append(f"  · {prefix}: {', '.join(names)}")
    lines += [
        "",
        f"权限模式：{settings.permission_mode}　"
        f"代码空间：{spaces.active_space()['name']}（{spaces.space_root()}）",
        f"外部数据库：{settings.external_db_url or '未配置（内置工作台库始终可用）'}",
    ]
    return "\n".join(lines)


async def _run_rules(message: str) -> CommandResult:
    plans = plan(message)
    actions: list[dict[str, Any]] = []
    replies: list[str] = []
    view = ""
    for name, args in plans:
        if name == "__help__":
            replies.append(_help_text())
            actions.append({"tool": "help", "ok": True, "output": "能力清单"})
            continue
        result = await runtime.call(name, args)
        actions.append(result)
        prefix = "⛔ " if result.get("denied") else ("⚠️ " if not result["ok"] else "")
        replies.append(f"{prefix}{result['output']}")
        if result.get("view"):
            view = result["view"]
    reply = "\n\n".join(replies) if len(replies) > 1 else (replies[0] if replies else "没理解这条指令，输入「帮助」看可用命令。")
    return CommandResult(reply=reply, actions=actions, view=view, mode="rules")


# ---------------------------------------------------------------------------
# 可选：OpenHarness QueryEngine 真实 agent loop
# ---------------------------------------------------------------------------


async def _run_llm(message: str, history: list[dict[str, Any]] | None = None,
                   allow_computer: bool = False, session_id: str = "",
                   on_event: Any = None) -> CommandResult:
    from workbench.llm import CompatOpenAIClient, context_window_for
    from openharness.engine.messages import ConversationMessage, TextBlock
    from openharness.engine.query_engine import QueryEngine
    from openharness.engine.stream_events import AssistantTextDelta, ErrorEvent, ToolExecutionCompleted

    from workbench import models

    cfg = models.resolve()
    if not cfg.get("ready"):
        raise RuntimeError(cfg.get("why") or "未配置可用的模型")
    client = CompatOpenAIClient(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url") or None,
    )

    def make_chat_gate(allow_computer: bool):
        """聊天审批闸：走到这里说明 checker 已判出「需确认」（写操作）。

        聊天没有审批卡 UI——除 computer（本次显式勾选即人工授权）外，
        一律拒绝并审计，模型会把拒绝原因转告用户并引导去「执行台」。
        """
        async def gate(prompt: str, detail: str) -> bool:
            if prompt == "computer" and allow_computer:
                audit("permission_prompt", "write", {"prompt": prompt[:200]},
                      True, "chat 已勾选允许操作电脑")
                return True
            audit("permission_prompt", "write", {"prompt": prompt[:200]},
                  False, "chat 拒绝写操作，引导执行台")
            return False
        return gate

    gate = make_chat_gate(allow_computer)

    async def no_user_input(prompt: str) -> str:
        return ""

    ws = spaces.active_space()
    system = (
        SYSTEM_PROMPT
        + f"\n\n当前代码空间：{ws.get('name', '')}（根目录 {ws.get('root', '')}）。"
        "涉及代码的问题以这个空间为准；用户提到「上次/刚才」时参考对话历史。"
        "\n\n聊天模式下改代码 / 跑命令 / 删除任务等写操作已被禁用；用户提出这类"
        "需求时，请说明可在「执行台」对该任务发起实际执行（支持补充指令），"
        "并正常完成你能做的只读部分。"
    )
    habit = (await asyncio.to_thread(_habit_block, message))
    if habit:
        system += "\n\n" + habit

    # 电脑操作：勾选「允许操作电脑」才注入 computer 工具（重建注册表），并在
    # 系统提示词里声明能力与边界；写预算按会话计，每轮聊天开始时重置。
    registry = runtime.registry
    if allow_computer:
        from workbench.computer_tools import (
            available as _cmp_available,
            chat_budget_key,
            computer_tools,
            reset_computer_budget,
        )
        from workbench.tools import CachingToolRegistry

        if not _cmp_available():
            raise RuntimeError("电脑操作仅支持 macOS")
        reset_computer_budget(chat_budget_key(session_id))
        registry = CachingToolRegistry()
        for t in runtime.registry.list_tools():
            registry.register(t)
        for t in computer_tools():
            registry.register(t)
        system += ("\n\n你可以使用 computer 工具操作这台 Mac（查看窗口 / 打开应用 / 输入文字 / 填表 / "
                   "点击 / 移动文件等 13 种操作，详见工具说明）。文件操作以当前代码空间根目录为工作目录；"
                   "本次会话写操作最多 8 次。只在与用户请求相关时使用；不需要时绝不调用。")

    engine = QueryEngine(
        api_client=client,
        tool_registry=registry,
        permission_checker=runtime.permission,
        cwd=str(spaces.space_root()),
        model=cfg["model"],
        context_window_tokens=context_window_for(cfg["model"]),
        system_prompt=system,
        max_turns=int(cfg.get("max_turns") or 6),
        permission_prompt=gate,
        ask_user_prompt=no_user_input,
        tool_metadata={"workbench": True, "session_id": session_id},
    )
    # 会话历史注入：get_messages 新→旧，翻正后截断，避免长回复撑爆上下文
    prior: list[ConversationMessage] = []
    for m in reversed(history or []):
        role, text = m.get("role"), str(m.get("content") or "").strip()
        if role in ("user", "assistant") and text:
            prior.append(ConversationMessage(role=role, content=[TextBlock(text=text[:1500])]))
    if prior:
        engine.load_messages(prior[-10:])
    texts: list[str] = []
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    async for event in engine.submit_message(message):
        if isinstance(event, AssistantTextDelta):
            texts.append(event.text)
            if on_event:
                on_event("delta", {"text": event.text})
        elif isinstance(event, ToolExecutionCompleted):
            actions.append({"tool": event.tool_name, "ok": not event.is_error,
                            "output": event.output[:500]})
            if on_event:
                on_event("tool", {"tool": event.tool_name, "ok": not event.is_error,
                                  "output": (event.output or "")[:200]})
        elif isinstance(event, ErrorEvent):
            errors.append(event.message)
            if on_event:
                on_event("error", {"message": event.message})
    reply = "".join(texts).strip() or "（模型没有返回文本）"
    if errors:
        reply += "\n\n[运行提示] " + "；".join(errors[:3])
    return CommandResult(reply=reply, actions=actions, mode="llm", error="；".join(errors[:3]))


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def _habit_block(query: str = "") -> str:
    """统一能力层小节（用户习惯 + 组内规则 + 分层记忆 + RAG 等，按能力中心开关与 chat 场景聚合注入）。

    ``query`` 是当前指令，用于分层记忆 / 文档召回的按相关度召回；关着、样本不足或出错都是空串。
    """
    try:
        from workbench import capabilities

        return capabilities.context_block(query, scene="chat").strip()
    except Exception:
        return ""


def _record(session_id: str, message: str, result: CommandResult) -> None:
    """一条指令处理完后的落库：审计 + 聊天工作树（tree.md）。"""
    audit("chat", "read", {"message": message[:200]}, True,
          f"mode={result.mode} actions={len(result.actions)}", actor=session_id)
    try:
        tree.append_chat(message, result.reply, result.actions, result.mode)
    except Exception as exc:   # 日志落不了不能让指令失败
        print(f"[workbench] 聊天工作树落盘跳过：{exc}", flush=True)


async def handle(message: str, session_id: str = "default", use_llm: bool | None = None,
                 allow_computer: bool = False) -> CommandResult:
    """聊天主入口。allow_computer=True 且模型可用时，本轮对话的 LLM 主体
    可以调用 computer 工具操作这台 Mac（仅 macOS；写操作以本次显式勾选为授权）。"""
    return await _handle_core(message, session_id, use_llm, allow_computer)


async def handle_stream(message: str, session_id: str = "default",
                        use_llm: bool | None = None, allow_computer: bool = False):
    """handle() 的流式形态：SSE 帧异步生成器。

    - delta 帧：LLM 文本增量（离线 rules 路径没有 delta，直接 done）
    - tool 帧：工具执行完成
    - done 帧：**权威结果**（reply 含任务摄取追加行），在前置处理（写历史 /
      审计 / 摄取 / IM 分发）全部完成后发出——前端以 done 帧为准替换全文
    - error 帧：整次失败

    客户端提前断开时不取消后台任务：让它继续完成并落库（历史/审计不丢）。
    """
    queue: asyncio.Queue = asyncio.Queue()

    def on_event(kind: str, payload: dict[str, Any]) -> None:
        queue.put_nowait({"type": kind, **payload})

    async def _run() -> None:
        try:
            # 兜底超时：挂死的 LLM 流会让任务与队列永久滞留（runner 侧有
            # WORKBENCH_RUN_MAX_SECONDS，聊天主体同样需要墙钟上限）。
            timeout = float(os.getenv("WORKBENCH_CHAT_MAX_SECONDS", "900") or 900)
            result = await asyncio.wait_for(
                _handle_core(message, session_id, use_llm, allow_computer,
                             on_event=on_event),
                timeout=max(60.0, timeout),
            )
            await queue.put({
                "type": "done", "reply": result.reply, "actions": result.actions,
                "view": result.view, "mode": result.mode, "error": result.error,
                "session_id": result.session_id, "message_id": result.message_id,
            })
        except Exception as exc:
            await queue.put({"type": "error", "message": f"{type(exc).__name__}: {exc}"})

    task = asyncio.create_task(_run())
    _STREAM_TASKS.add(task)
    task.add_done_callback(_STREAM_TASKS.discard)
    while True:
        frame = await queue.get()
        yield frame
        if frame.get("type") in ("done", "error"):
            break


# 客户端断开后仍需继续完成的流式任务（持有引用防 GC；完成自动移除）
_STREAM_TASKS: set[asyncio.Task] = set()


async def _handle_core(message: str, session_id: str = "default", use_llm: bool | None = None,
                       allow_computer: bool = False,
                       on_event: Any = None) -> CommandResult:
    """handle() 的主体；on_event 非空时实时转发 LLM delta / 工具完成事件。"""
    # 这里跑在事件循环上：所有查库 / 写库都放线程里，等远程 MySQL 的时候不挡别的请求
    await asyncio.to_thread(spaces.ensure)
    message = (message or "").strip()
    if not message:
        return CommandResult(reply="请输入一条指令。", session_id=session_id)
    if len(message) > 4000:
        return CommandResult(reply="指令过长（上限 4000 字）。", session_id=session_id)
    history = await asyncio.to_thread(repo.get_messages, session_id, 10)
    await asyncio.to_thread(repo.add_message, session_id, "user", message)
    wanted = settings.use_llm if use_llm is None else use_llm
    result: CommandResult | None = None
    if wanted:
        try:
            result = await _run_llm(message, history, allow_computer=allow_computer,
                                    session_id=session_id, on_event=on_event)
        except Exception as exc:
            result = await _run_rules(message)
            result.mode = "rules-fallback"
            result.error = f"LLM 模式不可用，已降级离线规则：{type(exc).__name__}: {exc}"
    if result is None:
        result = await _run_rules(message)
    result.session_id = session_id
    result.message_id = await asyncio.to_thread(
        repo.add_message, session_id, "assistant", result.reply, result.actions
    )
    await asyncio.to_thread(_record, session_id, message, result)
    # 任务摄取（进化之路 L1）：从这条对话里自然长出任务。
    # 显式「加个任务」直接落库；隐式「帮我做 PPT」这类按 ingest_auto 决定落库还是提示。
    # 摄取失败绝不拖垮主流程，只回显一行提示。
    # automation: 会话的提示词是用户精心编排、会反复触发的——不摄取，否则
    # 每次到点都复制出一条同名任务（去重 TTL 只有 5 分钟）。
    try:
        from workbench import ingest

        if not str(session_id or "").startswith("automation:"):
            ingest_result = await asyncio.to_thread(
                ingest.ingest, message, source="chat", session_id=session_id
            )
            lines = await asyncio.to_thread(ingest.prompt_lines, ingest_result)
            if lines and not result.reply.endswith("\n".join(lines)):
                result.reply = (result.reply.rstrip() + "\n\n" + "\n".join(lines)).strip()
    except Exception as exc:
        print(f"[workbench] 任务摄取跳过：{exc}", flush=True)
    # 任务执行分发：网页/CLI/对话里改动任务，推到已绑定的微信 + 飞书；
    # 手机端自己的指令会话跳过（回复已经发回手机），推送失败不影响主流程。
    try:
        from workbench import dispatch

        await asyncio.to_thread(dispatch.task_result, result, session_id)
    except Exception as exc:
        print(f"[workbench] IM 任务分发跳过：{exc}", flush=True)
    return result


def capabilities() -> dict[str, Any]:
    from workbench import codebase, models, runner

    live_ready, live_why = runner._live_ready()
    from workbench.computer import ALIASES
    from workbench.computer_tools import available as _computer_available

    return {
        "mode": "llm" if settings.use_llm else "rules",
        "permission_mode": settings.permission_mode,
        "tools": runtime.catalog(),
        "examples": EXAMPLES,
        "codebase": codebase.status(),
        "external_db_configured": bool(settings.external_db_url),
        "computer": {"available": _computer_available(), "aliases": sorted(ALIASES, key=len, reverse=True)},
        "models": models.summary(),
        "model_list": [
            {"key": m["key"], "name": m["name"], "model": m["model"],
             "ready": m["ready"], "is_default": bool(m.get("is_default"))}
            for m in models.list_models()
        ],
        "run": {
            "live_ready": live_ready,
            "why": live_why,
            "max_turns": runner.LIVE_MAX_TURNS,
            "turns_per_item": runner.LIVE_MAX_TURNS,
            "modes": ["auto", "dry", "live"],
        },
    }
