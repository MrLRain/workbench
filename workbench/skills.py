"""能力插件化：按任务类型匹配「执行配方」，让 Agent 知道这类任务该怎么做。

这是进化之路 L2。做 PPT / 写归档笔记 / 出周报 / 修 bug……不再是散落在提示词里的
口头约定，而是一个个可插拔的能力条目：

- **内置能力**（代码里）覆盖常见任务类型；
- **手写补充**（``skills.manual.md``，放在数据目录）让用户可以零代码新增/改写能力——
  这跟 habits.manual.md 一个思路，是「插件化」的落地形态。

匹配是纯规则的（关键词命中打分），不调模型、零费用、结果确定。匹配到的配方
写进任务的 ``description``（带标记、幂等），``runner._context_pack`` 会把它注入
执行 Agent 的上下文包——不改 runner 一行代码，配方就能影响执行。

配方只描述「方法论 + 产出约定 + 建议工具链」，不承诺运行环境一定装了某个库；
例如 PPT 类能力产出的是逐页结构化大纲，环境支持时再用工具生成 .pptx。

安全边界：这里只写文本（任务描述），不注册新工具、不放宽权限。工具白名单与
数据范围仍由 tools.py / persona.py 的硬闸门管着。
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workbench import dbio, repo
from workbench.config import settings
from workbench.db import connection, transaction

MARK_BEGIN = "<!-- skill-recipe"
MARK_END = "/skill-recipe -->"

# ---------------------------------------------------------------------------
# 能力定义
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    keywords: tuple[str, ...]
    tools: tuple[str, ...]
    output: str
    recipe: str
    priority: int = 50
    source: str = "builtin"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "keywords": list(self.keywords),
            "tools": list(self.tools), "output": self.output,
            "recipe": self.recipe, "priority": int(self.priority),
            "source": self.source,
        }


BUILTIN: tuple[Skill, ...] = (
    Skill(
        id="ppt", name="演示文稿 / PPT",
        keywords=("ppt", "pptx", "幻灯片", "演示文稿", "汇报材料", "讲稿", "slides", "deck", "路演"),
        tools=("doc_search", "code_read", "code_write"),
        output="逐页结构化大纲（页码 / 标题 / 要点 / 备注），需要时生成 .pptx",
        recipe=(
            "本任务属于【演示文稿】类。执行口径：\n"
            "1. 先定受众与核心结论：一页只讲一件事，结论先行。\n"
            "2. 产出逐页大纲：每页写清页码、标题、3-5 条要点、演讲备注；总页数控制在 10-15 页。\n"
            "3. 结构建议：背景 → 问题 → 方案 → 证据 → 结论 / 下一步；数据页要标来源。\n"
            "4. 先落成 Markdown 大纲文件（可审阅），环境支持时再用可用工具生成 .pptx。\n"
            "5. 不要杜撰数据；拿不准的指标标「待确认」。"
        ),
        priority=60,
    ),
    Skill(
        id="doc_note", name="归档笔记 / 会议纪要",
        keywords=("归档", "笔记", "纪要", "会议纪要", "整理成", "沉淀", "知识库", "文档化", "record", "note"),
        tools=("doc_search", "doc_index", "code_write"),
        output="结构化 Markdown 笔记（背景 / 结论 / 待办 / 依据）",
        recipe=(
            "本任务属于【归档笔记】类。执行口径：\n"
            "1. 先定笔记用途与归档位置，沿用现有文档的标题层级与命名习惯。\n"
            "2. 结构固定四段：背景与目标、关键结论、待办与负责人、依据来源（任务号/文件/文档标题）。\n"
            "3. 事实必须来自工具取到的真实记录；没有依据的内容写「未确认」，不要补脑。\n"
            "4. 落盘前先读同目录已有笔记，避免重复或口径冲突；写完给出文件路径。"
        ),
        priority=55,
    ),
    Skill(
        id="weekly_report", name="周报 / 阶段性总结",
        keywords=("周报", "日报", "月报", "总结", "汇报", "进展", "复盘", "weekly", "report", "retro"),
        tools=("task_list", "task_summary", "task_stats", "doc_search"),
        output="结论先行的汇总（关键数字 + 完成 / 进行中 / 风险 / 下一步）",
        recipe=(
            "本任务属于【周报 / 总结】类。执行口径：\n"
            "1. 第一句给结论和关键数字（完成数 / 进行中 / 逾期），再展开明细。\n"
            "2. 分类列：已完成、进行中、风险与阻塞、下一步计划；每条带任务号或依据。\n"
            "3. 数据必须来自 task_list / task_summary / task_stats 的真实结果，不靠记忆。\n"
            "4. 风险项写清「卡在哪、需要谁做什么」，不要只写状态。"
        ),
        priority=52,
    ),
    Skill(
        id="code_fix", name="代码修复 / 实现",
        keywords=("修复", "bug", "缺陷", "实现", "开发", "优化", "重构", "改代码", "超时", "报错", "fix", "refactor"),
        tools=("code_search", "code_read", "code_grep", "code_patch", "code_run"),
        output="最小改动补丁 + 验证输出",
        recipe=(
            "本任务属于【代码改动】类。执行口径：\n"
            "1. 先 code_read 候选文件确认现状，不要先做宽泛检索。\n"
            "2. 用 code_patch 做局部替换（old 唯一匹配），只改必要行；整文件重写是最后手段。\n"
            "3. 落盘后跑一次验证（code_run 白名单命令）；失败就按报错收敛，不要反复重搜。\n"
            "4. 简报写清：改了哪些文件、验证输出、还有哪些未确认。"
        ),
        priority=50,
    ),
    Skill(
        id="review", name="核对 / 校验",
        keywords=("核对", "校验", "对照", "检查是否", "符合", "合规", "验收", "review", "audit", "check"),
        tools=("code_read", "code_grep", "doc_search", "db_query"),
        output="逐条对照表（口径 / 落点 / 符合·差异·未确认）+ 差异清单",
        recipe=(
            "本任务属于【核对 / 校验】类。执行口径：\n"
            "1. 交付物是《校验结论.md》：逐条对照表 + 差异清单 + 风险，不改业务代码。\n"
            "2. 每条结论都要写落点（file:line / 文档标题 / SQL 结果条数）。\n"
            "3. 核对不完就把没核完的标「未确认」落盘，不要用猜测填满表格。\n"
            "4. 检索工具合计不超过 8 次，到顶就收敛出结论。"
        ),
        priority=48,
    ),
    Skill(
        id="research", name="调研 / 方案设计",
        keywords=("调研", "研究", "方案", "选型", "评估", "对比", "design", "research", "investigate"),
        tools=("web_search", "web_fetch", "doc_search", "code_search"),
        output="结构化调研结论（现状 / 选项 / 取舍 / 建议）",
        recipe=(
            "本任务属于【调研 / 方案】类。执行口径：\n"
            "1. 先明确要回答的问题与约束，再动手检索。\n"
            "2. 外部资料只作参考，要给出处；内部事实以代码/文档/数据库为准。\n"
            "3. 给 2-4 个互斥选项，逐项列优点与代价，最后给建议及理由。\n"
            "4. 不确定的地方标「未验证」，不要写成定论。"
        ),
        priority=45,
    ),
)

# ---------------------------------------------------------------------------
# 手写补充：## 能力：名称 / - id: / - 匹配: / - 工具: / - 产出: / 正文
# ---------------------------------------------------------------------------


def manual_path() -> Path:
    return settings.db_path.parent / "skills.manual.md"


def _parse_manual(text: str) -> list[Skill]:
    """宽松解析手写配方；格式不对的块跳过，不影响内置能力。"""
    blocks = re.split(r"(?m)^##\s+能力[:：]\s*", text or "")[1:]
    out: list[Skill] = []
    for block in blocks:
        lines = block.splitlines()
        name = lines[0].strip() if lines else ""
        meta: dict[str, str] = {}
        recipe_lines: list[str] = []
        for line in lines[1:]:
            m = re.match(r"^-\s*(id|匹配|关键词|工具|产出|优先级)\s*[:：]\s*(.*)$", line.strip())
            if m:
                meta[m.group(1)] = m.group(2).strip()
            else:
                recipe_lines.append(line)
        sid = meta.get("id", "").strip()
        raw_kw = meta.get("关键词") or meta.get("匹配") or ""
        keywords = tuple(k.strip() for k in re.split(r"[,，、|]", raw_kw) if k.strip())
        if not sid or not name or not keywords:
            continue
        try:
            priority = max(0, min(int(meta.get("优先级", 60)), 100))
        except (TypeError, ValueError):
            priority = 60
        out.append(Skill(
            id=sid[:40], name=name[:60], keywords=keywords,
            tools=tuple(k.strip() for k in re.split(r"[,，、|]", meta.get("工具", "")) if k.strip()),
            output=meta.get("产出", "")[:200],
            recipe="\n".join(recipe_lines).strip()[:4000] or f"按【{name}】的常规口径执行，并给出依据。",
            priority=priority, source="manual",
        ))
    return out


def catalog() -> list[dict[str, Any]]:
    """内置 + 手写能力，手写的同 id 覆盖内置的。"""
    items: dict[str, Skill] = {s.id: s for s in BUILTIN}
    try:
        path = manual_path()
        if path.is_file():
            for s in _parse_manual(path.read_text(encoding="utf-8")):
                items[s.id] = s
    except OSError:
        pass
    return sorted((s.as_dict() for s in items.values()),
                  key=lambda d: (-d["priority"], d["id"]))


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------


def match(title: str, description: str = "",
          pool: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """按关键词命中数 × 权重打分，选最合适的能力；都不命中返回 None。

    pool 非空时只在给定集合内匹配（角色技能优先于全局目录），为空则全目录。
    """
    text = f"{title or ''} {description or ''}".lower()
    if not text.strip():
        return None
    best: tuple[float, Skill] | None = None
    for data in (pool if pool is not None else catalog()):
        s = Skill(**{k: (tuple(v) if k in ("keywords", "tools") else v)
                     for k, v in data.items() if k in Skill.__dataclass_fields__})
        hits = sum(1 for kw in s.keywords if kw.lower() in text)
        if not hits:
            continue
        # 长关键词更具体（"会议纪要" 比 "纪要" 更该主导）；priority 做次级加权
        specificity = sum(len(kw) for kw in s.keywords if kw.lower() in text)
        score = hits * 10 + min(specificity, 40) / 10 + s.priority / 100
        if best is None or score > best[0]:
            best = (score, s)
    return best[1].as_dict() if best else None


def render(skill: dict[str, Any]) -> str:
    """把能力渲染成可注入任务描述的配方文本。"""
    if not skill:
        return ""
    lines = [f"{MARK_BEGIN} skill={skill['id']} 名称={skill['name']}",
             skill.get("recipe", "")]
    if skill.get("tools"):
        lines.append("建议工具：" + "、".join(skill["tools"]))
    if skill.get("output"):
        lines.append("产出约定：" + skill["output"])
    lines.append(MARK_END)
    return "\n".join(lines)


_RECIPE_BLOCK_RE = re.compile(
    rf"\n*{re.escape(MARK_BEGIN)}.*?{re.escape(MARK_END)}\n*", re.S
)


def strip_recipes(text: str) -> str:
    """移除描述里已附着的配方块。

    执行时配方统一由能力中心注入（开则匹配注入、关则不注入），
    拼上下文包前先剥掉描述里的旧块，避免重复或「关了还在」。
    """
    return _RECIPE_BLOCK_RE.sub("\n", text or "").strip()


def _cap_enabled() -> bool:
    """技能配方能力是否启用；能力中心不可用时保持原有行为。"""
    try:
        from workbench import capabilities

        return capabilities.enabled("skills")
    except Exception:
        return True


# ---------------------------------------------------------------------------
# 附着到任务（幂等）
# ---------------------------------------------------------------------------


def attach(task_id: int, skill: dict[str, Any] | None = None) -> dict[str, Any]:
    """把配方附加到任务描述。已附着同一能力就不重复写。返回更新后的任务。

    能力中心「技能配方」关闭时不附着；已附着任务的描述保留，执行时会被剥离不注入。
    """
    task = repo.get_task(int(task_id))
    if not _cap_enabled():
        return task
    skill = skill or match(task.get("title", ""), task.get("description", ""))
    if not skill:
        return task
    sid = skill["id"]
    existing = task.get("description") or ""
    if re.search(rf"{re.escape(MARK_BEGIN)}\s+skill={re.escape(sid)}\b", existing):
        return task
    recipe = render(skill)
    new_desc = (existing.rstrip() + "\n\n" + recipe).strip() if existing else recipe
    return repo.update_task(int(task_id), description=new_desc, metadata={
        **task.get("metadata", {}), "skill": sid,
    })


def skill_of(task: dict[str, Any]) -> str:
    """任务上附着的能力 id（从 metadata 或描述标记里读）。"""
    meta = task.get("metadata") or {}
    if meta.get("skill"):
        return str(meta["skill"])
    m = re.search(rf"{re.escape(MARK_BEGIN)}\s+skill=([^\s]+)", task.get("description") or "")
    return m.group(1) if m else ""


def preview(title: str, description: str = "") -> dict[str, Any]:
    """页面/接口用：这条任务会匹配到哪个能力、配方是什么。"""
    skill = match(title, description)
    return {"skill": skill, "recipe": render(skill), "matched": bool(skill)}


# ---------------------------------------------------------------------------
# 角色技能绑定：给角色配置技能，人员 Agent 运行时生效
# 独立建表（不放 people 行——roles.analyze() 会全量重建人员，只有 model/llm/
# custom 等列被保留）；人员对话注入提示词 + 建任务自动附加 + 执行台按负责人注入。
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS role_skills(
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  role_key   VARCHAR(64) NOT NULL,
  skill_id   VARCHAR(100) NOT NULL,
  priority   INTEGER NOT NULL DEFAULT 50,
  enabled    INTEGER NOT NULL DEFAULT 1,
  created_at VARCHAR(40) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_role_skills_role ON role_skills(role_key);
"""

