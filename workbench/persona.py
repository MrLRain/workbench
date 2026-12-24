"""每人一个专属 Agent：把「能做什么」落实成执行期的真实闸门。

与通用聊天不同，PersonaAgent 在调用工具前会做三道检查：
1. 工具白名单（角色声明 ∩ 代码里真实注册的工具）
2. 页面白名单（跳转目标必须在该人可进入的页面内）
3. 数据范围（scope=own 时，读结果自动过滤、写操作预检归属、新建自动指派本人）

默认完全离线：意图解析复用 engine.plan()，工具执行复用 OpenHarness ToolRegistry。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from workbench import engine, materials, models, repo, roles, rules
from workbench.db import audit
from workbench.tools import runtime

VIEW_TO_PAGE = {
    "todo": "todo", "doing": "doing", "done": "done", "tasks": "todo",
    "summary": "summary", "stats": "stats", "database": "database",
    "code": "code", "audit": "audit", "print": "print", "people": "people",
}
# 只有明确的导航动词才触发页面跳转；「看看 / 显示」按取数理解，不跳走对话页
_NAV_VERBS = re.compile(r"打开|跳转|跳到|转到|前往|切到|切换到|进入|导航到|带我去|去")
_STRONG_NAV = _NAV_VERBS
_WRITE_TOOLS = frozenset({"task_create", "task_complete", "task_update", "task_delete"})
_SCOPE_READ_TOOLS = frozenset({"task_list", "task_summary"})
# 模型想打开页面时，在回答里写 {{open:stats}}；这里解析后再过页面白名单
_OPEN_TAG = re.compile(r"\{\{\s*open\s*:\s*([a-zA-Z0-9_-]+)\s*\}\}")


def _effective_llm(person: dict[str, Any], cfg: dict[str, Any]) -> tuple[bool, str]:
    """三态开关：门户总闸最高，其次本人 llm_mode，最后看模型是否可用。

    ``on`` 只表示「这个人需要用模型」，不能越过门户总闸——否则单个人就能
    绕开「不产生意外费用」的默认设置。
    """
    mode = person.get("llm_mode") or "inherit"
    if mode == "off":
        return False, "本人已关闭模型调用（llm_mode=off），走离线规则"
    if not models.llm_allowed():
        return False, "门户未开启「允许人员 Agent 调用模型」，走离线规则"
    if not cfg.get("ready"):
        return False, f"模型不可用：{cfg.get('why') or '未配置'}"
    return True, ""


def system_prompt(
    person: dict[str, Any], model: dict[str, Any] | None = None, context_query: str = "",
) -> str:
    """对外可见的 Agent 定义：身份 / 能力 / 边界 / 数据范围 / 规则。

    ``context_query`` 为当前发言，用于分层记忆相关召回与 RAG；群聊 Agent 也走这套能力层。
    """
    card = person.get("agent_card") or {}
    can = "\n".join(f"  - {x}" for x in card.get("can", []))
    cannot = "\n".join(f"  - {x}" for x in card.get("cannot", []))
    # 组内规则可被能力中心统一关闭（关闭后仍保留「暂无额外规则」的兜底文案）
    try:
        from workbench import capabilities

        rules_on = capabilities.enabled("rules")
    except Exception:
        rules_on = True
    rule_text = rules.render(rules.for_person(person)) if rules_on else ""
    # 角色技能：该角色配置的执行配方（紧凑清单注入提示词；完整配方在任务运行时由
    # runner._role_skills_recipe 注入）。受能力中心「技能配方」总开关约束。
    role_skills_text = ""
    try:
        from workbench import capabilities as _caps, skills as _skills

        if _caps.enabled("skills"):
            rs = _skills.for_role(person.get("role") or "")
            if rs:
                role_skills_text = "\n".join(
                    f"  - {s['name']}（适用：{'、'.join(list(s['keywords'])[:4]) or '通用'}）"
                    f"产出：{s['output'] or '按配方步骤执行'}"
                    for s in rs
                )
    except Exception:
        role_skills_text = ""
    cfg = model if model is not None else models.resolve(person.get("model_key") or "")
    llm_on, llm_why = _effective_llm(person, cfg)
    runtime_line = (
        f"  模型：{cfg.get('model')}（{cfg.get('name') or cfg.get('key')}）"
        if llm_on else f"  离线规则模式，不调用模型（{llm_why}）"
    )
    hint = (
        "\n  - 需要打开页面时，在回答里写 {{open:页面key}}，系统会校验权限后再跳转。"
        if llm_on else ""
    )
    # 统一能力层：习惯 / 分层记忆 / 文档召回等按「能力中心」开关 + group 场景聚合注入
    try:
        from workbench import capabilities

        habit = capabilities.context_block(context_query, scene="group").strip()
    except Exception:
        habit = ""
    # 个人补充约定：只追加文字，不能改变工具白名单 / 页面白名单 / 数据范围 / 审计
    extra_prompt = str((person.get("custom") or {}).get("system_prompt") or "").strip()
    return (
        f"# {card.get('name', person['name'] + ' 的 Agent')}\n\n"
        f"身份：{card.get('identity', '')}\n"
        f"职责：{card.get('mission', person.get('duty', ''))}\n"
        f"档案：{person.get('summary', '')}\n\n"
        f"## 你可以\n{can or '  - 查看本人数据'}\n\n"
        f"## 你不可以\n{cannot or '  - 无额外限制'}\n\n"
        f"## 数据范围\n  {person['data_scope']['label']}（过滤条件：{person['data_scope']['filter']}）\n\n"
        f"## 组内规则（必须遵守，优先级高于通用约定）\n"
        f"{rule_text or '  - 暂无额外规则，按下面的行为约定执行。'}\n\n"
        f"## 角色技能（配置的执行配方；任务命中时按配方步骤与产出约定执行）\n"
        f"{role_skills_text or '  - 未配置，按任务实际需要执行。'}\n\n"
        f"## 运行方式\n{runtime_line}\n\n"
        f"## 行为约定\n"
        f"  - 用中文简洁回答，需要真实数据时必须调用工具，不要编造。\n"
        f"  - 用户要求打开/跳转页面时，只在允许范围内导航，并说明目标页面。{hint}\n"
        f"  - 越权请求要直接说明原因，并给出该角色可做的替代操作。\n"
        f"  - 每次工具调用都会写入审计，Actor 记为 persona:{person['name']}。\n"
        + (
            f"\n## 本人补充约定（仅文字约束，不改变工具/页面/数据范围与审计）\n{extra_prompt}\n"
            if extra_prompt else ""
        )
        + (f"\n{habit}\n" if habit else "")
    )


def _detect_page(message: str, aliases: dict[str, str]) -> tuple[str, str] | None:
    if not _NAV_VERBS.search(message):
        return None
    for word, key in sorted(aliases.items(), key=lambda kv: -len(kv[0])):
        if len(word) < 2:
            continue
        if word in message:
            return key, word
    return None


def _navigation_only(message: str, word: str | None) -> bool:
    if not _STRONG_NAV.search(message):
        return False
    rest = _STRONG_NAV.sub(" ", message)
    if word:
        rest = rest.replace(word, " ")
    rest = re.sub(r"页面|页|视图|面板|view|并|然后|的|一下|帮我|请|吧|啊|哈", " ", rest, flags=re.I)
    return len(re.sub(r"[\s，,。；;、:：!！?？]", "", rest)) < 2


def _denied(tool: str, reason: str) -> dict[str, Any]:
    return {"ok": False, "tool": tool, "output": reason, "data": {}, "denied": True}


def _apply_scope(result: dict[str, Any], tool: str, person: dict[str, Any]) -> dict[str, Any]:
    """读结果按本人范围裁剪，并如实说明隐藏了多少数据。"""
    if person["data_scope"]["type"] != "own" or tool not in _SCOPE_READ_TOOLS:
        return result
    data = result.get("data") or {}
    name = person["name"]
    if tool == "task_list":
        items = data.get("tasks") or []
        kept = [t for t in items if (t.get("assignee") or "") == name]
        hidden = len(items) - len(kept)
        lines = [
            f"#{t['id']} [{t.get('status_label', '')}][{t.get('priority_label', '')}] {t['title']}"
            for t in kept[:30]
        ]
        result["output"] = (
            f"按本人范围（{name}）返回 {len(kept)} 项"
            + (f"，已隐藏其他负责人 {hidden} 项" if hidden else "")
            + ("：\n" + "\n".join(lines) if lines else "。")
        )
        result["data"] = {
            **data, "tasks": kept, "count": len(kept),
            "hidden_by_scope": hidden, "scope_applied": True,
            "scope_filter": person["data_scope"]["filter"],
        }
    elif tool == "task_summary":
        # TaskSummaryTool 把 repo.build_summary() 放在 data["summary"] 里
        wrapped = isinstance(data.get("summary"), dict)
        container = data["summary"] if wrapped else data
        groups = container.get("groups") or {}
        filtered = {
            label: [t for t in items if (t.get("assignee") or "") == name]
            for label, items in groups.items()
        }
        lines = [f"汇总已限定为本人范围（{name}）"]
        for label, items in filtered.items():
            if not items:
                continue
            lines.append(f"【{label}】{len(items)} 项")
            for t in items[:40]:
                lines.append(f"  - #{t['id']} [{t.get('priority_label', '')}] {t['title']}")
        if len(lines) == 1:
            lines.append("本人范围内暂无任务。")
        result["output"] = "\n".join(lines)
        hidden = sum(len(v) for v in groups.values()) - sum(len(v) for v in filtered.values())
        container = {
            **container,
            "groups": filtered,
            "counts": {label: len(items) for label, items in filtered.items()},
        }
        result["data"] = {
            **data,
            **( {"summary": container} if wrapped else container ),
            "scope_applied": True,
            "scope_filter": person["data_scope"]["filter"],
            "hidden_by_scope": hidden,
        }
    return result


def _attach_role_skill(result: dict[str, Any], person: dict[str, Any]) -> None:
    """角色配置了技能时，新建任务自动附加最匹配的角色技能（角色池优先于全局匹配）。

    附加失败不影响建任务；角色未配置技能时保持原有全局匹配行为。
    """
    try:
        from workbench import skills

        task = (result.get("data") or {}).get("task") or {}
        task_id = int(task.get("id") or 0)
        if not task_id or not person.get("role"):
            return
        pool = skills.for_role(person["role"])
        if not pool:
            return
        skill = skills.match(task.get("title") or "", task.get("description") or "", pool=pool)
        if skill:
            skills.attach(task_id, skill)
    except Exception:
        pass


def _precheck_write(tool: str, args: dict[str, Any], person: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """scope=own 时，写操作必须在执行前确认归属，避免误改他人任务。"""
    if person["data_scope"]["type"] != "own" or tool not in _WRITE_TOOLS:
        return args, ""
    name = person["name"]
    if tool == "task_create":
        if not args.get("assignee"):
            args = {**args, "assignee": name}
        elif args["assignee"] != name:
            return args, f"你的数据范围是本人，不能把任务指派给 {args['assignee']}。"
        return args, ""
    task_id = args.get("task_id")
    if task_id is None:
        matches = repo.search_tasks(args.get("query") or "")
        if not matches:
            return args, ""
        task_id = matches[0]["id"]
        args = {k: v for k, v in args.items() if k != "query"}
        args["task_id"] = task_id
    try:
        task = repo.get_task(int(task_id))
    except (KeyError, ValueError, TypeError):
        return args, f"任务 #{task_id} 不存在。"
    if (task.get("assignee") or "") != name:
        return args, (
            f"任务 #{task_id} 的负责人是 {task.get('assignee') or '未分配'}，"
            f"你只能操作自己负责的任务（{name}）。"
        )
    return args, ""


class _ScopedTool:
    """把原工具包一层：执行前做归属预检，执行后按数据范围裁剪输出。

    这样模型即使直接调 ``task_list``，拿到的也只是本人数据；想改别人任务会在
    真正执行前被拦下并返回错误结果——和离线规则路径共用同一套闸门。
    """

    def __init__(self, tool: Any, person: dict[str, Any]) -> None:
        self._tool = tool
        self._person = person
        self.name = tool.name
        self.description = tool.description
        self.input_model = tool.input_model
        self.capability = getattr(tool, "capability", "read")

    def is_read_only(self, arguments: Any) -> bool:
        return self._tool.is_read_only(arguments)

    def to_api_schema(self) -> dict[str, Any]:
        return self._tool.to_api_schema()

    async def execute(self, arguments: Any, context: Any) -> Any:
        from openharness.tools.base import ToolResult

        name = self.name
        args = arguments.model_dump() if hasattr(arguments, "model_dump") else dict(arguments)
        fixed, reason = _precheck_write(name, args, self._person)
        if reason:
            return ToolResult(
                output="⛔ " + reason, is_error=True,
                metadata={"data": {"denied": True, "reason": reason}},
            )
        if fixed is not args:
            arguments = self.input_model.model_validate(fixed)
        result = await self._tool.execute(arguments, context)
        meta = result.metadata or {}
        fake = {
            "ok": not result.is_error,
            "tool": name,
            "output": result.output,
            "data": meta.get("data", {}) if isinstance(meta, dict) else {},
        }
        fake = _apply_scope(fake, name, self._person)
        if name == "task_create" and fake.get("ok"):
            # 角色技能：建任务自动附加——与离线规则路径（_handle_rules）同一行为；
            # 此前只有规则路径有这步，模型路径建的任务带不上角色技能。
            _attach_role_skill(fake, self._person)
        return ToolResult(
            output=fake["output"], is_error=result.is_error,
            metadata={**(meta if isinstance(meta, dict) else {}), "data": fake.get("data", {})},
        )


class _ScopedRegistry:
    """只暴露该角色白名单内的工具；模型看不到，也调不到别的。

    接口与 OpenHarness ``ToolRegistry`` 对齐（get / list_tools / to_api_schema），
    可以直接传给 QueryEngine，不需要改动上游代码。
    """

    def __init__(self, allowed: frozenset[str], person: dict[str, Any]) -> None:
        self._allowed = allowed
        self._person = person
        self._schema: list[dict[str, Any]] | None = None

    def get(self, name: str) -> _ScopedTool | None:
        if name not in self._allowed:
            return None
        base = runtime.registry.get(name)
        return _ScopedTool(base, self._person) if base else None

    def list_tools(self) -> list[_ScopedTool]:
        out = []
        for name in sorted(self._allowed):
            tool = self.get(name)
            if tool is not None:
                out.append(tool)
        return out

    def to_api_schema(self) -> list[dict[str, Any]]:
        if self._schema is None:
            self._schema = [t.to_api_schema() for t in self.list_tools()]
        return self._schema

    def register(self, tool: Any) -> None:
        raise RuntimeError("人员 Agent 的工具集由角色决定，运行期不能注册新工具")


class PersonaAgent:
    """一个人员对应一个实例；构造只做入参校验，不产生任何 API 调用。"""

    def __init__(self, person: dict[str, Any]):
        self.person = person
        self.allowed_tools = frozenset(person["tools"])
        self.allowed_pages = frozenset(person["pages"])
        self.actor = f"persona:{person['name']}"
        self.model_cfg = models.resolve(person.get("model_key") or "")
        self.llm_ready, self.llm_why = _effective_llm(person, self.model_cfg)

    @property
    def prompt(self) -> str:
        return system_prompt(self.person, self.model_cfg)

    def prompt_for(self, query: str = "") -> str:
        """带当前发言的提示词：让群聊/对话中的能力层能按内容做相关召回。"""
        return system_prompt(self.person, self.model_cfg, context_query=query or "")

    def _help_text(self) -> str:
        p = self.person
        card = p.get("agent_card") or {}
        lines = [
            f"我是 {card.get('name', p['name'])}（{p['role_name']} · {p['department'] or '未分组'}）。",
            "",
            "我能做的：",
            *[f"  · {x}" for x in card.get("can", [])],
            "",
            "我不能做的：",
            *[f"  · {x}" for x in card.get("cannot", [])],
            "",
            "可以这样下指令：",
            *[f"  · {x}" for x in card.get("examples", [])[:6]],
        ]
        return "\n".join(lines)

    async def _handle_rules(self, message: str) -> dict[str, Any]:
        person = self.person
        facts = materials.collect()
        alias = facts["page_aliases"]
        page_by_key = {p["key"]: p for p in facts["pages"]}

        page_hit = _detect_page(message, alias)
        nav_key = page_hit[0] if page_hit else None
        nav_word = page_hit[1] if page_hit else None
        navigation: dict[str, Any] | None = None
        denied: list[dict[str, Any]] = []
        replies: list[str] = []
        actions: list[dict[str, Any]] = []

        if nav_key:
            meta = page_by_key.get(nav_key, {"key": nav_key, "label": nav_key, "url": f"/?view={nav_key}"})
            if nav_key in self.allowed_pages:
                navigation = {
                    "view": nav_key, "label": meta["label"], "url": meta["url"],
                    "allowed": True, "auto": True,
                }
                replies.append(f"已为你打开「{meta['label']}」页面。")
            else:
                navigation = {
                    "view": nav_key, "label": meta["label"], "url": meta["url"],
                    "allowed": False, "auto": False,
                }
                reason = f"你的角色（{person['role_name']}）不能进入「{meta['label']}」页面。"
                denied.append({"type": "page", "target": nav_key, "reason": reason})
                replies.append("⛔ " + reason + "可进入：" + "、".join(sorted(self.allowed_pages)))
                audit("navigate", "read", {"page": nav_key}, False, reason, self.actor)

        plans: list[tuple[str, dict[str, Any]]] = []
        if not (nav_key and _navigation_only(message, nav_word)):
            try:
                plans = engine.plan(message)
            except Exception:
                plans = []

        for tool, raw_args in plans:
            if tool == "__help__":
                replies.append(self._help_text())
                actions.append({"tool": "help", "ok": True, "output": "已列出本 Agent 的能力"})
                continue
            args = dict(raw_args or {})
            if tool not in self.allowed_tools:
                reason = (
                    f"你的角色（{person['role_name']}）无权调用工具 {tool}。"
                    f"可用工具共 {len(self.allowed_tools)} 个。"
                )
                item = _denied(tool, "⛔ " + reason)
                denied.append({"type": "tool", "target": tool, "reason": reason})
                audit(tool, "write", args, False, reason, self.actor)
                actions.append(item)
                replies.append(item["output"])
                continue
            args, reason = _precheck_write(tool, args, person)
            if reason:
                item = _denied(tool, "⛔ " + reason)
                denied.append({"type": "scope", "target": tool, "reason": reason})
                audit(tool, "write", args, False, reason, self.actor)
                actions.append(item)
                replies.append(item["output"])
                continue
            result = await runtime.call(tool, args, actor=self.actor)
            result = _apply_scope(result, tool, person)
            if tool == "task_create" and result.get("ok"):
                _attach_role_skill(result, person)  # 角色技能：建任务自动附加
            actions.append(result)
            prefix = "⛔ " if result.get("denied") else ("⚠️ " if not result.get("ok") else "")
            replies.append(f"{prefix}{result.get('output', '')}")
            view = result.get("view")
            mapped = VIEW_TO_PAGE.get(str(view or ""))
            if navigation is None and mapped and mapped in self.allowed_pages:
                meta = page_by_key.get(mapped)
                if meta:
                    navigation = {
                        "view": mapped, "label": meta["label"], "url": meta["url"],
                        "allowed": True, "auto": False,
                        "source": f"工具 {tool} 建议的页面",
                    }

        if not replies:
            replies.append("没理解这条指令。输入「帮助」可以看我能做什么。")
        reply = "\n\n".join(replies)
        audit(
            "persona_chat", "read", {"message": message[:200]}, True,
            f"person={person['name']} mode=rules actions={len(actions)} "
            f"denied={len(denied)} nav={nav_key or '-'}",
            self.actor,
        )
        return {
            "reply": reply,
            "actions": actions,
            "navigation": navigation,
            "denied": denied,
            "person": {
                "id": person["id"], "name": person["name"],
                "role_name": person["role_name"], "department": person["department"],
            },
            "mode": "rules",
        }

    # ------------------------------------------------------------------
    # 模型路径
    # ------------------------------------------------------------------

    def _extract_open(self, text: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """解析回答里的 {{open:key}}：仍然要过页面白名单，模型说了不算。"""
        keys = _OPEN_TAG.findall(text or "")
        if not keys:
            return None, []
        facts = materials.collect()
        page_by_key = {p["key"]: p for p in facts["pages"]}
        key = keys[0]
        meta = page_by_key.get(key) or {
            "key": key, "label": key, "url": f"/?view={key}",
        }
        if key in self.allowed_pages:
            return (
                {"view": key, "label": meta["label"], "url": meta["url"],
                 "allowed": True, "auto": True, "source": "模型请求"},
                [],
            )
        reason = f"你的角色（{self.person['role_name']}）不能进入「{meta['label']}」页面。"
        audit("navigate", "read", {"page": key}, False, reason, self.actor)
        return (
            {"view": key, "label": meta["label"], "url": meta["url"],
             "allowed": False, "auto": False, "source": "模型请求"},
            [{"type": "page", "target": key, "reason": reason}],
        )

    async def _handle_llm(self, message: str) -> dict[str, Any]:
        """真实模型路径：工具集被裁到角色白名单，工具输出按数据范围二次裁剪。"""
        from workbench.llm import CompatOpenAIClient, context_window_for
        from openharness.engine.query_engine import QueryEngine
        from openharness.engine.stream_events import (
            AssistantTextDelta,
            ErrorEvent,
            ToolExecutionCompleted,
        )

        cfg = self.model_cfg
        if not cfg.get("ready"):
            raise RuntimeError(cfg.get("why") or "模型不可用")
        client = CompatOpenAIClient(
            api_key=cfg["api_key"], base_url=cfg.get("base_url") or None
        )
        scoped = _ScopedRegistry(self.allowed_tools, self.person)

        async def approve(prompt: str, detail: str) -> bool:
            audit("permission_prompt", "write", {"prompt": prompt[:200]}, True,
                  "persona auto-approved", self.actor)
            return True

        async def ask(prompt: str) -> str:
            return ""

        from workbench import spaces

        engine_ = QueryEngine(
            api_client=client,
            tool_registry=scoped,
            permission_checker=runtime.permission,
            cwd=str(spaces.space_root()),
            model=cfg["model"],
            context_window_tokens=context_window_for(cfg["model"]),
            system_prompt=self.prompt_for(message),
            max_turns=int(cfg.get("max_turns") or 6),
            permission_prompt=approve,
            ask_user_prompt=ask,
            tool_metadata={"workbench": True, "persona": self.person["name"]},
        )

        texts: list[str] = []
        actions: list[dict[str, Any]] = []
        errors: list[str] = []
        async for event in engine_.submit_message(message):
            if isinstance(event, AssistantTextDelta):
                texts.append(event.text)
            elif isinstance(event, ToolExecutionCompleted):
                blocked = "⛔" in (event.output or "")
                actions.append({
                    "tool": event.tool_name,
                    "ok": (not event.is_error) and not blocked,
                    "denied": blocked,
                    "output": (event.output or "")[:400],
                })
            elif isinstance(event, ErrorEvent):
                errors.append(event.message)

        reply = "".join(texts).strip()
        navigation, denied = self._extract_open(reply)
        reply = _OPEN_TAG.sub("", reply).strip() or "（模型没有返回文本）"
        for item in actions:
            if item.get("denied"):
                denied.append({
                    "type": "tool", "target": item["tool"],
                    "reason": item.get("output", "被数据范围拦截")[:200],
                })
        if errors:
            reply += "\n\n[运行提示] " + "；".join(errors[:3])
        audit(
            "persona_chat", "read", {"message": message[:200]}, True,
            f"person={self.person['name']} mode=llm model={cfg['model']} "
            f"actions={len(actions)} denied={len(denied)}",
            self.actor,
        )
        return {
            "reply": reply,
            "actions": actions,
            "navigation": navigation,
            "denied": denied,
            "person": {
                "id": self.person["id"], "name": self.person["name"],
                "role_name": self.person["role_name"],
                "department": self.person["department"],
            },
            "mode": "llm",
            "model": {"key": cfg.get("key"), "model": cfg.get("model")},
        }

    def _handle_discussion(self, message: str, extra_context: str = "") -> dict[str, Any]:
        """群讨论的离线路径：按角色身份发表观点，不跑意图解析。

        群话题里常出现「打开统计页 / 检索代码」这类词，走 _handle_rules 会被
        正则误判成工具调用；讨论场景下要的是角色观点，不是执行任务。
        """
        person = self.person
        card = person.get("agent_card") or {}
        topic = message
        if "话题：" in message:
            topic = message.rsplit("话题：", 1)[-1]
        # 提示词里可能带 {{pass}} / {{done}} 示例，别让它被回显成真标记
        topic = re.sub(r"\{\{[^}]+\}\}", "", topic.split("\n")[0]).strip()[:120]
        role = person.get("role_name") or person.get("role") or "成员"
        name = person.get("name") or "我"
        mission = (card.get("mission") or person.get("duty") or "").strip()[:200]
        ops = next(
            (str(x).replace("执行操作：", "") for x in (card.get("can") or []) if str(x).startswith("执行操作")),
            "",
        )
        parts = [f"[{role}] 我（{name}）这边的职责是：{mission or '按角色要求执行'}。"]
        if ops:
            parts.append(f"我这边能推动的是：{ops}。")
        parts.append(
            f"对「{topic or '当前话题'}」，我会先按自己的数据范围核一遍事实再给结论，"
            "不替其他角色下判断。"
        )
        if extra_context:
            parts.append("前面同事提到的点我不再重复，只补充职责范围内的判断。")
        reply = "".join(parts)
        audit(
            "persona_discussion", "read", {"message": message[:200]}, True,
            f"person={name} mode=rules-discussion", self.actor,
        )
        return {
            "reply": reply, "actions": [], "navigation": None, "denied": [],
            "person": {
                "id": person["id"], "name": name,
                "role_name": role, "department": person.get("department", ""),
            },
            "mode": "rules-discussion",
        }

    async def handle(
        self, message: str, session_id: str = "default", use_llm: bool | None = None,
        extra_context: str = "", discussion: bool = False,
    ) -> dict[str, Any]:
        """处理一次指令。extra_context 用于群讨论：把别人的发言拼给模型看，
        但不写进个人会话记录，避免群历史反复滚雪球。普通单人对话不传即可。
        """
        # 这几步都要写库：放线程里跑，等远程 MySQL 的时候不挡住别的请求
        await asyncio.to_thread(roles.ensure_tables)
        person = self.person
        message = (message or "").strip()
        if not message:
            return {"reply": "请输入一条指令。", "actions": [], "session_id": session_id}
        if len(message) > 2000:
            return {"reply": "指令过长（上限 2000 字）。", "actions": [], "session_id": session_id}
        # 群历史放在指令之后，离线意图解析仍能从开头匹配；模型也能读到背景
        llm_message = message + (extra_context[:6000] if extra_context else "")
        if not int(person.get("enabled", 1)):
            return {
                "reply": f"⛔ {person['name']} 的 Agent 已停用，请在人员门户里重新启用后再对话。",
                "actions": [], "session_id": session_id, "mode": "disabled",
            }

        await asyncio.to_thread(roles.add_message, person["id"], session_id, "user", message)
        wanted = self.llm_ready if use_llm is None else bool(use_llm)
        result: dict[str, Any] | None = None
        async def fallback() -> dict[str, Any]:
            # 离线路径只用原始指令：群历史里若含「打开统计页」会被正则误判成跳转
            if discussion:
                return self._handle_discussion(message, extra_context)
            return await self._handle_rules(message)

        if wanted:
            try:
                result = await self._handle_llm(llm_message)
            except Exception as exc:  # 模型不可用不能让人无法工作，降级规则并说明
                result = await fallback()
                result["mode"] = "rules-fallback"
                result["error"] = f"{type(exc).__name__}: {exc}"
                result["reply"] = (
                    f"（模型调用失败，已降级离线规则：{type(exc).__name__}: {exc}）\n\n"
                    + result["reply"]
                )
        if result is None:
            result = await fallback()
        result["session_id"] = session_id
        result["llm"] = {
            "enabled": bool(wanted), "ready": self.llm_ready, "why": self.llm_why,
            "model": self.model_cfg.get("model", ""),
        }
        await asyncio.to_thread(
            roles.add_message, person["id"], session_id, "assistant", result["reply"], result["actions"]
        )
        return result


def agent_for(pid: str) -> PersonaAgent | None:
    person = roles.get_person(pid)
    return PersonaAgent(person) if person else None
