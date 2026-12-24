"""门户自测：模型台账 / 规则继承 / 人员增删改 / 工具沙箱 / 规则路径。

全程离线：临时 SQLite + 临时材料目录，不碰正式库，不发任何网络请求。
运行：``python -m workbench.cli people selftest``
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from pathlib import Path

# ---- 环境必须先定好，config / materials 都是 import 时读 env -------------
_TMP = Path(tempfile.mkdtemp(prefix="wb-portal-"))
_SRC = Path(__file__).resolve().parent.parent / "materials" / "business.example.md"
os.environ["WORKBENCH_DB_URL"] = ""
os.environ["WORKBENCH_DB_CONFIG"] = str(_TMP / "db_config.json")
os.environ["WORKBENCH_MODEL_CONFIG"] = str(_TMP / "model_config.json")
os.environ["WORKBENCH_DB"] = str(_TMP / "portal.db")
os.environ["WORKBENCH_DOC_ROOT"] = str(_TMP / "docs")
os.environ["WORKBENCH_MATERIALS_DIR"] = str(_TMP / "materials")
os.environ["WORKBENCH_BUSINESS_FILE"] = str(_TMP / "materials" / "business.md")
os.environ["WORKBENCH_EXTERNAL_DB_URL"] = ""
os.environ["WORKBENCH_CODE_ROOT"] = str(Path(__file__).resolve().parent.parent)
os.environ["WORKBENCH_LLM"] = "0"
os.environ.pop("OPENAI_API_KEY", None)
os.environ.pop("OPENAI_BASE_URL", None)
(_TMP / "materials").mkdir(parents=True, exist_ok=True)
(_TMP / "docs").mkdir(parents=True, exist_ok=True)

from workbench import models, persona, repo, roles, rules  # noqa: E402
from workbench.db import init_db  # noqa: E402
from workbench.tools import runtime  # noqa: E402

_passed = 0
_failed = 0
_FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  ✓ {name}")
    else:
        _failed += 1
        _FAILS.append(f"{name}｜{detail}")
        print(f"  ✗ {name}  {detail}")


def main() -> int:
    print("门户自测（临时库，离线）\n")
    try:
        shutil.copy(_SRC, _TMP / "materials" / "business.md")
    except FileNotFoundError:
        print(f"缺少示例材料：{_SRC}")
        return 1

    init_db()
    models.ensure_tables()
    rules.ensure_tables()
    roles.ensure_tables()

    # ------------------------------------------------------------------
    print("[1] 模型台账")
    # ------------------------------------------------------------------
    bad_key = False
    try:
        models.upsert_model({"key": "Bad Key", "model": "x"})
    except ValueError:
        bad_key = True
    check("非法标识被拒绝", bad_key)

    no_model = False
    try:
        models.upsert_model({"key": "nomodel", "model": ""})
    except ValueError:
        no_model = True
    check("空模型名被拒绝", no_model)

    item = models.upsert_model({
        "key": "t-deepseek", "name": "DeepSeek 测试", "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com", "api_key": "sk-" + "a" * 30,
        "is_default": True, "max_turns": 8, "note": "自测",
    })
    check("新增模型可用", item["ready"], item.get("why", ""))
    check("对外不返回明文 Key", "api_key" not in item)
    check("掩码保留尾四位", item["api_key_masked"].endswith("aaaa"))
    check("设为默认", models.resolve()["key"] == "t-deepseek")
    check("默认解析来源", models.resolve()["resolved_from"] == "default")
    check("显式指定优先", models.resolve("t-deepseek")["model"] == "deepseek-chat")

    before = models.get_model("t-deepseek")["api_key"]
    models.upsert_model({
        "key": "t-deepseek", "name": "改名了", "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com", "api_key": "",
    })
    after = models.get_model("t-deepseek")
    check("空 Key 回填时保留原值", after["api_key"] == before)
    check("可改显示名", after["name"] == "改名了")
    check("未传 is_default 时保留默认", int(after["is_default"]) == 1)

    placeholder = models.resolve()
    check("可用状态不受占位符影响", placeholder["ready"])

    models.set_llm_allowed(True)
    check("门户开关可打开", models.llm_allowed())
    models.set_llm_allowed(False)
    check("门户开关可关闭", not models.llm_allowed())

    # ------------------------------------------------------------------
    print("\n[2] 组内规则")
    # ------------------------------------------------------------------
    seeded = rules.seed_defaults()
    check("首次写入默认规则", seeded == 3, f"实际 {seeded}")
    check("再次调用不重复插入", rules.seed_defaults() == 0)

    rules.add_rule({
        "scope": "global", "title": "版本口径", "content": "回答里必须带版本号。",
        "priority": 100,
    })
    rules.add_rule({
        "scope": "role", "target": "lead", "title": "负责人口径",
        "content": "负责人汇总要包含风险项。", "priority": 80,
    })
    rules.add_rule({
        "scope": "person", "target": "张三", "title": "本人偏好",
        "content": "张三只看后端的任务。", "priority": 90,
    })
    bad_rule = False
    try:
        rules.add_rule({"scope": "role", "target": "", "content": "x"})
    except ValueError:
        bad_rule = True
    check("角色规则必须填 target", bad_rule)

    # ------------------------------------------------------------------
    print("\n[3] 人员档案")
    # ------------------------------------------------------------------
    repo.create_task("登录超时排查", assignee="张三", tags=["后端"])
    repo.create_task("报表口径梳理", assignee="赵六", tags=["报表"])
    result = roles.analyze()
    check("材料解析出 5 位人员", result["people_count"] == 5, str(result["people_count"]))
    zhang = roles.get_person("张三")
    check("张三角色为 lead", zhang and zhang["role"] == "lead")
    check("张三名下有任务统计", (zhang or {}).get("kpis", {}).get("total") == 1,
          str((zhang or {}).get("kpis")))

    people_ids = {p["name"] for p in roles.list_people()}
    check("材料人员齐全", {"张三", "李四", "王五", "赵六", "陈经理"} <= people_ids)

    detail = rules.detail(zhang)
    check("全员规则命中", detail["counts"]["global"] >= 2)
    check("角色规则命中", detail["counts"]["role"] >= 1)
    check("本人规则命中", detail["counts"]["person"] == 1)
    order = [i["scope"] for i in detail["items"]]
    check("继承顺序 global→role→person",
          order == sorted(order, key=lambda s: {"global": 0, "role": 1, "person": 2}[s]))
    check("高优先级排在前面",
          next(i for i in detail["items"] if i["scope"] == "global")["priority"] == 100)
    prompt = persona.system_prompt(zhang)
    check("规则注入 System Prompt", "回答里必须带版本号" in prompt, prompt[:80])
    check("个人规则也注入", "只看后端" in prompt)

    # ------------------------------------------------------------------
    print("\n[4] 门户新增 / 编辑 / 停用")
    # ------------------------------------------------------------------
    newbie = roles.upsert_person({
        "name": "钱七", "role": "member", "department": "测试组",
        "duty": "负责回归与验收", "scope": "own",
    })
    check("手工新增成功", newbie["name"] == "钱七")
    check("来源标记为 manual", newbie["source"] == "manual")
    check("能力由角色推导", len(newbie["tools"]) > 0, str(newbie["tools"]))
    check("数据范围 own", newbie["data_scope"]["type"] == "own")

    dup = False
    try:
        roles.upsert_person({"name": "钱七", "role": "member"})
    except ValueError:
        dup = True
    check("同名人员被拒绝", dup)

    bad_role = False
    try:
        roles.upsert_person({"name": "孙八", "role": "no-such-role"})
    except ValueError:
        bad_role = True
    check("未知角色被拒绝", bad_role)

    edited = roles.upsert_person(
        {"name": "张三", "model_key": "t-deepseek", "llm_mode": "on",
         "duty": "负责架构与交付验收"},
        zhang["id"],
    )
    check("绑定模型", edited["model_key"] == "t-deepseek")
    check("模型开关保存", edited["llm_mode"] == "on")
    check("职责可改", edited["duty"] == "负责架构与交付验收")

    again = roles.analyze()
    zhang2 = roles.get_person("张三")
    check("重新分析不丢模型配置", zhang2["model_key"] == "t-deepseek", zhang2["model_key"])
    check("重新分析不丢手工职责", zhang2["duty"] == "负责架构与交付验收", zhang2["duty"])
    kept = {p["name"] for p in roles.list_people()}
    check("重新分析保留手工人", "钱七" in kept, str(kept))
    check("重新分析后人数正确", again["people_count"] == 6, str(again["people_count"]))

    res = roles.delete_person("钱七")
    check("手工人可物理删除", res["action"] == "deleted")
    res = roles.delete_person("张三")
    check("材料人只停用不删除", res["action"] == "disabled")
    zhang3 = roles.get_person("张三")
    check("停用后 enabled=0", int(zhang3["enabled"]) == 0)

    disabled_reply = asyncio.run(
        persona.PersonaAgent(zhang3).handle("列出待办")
    )
    check("停用人员对话被拒绝", disabled_reply["mode"] == "disabled", disabled_reply["reply"][:40])

    # ------------------------------------------------------------------
    print("\n[5] 工具沙箱（模型路径的硬闸门）")
    # ------------------------------------------------------------------
    roles.upsert_person({"name": "张三", "enabled": True}, "张三")
    zhang4 = roles.get_person("张三")
    agent = persona.PersonaAgent(zhang4)
    scoped = persona._ScopedRegistry(agent.allowed_tools, zhang4)
    names = {t.name for t in scoped.list_tools()}
    check("工具集等于角色白名单", names == set(agent.allowed_tools),
          f"{len(names)} vs {len(agent.allowed_tools)}")
    check("白名单外的工具取不到", scoped.get("nonexistent_tool") is None)
    check("schema 数量与工具数一致", len(scoped.to_api_schema()) == len(names))
    denied = False
    try:
        scoped.register(object())
    except RuntimeError:
        denied = True
    check("运行期不能注册新工具", denied)

    lead_has_db = "db_query" in agent.allowed_tools
    check("负责人拥有 db_query（role=*）", lead_has_db, str(sorted(agent.allowed_tools))[:120])

    member = roles.get_person("李四") or zhang4
    member_tools = set(member["tools"])
    check("执行人员没有 db_query", "db_query" not in member_tools, str(sorted(member_tools))[:120])

    # 数据范围：李四（own）调 task_list 只能看到自己的
    repo.create_task("李四自己的任务", assignee="李四")
    li = roles.get_person("李四")
    scoped_li = persona._ScopedRegistry(frozenset(li["tools"]), li)
    tool = scoped_li.get("task_list")
    if tool is not None:
        out = asyncio.run(tool.execute(tool.input_model(status="all"), runtime.context))
        check("scope=own 过滤掉他人任务", "登录超时排查" not in out.output, out.output[:120])
        check("scope=own 保留本人任务", "李四自己的任务" in out.output, out.output[:120])
    else:
        check("scope=own 过滤掉他人任务", False, "task_list 不在李四白名单")

    # ------------------------------------------------------------------
    print("\n[6] 规则路径与模型降级")
    # ------------------------------------------------------------------
    result = asyncio.run(persona.PersonaAgent(zhang4).handle("列出待办", "selftest"))
    check("默认走离线规则", result["mode"] == "rules", result["mode"])
    check("返回当前模型信息", result["llm"]["model"] == "deepseek-chat", str(result["llm"]))
    check("未开启时 llm.enabled=False", result["llm"]["enabled"] is False)

    result = asyncio.run(
        persona.PersonaAgent(zhang4).handle("打开统计页", "selftest")
    )
    nav = result.get("navigation") or {}
    check("导航请求被识别", nav.get("view") == "stats", str(nav))
    check("负责人可进统计页", nav.get("allowed") is True, str(nav))

    # 强制走模型但没有可用模型/Key → 降级规则，不影响使用（不会发网络请求）
    models.delete_model("t-deepseek")
    os.environ.pop("OPENAI_API_KEY", None)
    result = asyncio.run(
        persona.PersonaAgent(roles.get_person("张三")).handle(
            "列出待办", "selftest", use_llm=True
        )
    )
    check("模型不可用时降级规则", result["mode"] in ("rules-fallback", "rules"), result["mode"])
    check("降级后仍有回答", bool(result["reply"].strip()))

    # ---- 角色技能：给角色配置技能，人员 Agent 运行时生效 ----------------------
    from workbench import skills as skills_mod

    skills_mod.ensure_tables()
    roles.upsert_person({"name": "孙技能", "role": "member", "department": "技能组", "enabled": True}, "")
    skills_mod.bind_role_skill("member", "review", 90)
    skills_mod.bind_role_skill("member", "code_fix", 50)
    bindings = skills_mod.role_bindings("member")
    check("角色技能绑定两条", [b["skill_id"] for b in bindings] == ["review", "code_fix"], str(bindings))
    pool = skills_mod.for_role("member")
    check("for_role 按优先级排序", [s["id"] for s in pool] == ["review", "code_fix"], str([s["id"] for s in pool]))
    hit = skills_mod.match("核对一下登录超时的修复", "", pool=pool)
    check("池内匹配命中角色技能", hit is not None and hit["id"] in {"review", "code_fix"},
          str(hit and hit["id"]))
    miss = skills_mod.match("做一个 PPT", "", pool=pool)
    check("池内不匹配返回 None", miss is None, str(miss))
    duplicated = skills_mod.bind_role_skill("member", "review", 10)
    check("重复绑定幂等", len([b for b in duplicated if b["skill_id"] == "review"]) == 1, str(len(duplicated)))
    try:
        skills_mod.bind_role_skill("member", "nonexistent-skill")
        check("未知技能被拒绝", False, "没有抛 ValueError")
    except ValueError:
        check("未知技能被拒绝", True, "")
    person_sg = roles.get_person("孙技能")
    agent_sg = persona.PersonaAgent(person_sg)
    prompt_sg = agent_sg.prompt_for("核对一下登录超时的修复")
    check("persona 提示词含角色技能段", "角色技能" in prompt_sg and "核对 / 校验" in prompt_sg, prompt_sg[-300:])
    created = asyncio.run(
        persona.PersonaAgent(person_sg).handle("加个任务：核对支付接口回归", "skill-selftest")
    )
    task_created = next((a for a in created["actions"] if a["tool"] == "task_create" and a.get("ok")), None)
    if task_created:
        task_id = (task_created.get("data") or {}).get("task", {}).get("id")
        attached = skills_mod.skill_of(repo.get_task(task_id))
        check("建任务自动附加角色技能", attached == "review", f"attached={attached}")
        check("任务描述含配方块", "skill-recipe" in repo.get_task(task_id)["description"], "")
    else:
        check("建任务自动附加角色技能", False, "persona 离线未创建任务：" + created["reply"][:80])
    # LLM 路径同一行为：直接驱动 _ScopedTool.execute（不经过模型）验证钩子
    tool_llm = persona._ScopedRegistry(agent_sg.allowed_tools, person_sg).get("task_create")
    if tool_llm is not None:
        from workbench.tools import TaskCreateInput

        llm_result = asyncio.run(tool_llm.execute(
            TaskCreateInput(title="核对模型路径建任务", description="验证 _ScopedTool 钩子"), None))
        llm_task_id = ((llm_result.metadata or {}).get("data") or {}).get("task", {}).get("id")
        if llm_task_id:
            attached_llm = skills_mod.skill_of(repo.get_task(llm_task_id))
            check("模型路径建任务也附加角色技能", attached_llm == "review",
                  f"attached={attached_llm}")
        else:
            check("模型路径建任务也附加角色技能", False, "task_create 未返回任务 ID")
    else:
        check("模型路径建任务也附加角色技能", False, "孙技能角色无 task_create 工具")
    skills_mod.unbind_role_skill("member", "review")
    skills_mod.unbind_role_skill("member", "code_fix")
    check("解绑后 for_role 为空", skills_mod.for_role("member") == [], "")

    print(f"\n结果：{_passed} 通过 / {_failed} 失败")
    if _FAILS:
        print("\n失败项：")
        for item in _FAILS:
            print("  - " + item)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    raise SystemExit(code)