_ready_gen = -1
_bind_lock = threading.Lock()  # 并发 POST 的 check-then-insert 会产生重复绑定


def ensure_tables() -> None:
    """进程内只建一次表（远程 MySQL 上每次 executescript 都要一次往返）。"""
    global _ready_gen
    gen = dbio.generation()
    if _ready_gen == gen:
        return
    conn = connection()
    conn.executescript(_SCHEMA)
    conn.commit()
    _ready_gen = gen


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def bind_role_skill(role_key: str, skill_id: str, priority: int = 50) -> list[dict[str, Any]]:
    """给角色绑定一个技能；重复绑定幂等。返回该角色当前绑定列表。"""
    with _bind_lock:  # 并发 POST 的 check-then-insert 会产生重复行
        ensure_tables()
        role_key = (role_key or "").strip()
        skill_id = (skill_id or "").strip()
        if not role_key:
            raise ValueError("角色不能为空")
        catalog_ids = {d["id"] for d in catalog()}
        if skill_id not in catalog_ids:
            raise ValueError(f"技能 {skill_id} 不在目录中；可用：{'、'.join(sorted(catalog_ids))}")
        try:
            priority = max(0, min(int(priority), 100))
        except (TypeError, ValueError):
            priority = 50
        dup = connection().execute(
            "SELECT id FROM role_skills WHERE role_key=? AND skill_id=?", (role_key, skill_id)
        ).fetchone()
        if not dup:
            with transaction() as tx:
                tx.execute(
                    "INSERT INTO role_skills(role_key,skill_id,priority,enabled,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (role_key, skill_id, priority, 1, _now()),
                )
        return role_bindings(role_key)


