"""执行器自测：临时 SQLite + 临时代码空间，全程离线、不花钱、不改真实仓库。

    python -m workbench.runner_selftest
    wb.cmd run selftest

覆盖关键词切分、代码定位（含缓存目录过滤）、只读演练全流程（接收 → 检索 →
计划 → 展开 → 语法基线 → 汇总）、敏感信息脱敏、「不改文件」边界，以及
运行记录/步骤的增量读取。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

from workbench import codewrite
from workbench import db as db_module
from workbench import repo, runner, spaces
from workbench.config import settings

_AUTH_PY = '''"""登录相关。"""

DB = dict(host="127.0.0.1", user="demo", password="SuperSecret123")


def login(user: str, pwd: str) -> bool:
    """登录校验；超时时间写死，正是要修的地方。"""
    timeout = 30
    return bool(user) and bool(pwd) and timeout > 0
'''

_TIMEOUT_PY = '''"""登录超时处理。"""


def handle_timeout(seconds: int = 30) -> str:
    """登录超时提示。"""
    return f"登录超时：超过 {seconds} 秒未响应"
'''

_NOTES_MD = """# 登录超时排查记录

登录超时多发生在弱网环境，先看网关超时配置。
"""

_CACHE_BLOB = "login timeout " * 30


def _prepare(root: Path) -> dict[str, str]:
    files = {
        "app/auth.py": _AUTH_PY,
        "app/login_timeout.py": _TIMEOUT_PY,
        "docs/登录超时排查.md": _NOTES_MD,
        # 缓存目录下的文件即使命中关键词也不该被当成候选
        ".pnpm-store/v11/files/aa/hashblob": _CACHE_BLOB,
        # 一级项目目录：用于附加指令「别管 LIMS_GZ，只管 lims 和 lims-web」
        "lims/src/main/java/TbTemplateController.java":
            "class TbTemplateController { void updateTemplate() {} }\n",
        "lims-web/src/views/template/update.vue":
            "<script>function updateTemplate() {}</script>\n",
        "LIMS_GZ/src/main/java/TbTemplateDao.java":
            "class TbTemplateDao { void updateTemplate() {} }\n",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return {rel: text for rel, text in files.items()}


def run() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    old_db, old_url = settings.db_path, settings.db_url
    old_root, old_pinned = settings.doc_root, settings.doc_root_pinned
    old_llm = settings.use_llm
    old_tree = settings.tree_dir
    old_index = settings.index_db_path
    old_model_env = os.environ.get("WORKBENCH_MODEL_CONFIG")
    # macOS 临时目录在 /private/var 下会被 validate_root 判成系统目录，
    # 与 delivery_selftest 一致放到项目目录里。
    tmp = Path(tempfile.mkdtemp(prefix="wb-run-", dir=Path.cwd()))
    space_id = 0
    try:
        settings.db_path = tmp / "test.db"
        settings.doc_root = tmp
        settings.doc_root_pinned = True
        settings.db_url = ""          # 固定临时 SQLite，不碰线上库
        settings.use_llm = False      # 强制演练模式，不产生 API 费用
        settings.tree_dir = tmp / "tree"   # 工作树 / 习惯也隔离：临时库的编号会跟线上撞
        settings.index_db_path = tmp / "index.db"  # 索引库也隔离，避免串生产空间号
        # 模型配置也隔离：本机配了 Key 时 _live_ready 会判可用，
        # 「测试入口要求 live 能力」等用例就得依赖环境了。
        os.environ["WORKBENCH_MODEL_CONFIG"] = str(tmp / "model_config.json")
        db_module.dbio.reset()
        db_module.init_db()

        files = _prepare(tmp)
        space = spaces.create_space("runner-test", tmp, kind="repo", activate=True)
        space_id = int(space["id"])

        # --- 关键词切分 ---
        keys = runner.keywords_of({"title": "修复 登录超时 login timeout", "description": ""})
        check("中文长句按标点切开", "登录超时" in keys, "、".join(keys))
        check("保留英文标识符", "login" in keys, "、".join(keys))
        check("剔除虚词碎片", "的" not in keys and "了" not in keys)

        # --- 代码定位 ---
        found = runner.locate(space_id, keys)
        paths = [f["path"] for f in found]
        check("定位到登录超时实现", "app/login_timeout.py" in paths, "、".join(paths[:4]))
        check("命中文档但不当作代码", any(p.endswith(".md") for p in paths))
        check("忽略 pnpm 缓存文件",
              not any(".pnpm-store" in p for p in paths), "、".join(paths[:4]))
        kinds = {f["path"]: f["kind"] for f in found}
        check("文件类型判定正确", kinds.get("app/auth.py") == "code")

        # --- 只读演练全流程 ---
        task = repo.create_task(
            title="修复 登录超时 login timeout",
            description="弱网下登录超时，需要可配置",
            est_days=0.5,
        )
        started = runner.start(task["id"], "dry")
        run_id = int(started["id"])
        check("启动后立刻可查", started["status"] in ("queued", "running"), started["status"])

        final = runner.wait(run_id, timeout=120)
        check("演练跑完", final["status"] == "done", f"{final['status']} {final.get('error','')}")
        check("进度到 100", int(final["progress"]) == 100, str(final["progress"]))
        check("阶段停在汇总", final["phase"] == "report", final["phase"])
        check("步骤足够细", len(final["steps"]) >= 10, f"{len(final['steps'])} 步")
        check("生成了执行计划", bool(final["plan"]) and len(final["plan"]) >= 3,
              f"{len(final['plan'])} 步")
        check("计划指向真实文件",
              any("login_timeout.py" in s for s in final["plan"]),
              " / ".join(final["plan"][:2]))
        check("清单是改动单元而非流程条",
              all(not s.startswith(("读取", "汇总", "回填", "跑", "验证")) for s in final["plan"]),
              " / ".join(final["plan"][:2]))
        check("验证命令嵌在改动条内",
              any("compileall" in s and s.startswith("在 ") for s in final["plan"]))
        parsed = runner._parse_plan_json(
            '```json\n["在 a.py 改 x，改完跑 python -m compileall -q ."]\n```'
        )
        check("拆解输出解析容忍围栏",
              [it["text"] for it in parsed] == ["在 a.py 改 x，改完跑 python -m compileall -q ."])
        try:
            runner._parse_plan_json("模型说了一堆话但没有数组")
            check("拆解垃圾输出被拒绝", False, "没有抛错")
        except ValueError:
            check("拆解垃圾输出被拒绝", True)
        parsed = runner._parse_plan_json(
            '诊断：候选 [1, 2] 与 ["旧条"] 仅供参考\n最终：\n'
            '["在 a.py 改 x，改完跑 python -m compileall -q ."]'
        )
        check("拆解取最后一个 JSON 数组",
              [it["text"] for it in parsed] == ["在 a.py 改 x，改完跑 python -m compileall -q ."])
        parsed = runner._parse_plan_json(
            '[{"text":"在 a.py 改 x，改完跑 compileall","files":["a.py"],"docs":["docs/口径.md"]}]'
        )
        check("拆解新契约带上下文规划",
              parsed[0]["files"] == ["a.py"] and parsed[0]["docs"] == ["docs/口径.md"])
        parsed = runner._parse_plan_json('["' + "在 a.py 改 x，" * 60 + '"]')
        check("超长条目裁剪不整组拒绝",
              len(parsed) == 1 and len(parsed[0]["text"]) == 600,
              f"{len(parsed[0]['text'])} 字符")
        parsed = runner._parse_plan_json(
            '诊断完毕\n["在 a.py 改 x，改完跑 compileall", "在 b.py 改 y'
        )
        check("截断字符串数组配平救回",
              [it["text"] for it in parsed] == ["在 a.py 改 x，改完跑 compileall", "在 b.py 改 y"],
              str([it["text"] for it in parsed]))
        parsed = runner._parse_plan_json(
            '[{"text":"在 a.py 改 x","files":["a.py"],"docs":["d.md"]'
        )
        check("截断对象数组配平救回",
              parsed[0]["files"] == ["a.py"] and parsed[0]["docs"] == ["d.md"])
        fb = ["在 app/login_timeout.py 落实旧基线"]
        deg = runner._degraded_texts(
            {"title": "t"}, [], [], False, fb,
            {"app/auth.py": 5, "app/login_timeout.py": 1, "docs/登录超时排查.md": 3}, tmp,
        )
        check("降级落点优先规划读过的文件",
              deg[0].startswith("在 app/auth.py") and "login_timeout" not in deg[0],
              deg[0][:60])
        check("无读过文件时降级回原基线",
              runner._degraded_texts({"title": "t"}, [], [], False, fb, {}, tmp) == fb)
        check("清单全是裸路径被拒绝", not runner._plan_actionable(
            [{"text": "docs/接口口径.md"}, {"text": "src/app.vue"}]))
        check("全条无动作也无落点才被拒绝", not runner._plan_actionable(
            [{"text": "口径说明见 docs/接口口径.md 的相关章节"}, {"text": "其余内容参考会议纪要"}]))
        check("过半无动作但有落点不再整组拒绝", runner._plan_actionable(
            [{"text": "看下 app/a.py"}, {"text": "app/b.py"},
             {"text": "在 app/c.py 改 x，改完跑 compileall"}]))
        check("带落点与动作的清单通过", runner._plan_actionable(
            [{"text": "在 app/a.py 改 x，改完跑 compileall"}, {"text": "docs/d.md"}]))
        doc_only_plan = [
            {"text": "更新《任务单详情修改日志改造实施方案》", "files": ["docs/a.md"]},
            {"text": "补充《字段对比与同步改造开发计划》P0 决策表", "files": ["docs/b.md"]},
        ]
        check("有代码候选时纯文档清单被拒绝",
              not runner._plan_actionable(doc_only_plan, needs_code=True),
              str([it["text"] for it in doc_only_plan]))
        check("纯文档清单在文档任务下放行",
              runner._plan_actionable(doc_only_plan))
        check("有代码落点的清单在 needs_code 下通过", runner._plan_actionable(
            [{"text": "在 app/a.py 新增日志写入，改完跑 compileall", "files": ["app/a.py"]},
             {"text": "更新《口径》文档", "files": ["docs/d.md"]}], needs_code=True))
        check("开发类任务要求代码落点", runner._task_wants_code(
            {"title": "任务单详情修改日志", "description": "出设计+开发"}))
        check("纯方案任务不强制改码", not runner._task_wants_code(
            {"title": "改造方案", "description": "只出文档，不写代码"}))
        check("规划agent 工具只读",
              runner.PLAN_TOOLS <= runner.SEARCH_TOOLS
              and not (runner.PLAN_TOOLS & {"code_write", "code_patch", "code_run"}))
        pts = runner._doc_change_points([{"snippet":
            "1. WorkFlowBO.java 增加修改日志写入\n2. 读取相关文件\n- 在 config.py 统一超时配置来源\n"
            "| 文件 | 说明 |\n|---|---|\n| `src/a.vue`（新增） | 新增日志页面：搜索与列表 |\n| `src/b.vue` | 老页面保留原样，仅查历史 |\n"}])
        check("文档改动点提取剔除流程条",
              pts == ["WorkFlowBO.java 增加修改日志写入", "在 config.py 统一超时配置来源",
                      "在 src/a.vue 新增日志页面：搜索与列表（新增文件）"], str(pts))
        check("有可展开的文件片段",
              any(s["kind"] == "file" for s in final["steps"]))

        # --- live prompt：计划必须真的进 prompt，不能只写进时间线 ---
        live_plan = runner._plan_for(task, found, [])
        live_prompt = runner._live_prompt(task, found, [], live_plan, tmp)
        check("计划注入 live prompt",
              all(s in live_prompt for s in live_plan), f"{len(live_plan)} 步")
        check("优先落点注入 live prompt",
              found[0]["path"] in live_prompt, found[0]["path"])
        check("轮次纪律注入 live prompt",
              f"最多 {runner.LIVE_MAX_TURNS} 轮" in live_prompt)
        pack = runner._context_pack(task, found, [], tmp)
        check("上下文包有预算",
              len(pack) <= runner.MAX_PACK_CHARS and (not found or "代码片段" in pack),
              f"{len(pack)}/{runner.MAX_PACK_CHARS} 字符")
        pack_prior = runner._context_pack(
            task, found, [], tmp,
            prior={"paths": [], "gaps": ["补 lims 回调签名"], "run_id": 7})
        check("上下文包带上次未完成项",
              "上次运行未完成项" in pack_prior and "补 lims 回调签名" in pack_prior)
        check("小文件整文注入且带命中标记",
              not found or ("整文件" in pack and "▶" in pack))
        big = tmp / "app" / "big.py"
        big.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 401)), encoding="utf-8")
        dig = runner._file_digest(tmp, "app/big.py", [{"line": 200}], span=8, limit=1600)
        check("大文件只给命中行段",
              "▶" in dig and "line_200 = 200" in dig and "line_100 = 100" not in dig
              and "首 80 行" not in dig and len(dig) <= 1600, f"{len(dig)} 字符")
        dig0 = runner._file_digest(tmp, "app/big.py", [], limit=1600)
        check("无命中大文件给首段摘录", "首 80 行" in dig0 and "line_80 = 80" in dig0)

        # --- 检索基线：关键词噪声 / 业务文件排序 / 符号二跳 ---
        k_noise = runner.keywords_of(
            {"title": "TB解绑模板回调 0813 修改说明 v1.0.6_需求.docx", "description": ""})
        check("文档扩展名不进关键词",
              "docx" not in [x.lower() for x in k_noise], "、".join(k_noise))
        k_flow = runner.keywords_of(
            {"title": "任务流转日志- job_report_log 客户端 ip", "description": ""})
        low_flow = [x.lower() for x in k_flow]
        check("短英文标识符保留", "ip" in low_flow, "、".join(k_flow))
        check("长中文切出业务词",
              "任务流转" in k_flow and "流转日志" in k_flow, "、".join(k_flow))
        check("snake_case 补驼峰探针",
              runner._probe_forms("job_report_log") == ["job_report_log", "JobReportLog"])

        noise = tmp / "LIMS_GZ/WebContent/bg_js/task_log.js"
        noise.parent.mkdir(parents=True, exist_ok=True)
        noise.write_text("// 日志 记录 任务 流转 回调\n" * 40, encoding="utf-8")
        real = tmp / "lims/src/main/java/com/catarc/JobReportLogWriter.java"
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text(
            "class JobReportLogWriter { String job_report_log; // ip\n}\n", encoding="utf-8")
        orig_cand = runner._candidate_files
        try:
            runner._candidate_files = lambda ws_id, keywords=None, limit=160: [
                "LIMS_GZ/WebContent/bg_js/task_log.js",
                "lims/src/main/java/com/catarc/JobReportLogWriter.java",
            ]
            ranked = runner.locate(space_id, k_flow)
        finally:
            runner._candidate_files = orig_cand
        rp = [f["path"] for f in ranked]
        check("业务代码排在旧静态资源前",
              bool(rp) and rp[0].endswith("JobReportLogWriter.java"), "、".join(rp))

        syms = runner._symbols_in([{
            "path": "lims/src/main/java/com/catarc/JobReportLogWriter.java", "kind": "code",
            "hits": [{"line": 1, "text": "class JobReportLogWriter { private TbQueryService svc; }"}],
        }], root=tmp)
        check("从命中文件抽业务类名",
              "TbQueryService" in syms and "JobReportLogWriter" in syms, "、".join(syms))

        # --- 覆盖闸门 + Maven 模块定位 ---
        items_cov = [
            {"kind": "code", "text": "改 A/B", "targets": [
                "lims/src/main/java/A.java", "lims/src/main/java/B.java"]},
            {"kind": "code", "text": "改 C", "targets": ["lims/src/main/java/C.java"]},
            {"kind": "doc", "text": "写文档", "targets": ["docs/x.md"]},
        ]
        gaps = runner._coverage_gaps(items_cov, [
            {"op": "patch", "path": "lims\\src\\main\\java\\A.java"},
            {"op": "write", "path": "./docs/x.md"},
        ])
        check("覆盖缺口只算代码条", [g["index"] for g in gaps] == [1, 2], str(gaps))
        check("覆盖缺口列出漏改文件",
              gaps and gaps[0]["missing"] == ["lims/src/main/java/B.java"]
              and gaps[1]["missing"] == ["lims/src/main/java/C.java"], str(gaps))

        (tmp / "lims" / "pom.xml").write_text("<project/>", encoding="utf-8")
        (tmp / "lims" / "lims-job-service").mkdir(parents=True, exist_ok=True)
        (tmp / "lims" / "lims-job-service" / "pom.xml").write_text(
            "<project/>", encoding="utf-8")
        jf = tmp / "lims/lims-job-service/src/main/java/com/x/A.java"
        jf.parent.mkdir(parents=True, exist_ok=True)
        jf.write_text("class A {}\n", encoding="utf-8")
        check("定位 Maven 模块与基准目录",
              runner._java_compile_plan(
                  ["lims/lims-job-service/src/main/java/com/x/A.java"], tmp,
              ) == [("lims", ["lims-job-service"])],
              str(runner._java_compile_plan(
                  ["lims/lims-job-service/src/main/java/com/x/A.java"], tmp)))
        (tmp / "solo").mkdir(parents=True, exist_ok=True)
        (tmp / "solo" / "pom.xml").write_text("<project/>", encoding="utf-8")
        jf2 = tmp / "solo/src/A.java"
        jf2.parent.mkdir(parents=True, exist_ok=True)
        jf2.write_text("class A {}\n", encoding="utf-8")
        check("无父 pom 时在本模块编译",
              runner._java_compile_plan(["solo/src/A.java"], tmp) == [("solo", [])],
              str(runner._java_compile_plan(["solo/src/A.java"], tmp)))

        # --- 附加指令：关键词 + 项目范围硬约束（run54 场景） ---
        extra = "给更新模板的接口写成 updateTemplate，别管 LIMS_GZ 这个项目，只管 lims 和 lims-web"
        keys2 = runner.keywords_of({"title": "模板接口调整", "description": ""}, extra)
        check("附加指令参与检索关键词",
              any(k.lower() == "updatetemplate" for k in keys2), "、".join(keys2))
        check("无附加指令时不引入杂词",
              "updatetemplate" not in [k.lower() for k in runner.keywords_of(
                  {"title": "模板接口调整", "description": ""})])
        scope = runner._project_scope(extra, tmp)
        check("解析排除项目", scope["exclude"] == ["lims_gz"], str(scope))
        check("解析允许项目", scope["include"] == ["lims", "lims-web"], str(scope))
        check("排除项目路径判越界",
              runner._out_of_scope("LIMS_GZ/src/main/java/TbTemplateDao.java", scope))
        check("允许项目代码路径放行",
              not runner._out_of_scope("lims-web/src/views/template/update.vue", scope))
        check("允许项目内另一项目放行",
              not runner._out_of_scope("lims/src/main/java/TbTemplateController.java", scope))
        check("根级文档不受 include 限制",
              not runner._out_of_scope("TB回调LIMS接口说明-v3.md", scope, code=False))
        check("对不上目录的说法不误过滤",
              runner._project_scope("别管 FooBar 这个项目", tmp)["exclude"] == [])
        found_mix = [
            {"path": "LIMS_GZ/src/main/java/TbTemplateDao.java", "kind": "code"},
            {"path": "lims/src/main/java/TbTemplateController.java", "kind": "code"},
            {"path": "lims-gz-docs/readme.md", "kind": "doc"},
        ]
        kept, dropped = runner._scope_filter_found(found_mix, scope)
        check("候选按项目范围过滤",
              [f["path"] for f in kept] == [
                  "lims/src/main/java/TbTemplateController.java",
                  "lims-gz-docs/readme.md"] and dropped == [
                  "LIMS_GZ/src/main/java/TbTemplateDao.java"], str(dropped))
        plan_mix = [
            {"text": "在 LIMS_GZ 同步日志表加字段", "files": ["LIMS_GZ/src/main/java/TbTemplateDao.java"]},
            {"text": "在 lims 改回调参数为模型id集合", "files": ["lims/src/main/java/TbTemplateController.java"]},
        ]
        kept_p, dropped_p = runner._scope_filter_plan(plan_mix, scope)
        check("清单条目按项目范围剔除",
              len(kept_p) == 1 and "lims 改回调" in kept_p[0]["text"] and len(dropped_p) == 1,
              str(dropped_p))
        scoped_prompt = runner._live_prompt(task, found, [], live_plan, tmp,
                                            extra=extra, scope=scope)
        check("附加指令注入 live prompt（非仅结尾）",
              scoped_prompt.index("updateTemplate") < scoped_prompt.index("## 任务清单"))
        check("范围约束注入 live prompt",
              "忽略项目目录：lims_gz" in scoped_prompt
              and "代码改动只允许落在：lims、lims-web" in scoped_prompt)
        search_prompt = runner._search_prompt(task, found, [], extra=extra, scope=scope)
        check("范围约束注入检索 prompt",
              "忽略项目目录：lims_gz" in search_prompt and "updateTemplate" in search_prompt)

        # --- 工具层硬护栏：排除目录的读写直接拦截，检索结果按路径过滤 ---
        import asyncio

        from openharness.tools.base import ToolResult

        class _Node:
            def __init__(self, **kw: Any) -> None:
                self.__dict__.update(kw)

        class _FakeTool:
            def __init__(self, name: str, output: str) -> None:
                self.name = name
                self._output = output

            async def execute(self, arguments: Any, context: Any) -> ToolResult:
                return ToolResult(output=self._output)

        async def _call(tool: Any, **kw: Any) -> Any:
            return await runner._ScopeGuardTool(tool, scope).execute(_Node(**kw), None)

        blocked_read = asyncio.run(_call(
            _FakeTool("code_read", "不该看到"), path="LIMS_GZ/src/TbAction.java"))
        check("排除目录读取被拦截",
              "已拦截" in blocked_read.output and "不该看到" not in blocked_read.output,
              blocked_read.output[:60])
        ok_read = asyncio.run(_call(
            _FakeTool("code_read", "允许内容"), path="lims/src/A.java"))
        check("允许目录读取放行", ok_read.output == "允许内容", ok_read.output[:30])
        blocked_write = asyncio.run(_call(
            _FakeTool("code_patch", "已写入"), path="LIMS_GZ/src/TbTemplateDao.java"))
        check("排除目录写入被拦截",
              "已拦截" in blocked_write.output and "已写入" not in blocked_write.output)
        blocked_cmd = asyncio.run(_call(
            _FakeTool("code_run", "命令执行了"), command="cd LIMS_GZ && mvn -q compile"))
        check("排除目录验证命令被拦截",
              "已拦截" in blocked_cmd.output and "命令执行了" not in blocked_cmd.output)
        grep_out = asyncio.run(_call(
            _FakeTool("code_grep",
                      "LIMS_GZ/src/A.java:1  解绑\nlims/src/B.java:2  解绑\nLIMS_GZ/docs/x.md:3 解绑"),
            query="解绑"))
        check("grep 结果剔除排除目录",
              "lims/src/B.java" in grep_out.output and "LIMS_GZ" not in grep_out.output,
              grep_out.output[:80])
        search_out = asyncio.run(_call(
            _FakeTool("code_search",
                      "[1] LIMS_GZ/src/A.java:1-2 (score 3)\n片段A\n\n"
                      "[2] lims/src/B.java:5-6 (score 2)\n片段B"),
            query="解绑"))
        check("语义检索结果剔除排除目录",
              "lims/src/B.java" in search_out.output and "LIMS_GZ" not in search_out.output,
              search_out.output[:80])
        class _FakeRegistry2:
            def __init__(self) -> None:
                self._tools = [_FakeTool("code_read", "x"), _FakeTool("code_grep", "y")]

            def list_tools(self) -> list[Any]:
                return self._tools

        guarded = runner._scope_registry(_FakeRegistry2(), scope)
        check("registry 守卫覆盖子agent 工具",
              {t.name for t in guarded.list_tools()} == {"code_read", "code_grep"}
              and all(isinstance(t, runner._ScopeGuardTool) for t in guarded.list_tools()))
        base_reg = _FakeRegistry2()
        check("无范围时不包装", runner._scope_registry(base_reg, {}) is base_reg)

        # --- 任务清单：计划解析成逐条执行的 checklist，每条独立轮次预算 ---
        items = runner._checklist_of(live_plan)
        check("计划解析为任务清单",
              len(items) == len(live_plan)
              and all(i["status"] == "pending" and i["turns"] == 0 for i in items))
        check("离线清单自动抽落点文件",
              any("login_timeout.py" in f for f in items[0]["files"]), str(items[0]["files"]))
        ctx_items = runner._checklist_of(
            ["在 a.py 改 x"], contexts=[{"text": "在 a.py 改 x", "files": ["a.py"], "docs": ["d.md"]}]
        )
        check("规划上下文规划进清单",
              ctx_items[0]["files"] == ["a.py"] and ctx_items[0]["docs"] == ["d.md"])
        check("清单带落点/类型/验收",
              ctx_items[0]["kind"] == "code" and ctx_items[0]["targets"] == ["a.py"]
              and "code_patch" in ctx_items[0]["accept"],
              str({k: ctx_items[0].get(k) for k in ("kind", "targets", "accept")}))
        audit_items = runner._checklist_of(
            ["逐条核对 a.py 与口径", "用 code_write 产出《校验结论.md》"], audit=True)
        check("校验任务不按代码条要求落盘",
              [it["kind"] for it in audit_items] == ["check", "doc"],
              str([it["kind"] for it in audit_items]))
        code_item = {"kind": "code"}
        doc_item = {"kind": "doc"}
        w_patch = [{"op": "patch", "path": "app/a.py"}]
        w_doc = [{"op": "patch", "path": "docs/x.md"}]
        check("代码条零写入不算完成",
              runner._item_verdict(code_item, [], False, []) == "partial")
        check("代码条有写入算完成",
              runner._item_verdict(code_item, w_patch, False, []) == "done")
        check("文档条只改代码不算完成",
              runner._item_verdict(doc_item, w_patch, False, []) == "partial")
        check("文档条落了文档才算完成",
              runner._item_verdict(doc_item, w_doc, False, []) == "done")
        gate_ok, gate_why, gate_code, gate_doc = runner._delivery_gate([code_item], w_doc)
        check("仅文档落盘不放行代码清单",
              not gate_ok and not gate_code and gate_doc == ["docs/x.md"], gate_why)
        gate_ok, _why2, gate_code, _doc2 = runner._delivery_gate([code_item], w_patch)
        check("代码落盘通过交付闸门", gate_ok and gate_code == ["app/a.py"])
        check("纯文档任务不要求代码落盘",
              runner._delivery_gate([doc_item], w_doc)[0])
        gate_ok, gate_why, *_rest = runner._delivery_gate([], w_doc, needs_code=True)
        check("任务要落码时仅改文档不放行（run47 场景）", not gate_ok, gate_why)
        check("清单行标注未落盘", "〔未落盘〕" in runner._checklist_lines(
            [{"text": "在 a.py 改 x", "kind": "code", "status": "partial",
              "targets": ["a.py"], "writes": []}])[0])

        # --- 越条认账：相邻条目被本条顺手完成时直接标 done，不再重复执行 ---
        class _FakeStepWriter:
            def step(self, *args, **kwargs):
                pass

        sp_items = runner._checklist_of(
            ["在 app/auth.py 改 x，改完跑 compileall",
             "在 app/login_timeout.py 改 y，改完跑 compileall"])
        sp_items[0]["status"] = "done"
        runner._mark_spillover_done(
            _FakeStepWriter(), sp_items,
            [{"op": "patch", "path": "app/auth.py"},
             {"op": "patch", "path": "app/login_timeout.py"}], 1)
        check("越条落点全覆盖直接认账",
              sp_items[1]["status"] == "done"
              and "随第 1 条" in str(sp_items[1].get("note"))
              and sp_items[1]["writes"] == ["app/login_timeout.py"],
              str({k: sp_items[1].get(k) for k in ("status", "note", "writes")}))
        sp_pending = runner._checklist_of(
            ["在 app/auth.py 改 x，改完跑 compileall",
             "在 app/login_timeout.py 改 y，改完跑 compileall"])
        sp_pending[0]["status"] = "done"
        runner._mark_spillover_done(
            _FakeStepWriter(), sp_pending, [{"op": "patch", "path": "app/auth.py"}], 1)
        check("落点没被全覆盖不认账", sp_pending[1]["status"] == "pending",
              sp_pending[1]["status"])
        sp_partial = runner._checklist_of(
            ["在 app/auth.py 改 x，改完跑 compileall",
             "在 app/auth.py 改 z，改完跑 compileall"])
        sp_partial[0]["status"] = "partial"
        runner._mark_spillover_done(
            _FakeStepWriter(), sp_partial, [{"op": "patch", "path": "app/auth.py"}], 2)
        check("partial 条目补齐后也认账",
              sp_partial[0]["status"] == "done"
              and "随第 2 条" in str(sp_partial[0].get("note")))
        item_p = runner._item_prompt(1, len(items), items[1]["text"])
        check("清单逐条派发且带独立预算",
              f"第 2/{len(items)} 条" in item_p and f"{runner.LIVE_MAX_TURNS} 轮" in item_p)
        item_ctx = runner._item_prompt(1, 2, "在 a.py 改 x", files=["app/auth.py"],
                                       docs=["docs/登录超时排查.md"], root=tmp, ws_id=space_id,
                                       found=found)
        check("逐条派发注入上下文规划",
              "本条上下文规划" in item_ctx and "app/auth.py" in item_ctx
              and "登录超时排查.md" in item_ctx)
        item_conc = runner._item_prompt(
            1, 2, "在 a.py 改 x", search_text="落点：app/auth.py:12 ipForLog")
        check("后续条目也注入检索结论",
              "已确认落点" in item_conc and "app/auth.py:12" in item_conc)
        from workbench import tools as wb_tools
        wb_tools._SEARCH_USED[(987654, "exec")] = wb_tools.SEARCH_STAGE_BUDGETS["exec"]
        wb_tools.reset_stage_search(987654, "exec")
        check("执行阶段检索预算按条重置", (987654, "exec") not in wb_tools._SEARCH_USED)
        from workbench import codewrite as wb_cw
        wb_cw.verify_cache_put(987655, 42, "python -B -m pytest -q", {
            "id": 1, "command": "python -m pytest -q", "ok": True,
            "returncode": 0, "stdout": "passed", "stderr": "", "ws_id": 42,
        })
        hit = wb_cw.verify_cache_get(987655, 42, "python -m pytest -q")
        check("验证命令缓存命中且忽略 -B",
              hit is not None and hit.get("stdout") == "passed" and "seq" not in hit)
        wb_cw._bump_write_seq(987655, 42)
        check("写入后验证缓存失效",
              wb_cw.verify_cache_get(987655, 42, "python -m pytest -q") is None)

        class _Usage:
            input_tokens = 120
            output_tokens = 30

        w_usage = runner._Writer(run_id)
        w_usage.add_usage("主agent·清单1", _Usage())
        w_usage.add_usage("检索子agent", _Usage())
        dec = runner._decode_run(dict(runner.connection().execute(
            "SELECT * FROM task_runs WHERE id=?", (run_id,)).fetchone()))
        uu = dec.get("usage") or {}
        check("模型用量按 agent 分桶落库",
              uu.get("主agent·清单1", {}).get("input") == 120
              and uu.get("检索子agent", {}).get("output") == 30
              and uu.get("主agent·清单1", {}).get("turns") == 1)
        check("计划不再落盘 plan.md",
              not hasattr(runner, "_write_plan_md") and not (tmp / "plan.md").exists())
        check("步骤带清单归属字段", all("item" in s for s in final["steps"]))

        # --- 轮次用尽：人工决定继续 / 终结 ---
        import asyncio

        async def _gate(approve: bool, idx: int) -> str:
            w_gate = runner._Writer(run_id)

            async def _run() -> str:
                return await runner._turn_limit_gate(
                    w_gate, idx, 2, {"text": "在 a.py 改 x"}, 16, 0, paths=["a.py"]
                )

            task = asyncio.create_task(_run())
            pending = None
            for _ in range(200):
                pending = runner._pending_approval(run_id)
                if pending and pending.get("kind") == "turn_limit":
                    break
                await asyncio.sleep(0.01)
            if not pending or pending.get("kind") != "turn_limit":
                task.cancel()
                return "no-gate"
            runner.decide_approval(run_id, approve, pending["seq"])
            return await task

        check("轮次用尽可人工选择继续", asyncio.run(_gate(True, 0)) == "continue")
        check("轮次用尽可人工终结", asyncio.run(_gate(False, 0)) == "stop")

        # --- 轮次评审：决策模型闭环（继续 / 没意义给指导 / 判不了转人工） ---
        _orig_wave = runner._run_wave
        _orig_ask = runner._ask_model_once

        def _wave_ok(_run_id: int, wave: str):
            return (object(), "fake-model") if wave in ("decision", "plan") else (None, None)

        try:
            runner._run_wave = _wave_ok

            async def _review(raw: str):
                async def _ask(_w, **_kw):
                    return raw
                runner._ask_model_once = _ask
                return await runner._decision_turn_review(
                    runner._Writer(run_id), 0, 2, {"text": "在 a.py 改 x"},
                    16, 0, ["a.py"], ["轮次用尽，返回已完成部分"])

            cont = asyncio.run(_review(
                '{"decision":"continue","guidance":"","reason":"还有没试过的做法"}'))
            check("轮次评审：决策模型可判继续",
                  bool(cont) and cont.get("choice") == "continue"
                  and "没试过" in cont.get("reason", ""))
            reth = asyncio.run(_review(
                '{"decision":"rethink","guidance":"先补验证再拆步","reason":"同做法反复失败"}'))
            check("轮次评审：没意义时给指导",
                  bool(reth) and reth.get("choice") == "rethink"
                  and reth.get("guidance") == "先补验证再拆步")
            stop = asyncio.run(_review(
                '{"decision":"stop","guidance":"","reason":"任务本身不可行"}'))
            check("轮次评审：可判终结本条",
                  bool(stop) and stop.get("choice") == "stop")
            bad = asyncio.run(_review('{"decision":"whatever"}'))
            check("轮次评审：无效判定转人工", bad is None)
            runner._run_wave = lambda _rid, _wave: (None, None)
            noModel = asyncio.run(_review('{"decision":"continue"}'))
            check("轮次评审：无决策模型转人工兜底", noModel is None)
            runner._run_wave = _wave_ok

            async def _ask_plan(_w, **_kw):
                return "1. 改 A\n2. 验证 A"
            runner._ask_model_once = _ask_plan
            plan = asyncio.run(runner._plan_replan(
                runner._Writer(run_id), "先补验证", {"text": "改 x"}, 16, ["a.py"], []))
            check("规划模型按指导出新方案", "改 A" in plan and "验证 A" in plan)

            async def _ask_fail(_w, **_kw):
                raise RuntimeError("boom")
            runner._ask_model_once = _ask_fail
            plan0 = asyncio.run(runner._plan_replan(
                runner._Writer(run_id), "先补验证", {"text": "改 x"}, 16, ["a.py"], []))
            check("规划模型不可用时回空串走纯指导", plan0 == "")
        finally:
            runner._run_wave = _orig_wave
            runner._ask_model_once = _orig_ask

        # --- live 工具白名单：索引/空间/任务/数据库不该出现在执行 Agent 手里 ---
        class _FakeTool:
            def __init__(self, name: str) -> None:
                self.name = name

        class _FakeRegistry:
            def list_tools(self) -> list[_FakeTool]:
                return [_FakeTool(n) for n in (
                    "code_read", "code_patch", "code_run", "doc_search",
                    "doc_index", "code_index", "code_spaces", "db_query", "task_update",
                )]

        exposed = {t.name for t in runner._live_registry(_FakeRegistry()).list_tools()}
        check("live 保留读写与检索工具",
              {"code_read", "code_patch", "code_run", "doc_search"} <= exposed,
              "、".join(sorted(exposed)))
        check("live 屏蔽管理与索引工具",
              not ({"doc_index", "code_index", "code_spaces", "db_query", "task_update"} & exposed),
              "、".join(sorted(exposed)))

        # --- 测试管线：工具子集 / 阶段键 / 用例解析 / 测试入口闸门 ---
        check("测试工具只读+白名单执行",
              runner.PLAN_TOOLS <= runner.TEST_TOOLS
              and not (runner.TEST_TOOLS & {"code_write", "code_patch", "code_delete"}))
        check("测试阶段键与主阶段一致",
              [k for k, _, _ in runner.TEST_PHASES] == [k for k, _, _ in runner.PHASES])
        env, cases = runner._parse_cases_json(
            '{"env":"地址/账号见 docs/env.md","cases":[{"name":"编译基线","kind":"command",'
            '"cmd":"python -m compileall -q .","expect":"exit 0"}]}'
        )
        check("用例解析含环境出处",
              "docs/env.md" in env and cases[0]["cmd"].startswith("python -m compileall"))
        try:
            runner._parse_cases_json("没有用例")
            check("用例垃圾输出被拒绝", False, "没有抛错")
        except ValueError:
            check("用例垃圾输出被拒绝", True)
        try:
            runner.start_test(run_id)
            check("测试入口要求 live 能力", False, "没有抛错")
        except runner.RunError as exc:
            check("测试入口要求 live 能力", "实际执行" in str(exc), str(exc))
        with db_module.transaction() as tx:
            cur = tx.execute(
                "INSERT INTO task_runs(task_id,ws_id,title,status,mode) VALUES(?,?,?,?,?)",
                (int(task["id"]), space_id, "未完成", "running", "live"),
            )
            busy_id = int(cur.lastrowid or 0)
        try:
            runner.start_test(busy_id)
            check("测试入口拒绝未完成运行", False, "没有抛错")
        except runner.RunError as exc:
            check("测试入口拒绝未完成运行", "已完成" in str(exc), str(exc))
        with db_module.transaction() as tx:
            tx.execute("DELETE FROM task_runs WHERE id=?", (busy_id,))
        patch_preview = runner._tool_input_text(
            "code_patch", {"path": "a.py", "old": "x = 1", "new": "x = 2"}
        )
        check("patch 审批预览可读",
              "【改动】" in patch_preview and "【diff】" in patch_preview
              and "- x = 1" in patch_preview and "+ x = 2" in patch_preview)

        # --- 敏感信息脱敏 ---
        detail = "\n".join(s["detail"] for s in final["steps"])
        check("口令不落时间线", "SuperSecret123" not in detail)
        check("脱敏后仍保留键名", "password" in detail)

        # --- 只读边界：文件没被改过 ---
        untouched = all(
            (tmp / rel).read_text(encoding="utf-8") == text for rel, text in files.items()
        )
        check("演练不改文件", untouched)
        writes = db_module.connection().execute(
            "SELECT COUNT(*) AS c FROM code_writes WHERE ws_id=?", (space_id,)
        ).fetchone()["c"]
        check("没有产生写记录", int(writes) == 0, f"{writes} 条")

        # --- 增量读取 ---
        all_steps = runner.steps_since(run_id, 0)
        tail = runner.steps_since(run_id, int(all_steps[-2]["seq"]) - 1)
        check("按 seq 增量拉取", len(tail) == 2, f"{len(tail)}/{len(all_steps)}")
        check("run 列表带步骤数",
              runner.list_runs(task["id"], 5)[0]["step_count"] == len(all_steps))

        # --- 页面轮询口：一次请求带回 运行头 + 增量 + 最新思考 + 审批 ---
        polled = runner.poll(run_id, int(all_steps[-2]["seq"]) - 1)
        check("轮询口的增量与 steps_since 一致",
              [s["seq"] for s in polled["steps"]] == [s["seq"] for s in tail],
              f"{len(polled['steps'])}/{len(tail)}")
        check("轮询口不带步骤全量正文以外的多余字段",
              set(polled) == {"run", "steps", "think", "approval"}, "、".join(sorted(polled)))
        check("轮询口没有待审批时给 pending:false",
              polled["approval"] == {"pending": False}, str(polled["approval"]))
        check("轮询口的运行头已解码", polled["run"]["status"] == "done"
              and isinstance(polled["run"]["checklist"], list))
        full = runner.poll(run_id, 0)
        check("轮询口 after=0 给全量步骤", [s["seq"] for s in full["steps"]]
              == [s["seq"] for s in all_steps], f"{len(full['steps'])}/{len(all_steps)}")
        bare = runner.poll(run_id, 0, with_steps=False)
        check("轮询口可以不拉步骤", bare["steps"] == [] and bare["run"]["id"] == run_id)
        slim = runner.poll(run_id, 0, lite=True)
        check("精简轮询不带计划但带清单指纹",
              "plan" not in slim["run"] and isinstance(slim["run"].get("ck_ver"), str)
              and len(slim["run"]["checklist"]) == len(full["run"]["checklist"]))
        check("完整运行头带计划与清单全文",
              isinstance(runner.head(run_id)["run"]["plan"], list)
              and runner.head(run_id)["approval"] == {"pending": False})
        check("清单指纹只看文本", runner.checklist_version(
            [{"text": "a", "status": "pending"}, {"text": "b", "status": "done"}]
        ) == runner.checklist_version([{"text": "a", "status": "done"}, {"text": "b", "status": "done"}])
            and runner.checklist_version([{"text": "a"}]) != runner.checklist_version([{"text": "c"}]))
        listed = runner.list_runs(task["id"], 5)[0]
        check("运行列表不再携带清单与汇总",
              listed["checklist"] == [] and not listed.get("summary") and listed["plan"] == []
              and listed["step_count"] == len(all_steps))

        # --- 取消是幂等的 ---
        again = runner.cancel(run_id)
        check("停止已完成的运行不报错", again["status"] == "done", again["status"])

        # --- 参数校验 ---
        try:
            runner.start(999999, "dry")
            check("不存在的任务被拒绝", False, "没有抛错")
        except runner.RunError as exc:
            check("不存在的任务被拒绝", True, str(exc)[:40])
        try:
            runner.start(task["id"], "wild")
            check("非法模式被拒绝", False, "没有抛错")
        except runner.RunError:
            check("非法模式被拒绝", True)

        # --- 审批项的离线智能分析（不调模型） ---
        a_comment = runner._approval_analysis("code_patch", {
            "path": "a.py", "old": "# old\nvalue = 1", "new": "# new\nvalue = 1",
        })
        check("纯注释补丁判为低风险", a_comment["level"] == "low", str(a_comment["tags"]))
        a_logic = runner._approval_analysis("code_patch", {
            "path": "a.py", "old": "if x:\n    return 1", "new": "if x and y:\n    return 2",
        })
        check("逻辑补丁判为中风险并给要点",
              a_logic["level"] == "medium" and len(a_logic["points"]) >= 2,
              str(a_logic["points"]))
        a_run_ok = runner._approval_analysis("code_run", {"command": "python -m compileall -q ."})
        a_run_bad = runner._approval_analysis("code_run", {"command": "rm -rf /"})
        check("白名单命令低风险 / 越界命令高风险",
              a_run_ok["level"] == "low" and a_run_bad["level"] == "high")
        check("白名单外命令标记不可执行",
              a_run_ok.get("allowed") is True and a_run_bad.get("allowed") is False)

        # --- code_run：cd 子目录 + 白名单命令（run57 的 mvn 写法） ---
        cd_cmd = "cd lims && mvn -q -pl lims-job-service -am compile -DskipTests"
        argv, subdir = codewrite.parse_command(cd_cmd)
        check("cd 子目录命令可解析",
              argv[:1] == ["mvn"] and subdir == "lims" and "-DskipTests" in argv,
              f"{subdir} {argv[:4]}")
        a_cd = runner._approval_analysis("code_run", {"command": cd_cmd})
        check("cd 子目录白名单命令判低风险",
              a_cd["level"] == "low" and a_cd.get("allowed") is True, str(a_cd["points"]))
        for bad in ("cd .. && mvn -q compile", "cd C:/x && mvn -q compile",
                    "cd lims && rm -rf .", "cd lims && mvn -q compile; rm x"):
            try:
                codewrite.parse_command(bad)
                check(f"非法 cd 写法被拒绝：{bad}", False, "没有抛错")
            except codewrite.CodeWriteError:
                check(f"非法 cd 写法被拒绝：{bad}", True)

        # --- 审批记忆：同一次运行内完全相同的操作不再重复弹窗 ---
        sig = runner._approval_signature("code_run", {"command": cd_cmd})
        check("审批签名按命令归一化",
              bool(sig) and sig == runner._approval_signature(
                  "code_run", {"command": "  " + cd_cmd + "  "}))
        runner._memo_clear(424242)
        check("未批准前不命中记忆", not runner._memo_hit(424242, sig))
        runner._memo_add(424242, sig)
        check("批准后同运行相同命令命中记忆",
              runner._memo_hit(424242, sig) and not runner._memo_hit(424243, sig))
        runner._memo_clear(424242)
        check("运行结束清空审批记忆", not runner._memo_hit(424242, sig))
        patch_sig = runner._approval_signature(
            "code_patch", {"path": "a.py", "old": "x = 1", "new": "x = 2"})
        check("补丁审批签名含路径与内容摘要",
              patch_sig.startswith("code_patch:a.py:")
              and patch_sig != runner._approval_signature(
                  "code_patch", {"path": "a.py", "old": "x = 1", "new": "x = 3"}))
        check("删除类操作不做审批记忆",
              runner._approval_signature("code_delete", {"path": "a.py"}) == "")

        # --- 审批：步骤号与倒计时（不真的阻塞运行线程） ---
        fake_event = threading.Event()
        fake_run = 987654
        try:
            runner._APPROVALS[fake_run] = {7: {
                "run_id": fake_run, "seq": 7, "tool": "code_patch", "reason": "test",
                "detail": "文件：a.py\n【改动】调整赋值，+1/-1 行\n【diff】\n- x = 1\n+ x = 2",
                "analysis": a_logic,
                "event": fake_event, "decision": False,
                "created_at": __import__("time").time(), "timeout": 600,
            }}
            pending = runner._pending_approval(fake_run)
            check("审批带步骤号与倒计时",
                  bool(pending and pending["seq"] == 7 and pending["expires_in"] > 0),
                  str(pending and pending["expires_in"]))
            check("审批带完整明细",
                  bool(pending and "【改动】" in pending.get("detail", "")
                       and "【diff】" in pending.get("detail", "")))
            check("审批接口带智能分析结果",
                  bool(pending and pending.get("analysis", {}).get("level") == "medium"))
            try:
                runner.decide_approval(fake_run, True, 8)
                check("过期步骤号被拒绝", False, "没有抛错")
            except runner.RunError:
                check("过期步骤号被拒绝", True)
            verdict = runner.decide_approval(fake_run, True, 7)
            check("按步骤号批准成功", verdict["approved"] and verdict["seq"] == 7)

            # --- 并行审批：同一 run 多条待决，互不覆盖、逐条决策 ---
            ev_a, ev_b = threading.Event(), threading.Event()
            now = __import__("time").time()
            item_a = {"run_id": fake_run, "seq": 11, "tool": "code_patch", "reason": "a",
                      "detail": "文件：a.py", "analysis": a_logic,
                      "event": ev_a, "decision": False, "created_at": now, "timeout": 600}
            item_b = {"run_id": fake_run, "seq": 12, "tool": "code_patch", "reason": "b",
                      "detail": "文件：b.py", "analysis": a_logic,
                      "event": ev_b, "decision": False, "created_at": now, "timeout": 600}
            runner._APPROVALS[fake_run] = {11: item_a, 12: item_b}
            pending = runner._pending_approval(fake_run)
            check("并行审批返回最早一条且带数量",
                  bool(pending and pending["seq"] == 11 and pending["pending_count"] == 2),
                  str(pending and pending["seq"]))
            v_b = runner.decide_approval(fake_run, True, 12)
            check("按步骤号批准其中一条，只唤醒它",
                  v_b["seq"] == 12 and ev_b.is_set() and not ev_a.is_set()
                  and item_b["decision"] is True)
            pending = runner._pending_approval(fake_run)
            check("剩余审批仍待决", bool(pending and pending["seq"] == 11))
            v_a = runner.decide_approval(fake_run, False, 11)
            check("最后一条决策后注册表清空",
                  v_a["seq"] == 11 and ev_a.is_set() and item_a["decision"] is False
                  and runner._pending_approval(fake_run) is None)

            # --- 批量决策：一键批准本轮全部待决审批 ---
            ev_c, ev_d = threading.Event(), threading.Event()
            item_c = dict(item_a, seq=21, event=ev_c, decision=False)
            item_d = dict(item_b, seq=22, event=ev_d, decision=False)
            runner._APPROVALS[fake_run] = {21: item_c, 22: item_d}
            v_all = runner.decide_all_approvals(fake_run, True)
            check("批量批准唤醒全部待决审批",
                  v_all["count"] == 2 and v_all["seqs"] == [21, 22]
                  and ev_c.is_set() and ev_d.is_set()
                  and item_c["decision"] is True and item_d["decision"] is True
                  and runner._pending_approval(fake_run) is None)
            try:
                runner.decide_all_approvals(fake_run, True)
                check("无待决时批量批准报错", False, "没有抛错")
            except runner.RunError:
                check("无待决时批量批准报错", True)
        finally:
            runner._APPROVALS.pop(fake_run, None)

        # --- live 未配置时给出可读原因 ---
        ready, why = runner._live_ready()
        check("未配置 Key 时 live 不可用", not ready, why[:48])
    finally:
        try:
            if space_id:
                spaces.delete_space(space_id, drop_index=False)
        except Exception:
            pass
        settings.db_path, settings.db_url = old_db, old_url
        settings.doc_root, settings.doc_root_pinned = old_root, old_pinned
        settings.use_llm = old_llm
        settings.tree_dir = old_tree
        settings.index_db_path = old_index
        if old_model_env is None:
            os.environ.pop("WORKBENCH_MODEL_CONFIG", None)
        else:
            os.environ["WORKBENCH_MODEL_CONFIG"] = old_model_env
        db_module.dbio.reset()
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for item in checks if item["ok"])
    return {
        "passed": passed,
        "total": len(checks),
        "ok": passed == len(checks),
        "checks": checks,
    }


def main() -> int:
    result = run()
    for item in result["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        detail = f"　{item['detail']}" if item["detail"] else ""
        print(f"[{mark}] {item['name']}{detail}")
    print(f"\n{result['passed']}/{result['total']} 通过")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