def unbind_role_skill(role_key: str, skill_id: str) -> list[dict[str, Any]]:
    ensure_tables()
    with transaction() as tx:
        tx.execute(
            "DELETE FROM role_skills WHERE role_key=? AND skill_id=?",
            ((role_key or "").strip(), (skill_id or "").strip()),
        )
    return role_bindings(role_key)


def role_bindings(role_key: str | None = None) -> list[dict[str, Any]]:
    """绑定列表（role_key 为空 = 全部，按角色分组供 UI 渲染）；附目录里的展示字段。"""
    ensure_tables()
    sql = "SELECT * FROM role_skills"
    args: list[Any] = []
    if role_key:
        sql += " WHERE role_key=?"
        args.append(role_key)
    sql += " ORDER BY role_key, priority DESC, id"
    cat = {d["id"]: d for d in catalog()}
    out: list[dict[str, Any]] = []
    for row in connection().execute(sql, tuple(args)).fetchall():
        data = dict(row)
        data["enabled"] = int(data["enabled"] or 0)
        meta = cat.get(data["skill_id"]) or {}
        data["skill_name"] = meta.get("name", data["skill_id"])
        data["skill_keywords"] = meta.get("keywords", [])
        data["skill_output"] = meta.get("output", "")
        out.append(data)
    return out


def for_role(role_key: str) -> list[dict[str, Any]]:
    """某角色启用中的技能（目录实例，priority 排序）；无绑定返回空列表。"""
    ensure_tables()
    rows = connection().execute(
        "SELECT skill_id FROM role_skills WHERE role_key=? AND enabled=1 "
        "ORDER BY priority DESC, id",
        ((role_key or "").strip(),),
    ).fetchall()
    if not rows:
        return []
    cat = {d["id"]: d for d in catalog()}
    return [cat[r["skill_id"]] for r in rows if r["skill_id"] in cat]
