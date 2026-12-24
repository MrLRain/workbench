"""Mac 桌面窗口专用。输入只生成有限动作，实际执行必须经过本机原生确认。"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import unicodedata
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from workbench.config import DATA_DIR, settings

APPS = {
    "访达": "com.apple.finder", "文本编辑": "com.apple.TextEdit", "计算器": "com.apple.calculator",
    "备忘录": "com.apple.Notes", "日历": "com.apple.iCal", "提醒事项": "com.apple.reminders",
    "预览": "com.apple.Preview", "Safari": "com.apple.Safari", "Chrome": "com.google.Chrome",
    "微信": "com.tencent.xinWeChat", "飞书": "com.bytedance.macos.feishu",
    "企业微信": "com.tencent.WeWorkMac", "邮件": "com.apple.mail", "QQ": "com.tencent.qq",
    "Pages": "com.apple.Pages", "Numbers": "com.apple.Numbers", "Keynote": "com.apple.Keynote",
    "WPS": "com.kingsoft.wpsoffice.mac", "地图": "com.apple.Maps", "音乐": "com.apple.Music",
    "照片": "com.apple.Photos", "时钟": "com.apple.clock",
}
ALIASES = {"finder": "访达", "textedit": "文本编辑", "calculator": "计算器", "notes": "备忘录",
           "浏览器": "Safari", "谷歌浏览器": "Chrome", "google chrome": "Chrome", "谷歌": "Chrome",
           **{k.lower(): k for k in APPS}}
KEYS = {"tab": 48, "shift+tab": 48, "esc": 53, "cmd+a": 0, "cmd+f": 3, "cmd+n": 45,
        "cmd+t": 17, "cmd+l": 37, "cmd+z": 6, "cmd+s": 1, "cmd+r": 15,
        "left": 123, "right": 124, "down": 125, "up": 126, "enter": 36}
FILES = {"find", "mkdir", "move", "organize"}
READ = {"windows", "find"}
LOCK = threading.Lock()


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    op: Literal["windows", "open", "browse", "search", "inspect", "click", "type", "fill",
                "key", "find", "mkdir", "move", "organize"]
    app: str = Field(default="", max_length=32)
    value: str = Field(default="", max_length=280)
    target: str = Field(default="", max_length=140)


def _visible(text: str) -> bool:
    return all(unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in text)


def validate(actions: list[Action]) -> list[Action]:
    if not 1 <= len(actions) <= 8:
        raise ValueError("一次可执行 1 至 8 步，请拆分任务。")
    result = []
    for a in actions:
        if not _visible(a.app + a.value + a.target):
            raise ValueError("操作中不能带有控制字符或隐藏字符。")
        if settings.permission_mode == "readonly" and a.op not in READ:
            raise ValueError("工作台处于只读模式，仅可查看窗口或查找文件。")
        if a.op in FILES or a.op == "windows":
            if a.app or (len(actions) > 1 and a.op == "organize"):
                raise ValueError("请单独执行文件整理，文件命令无需指定应用。")
        else:
            app = ALIASES.get(a.app.lower())
            if not app:
                raise ValueError("请指定支持的应用，例如 Safari、Chrome、文本编辑、备忘录。")
            a = a.model_copy(update={"app": app})
        if a.op in ("search", "browse") and a.app not in ("Safari", "Chrome"):
            raise ValueError("浏览器仅支持 Safari 和 Chrome。")
        if a.op == "browse":
            url = urlsplit(a.value)
            if (url.scheme not in ("https", "http") or not url.hostname or url.username is not None
                    or "\\" in a.value or any(c.isspace() for c in a.value)):
                raise ValueError("仅支持不含登录凭证的 http 或 https 网址。")
        if a.op == "key" and a.value not in KEYS:
            raise ValueError("可用按键：" + "、".join(KEYS))
        if a.op in ("open", "windows", "inspect", "organize"):
            if a.value:
                raise ValueError("操作包含多余参数。")
        elif not a.value.strip() and a.op != "find":
            raise ValueError("请补全操作内容。")
        if (a.op in ("move", "fill")) != bool(a.target.strip()):
            raise ValueError("请检查文件目标路径或表单字段。")
        if a.op == "move" and Path(a.value).suffix.lower() != Path(a.target).suffix.lower():
            raise ValueError("移动或重命名时请保留原扩展名。")
        result.append(a)
    return result


class UnrecognizedStep(ValueError):
    """仅语法未识别时可以请求模型协助，校验失败直接停止。"""


def parse(text: str) -> list[Action]:
    """常用命令直接本地解析，不把文本发往模型。"""
    app = ""
    actions = []
    for part in re.split(r"[；;]|，(?:然后|再)?(?=打开|输入|填写|点击|按|搜索|查看|切换|新建|移动|访问)|\s+然后\s+", text):
        line = re.sub(r"^(?:请帮我|请|帮我|再|然后)\s*", "", part.strip())
        if line in ("查看窗口", "列出窗口", "查看应用", "有哪些窗口"):
            actions.append(Action(op="windows"))
            continue
        if line in ("整理文件", "按类型整理文件", "整理文件夹"):
            actions.append(Action(op="organize"))
            continue
        if m := re.fullmatch(r"(?:查找文件|搜索文件|查找|列出文件)\s*(.*)", line):
            actions.append(Action(op="find", value=m[1]))
            continue
        if m := re.fullmatch(r"(?:新建|创建)文件夹\s*(.+)", line):
            actions.append(Action(op="mkdir", value=m[1]))
            continue
        if m := re.fullmatch(r"(?:移动|重命名)\s*(.+?)\s*(?:到|为|->)\s*(.+)", line):
            actions.append(Action(op="move", value=m[1], target=m[2]))
            continue
        prefix = re.match(r"(?:在|用)\s*(%s)\s*(?:中|里)?\s*" %
                          "|".join(map(re.escape, sorted(ALIASES, key=len, reverse=True))), line, re.I)
        if prefix:
            app = ALIASES[prefix[1].lower()]
            line = line[prefix.end():]
        if m := re.fullmatch(r"(?:打开|访问)?\s*(https?://\S+)", line, re.I):
            actions.append(Action(op="browse", app=app or "Safari", value=m[1]))
        elif m := re.fullmatch(r"(?:搜索|网页搜索|上网搜索)\s*(.+)", line):
            actions.append(Action(op="search", app=app or "Safari", value=m[1]))
        elif m := re.fullmatch(r"(?:打开|切换到|启动)\s*(.+)", line):
            app = ALIASES.get(m[1].lower(), "")
            if not app:
                raise ValueError("未识别应用。网址请带 https:// 前缀。")
            actions.append(Action(op="open", app=app))
        elif line in ("查看控件", "查看按钮", "查看表单"):
            actions.append(Action(op="inspect", app=app))
        elif m := re.fullmatch(r"(点击|输入|按下|按|快捷键)\s*(.+)", line):
            op = {"点击": "click", "输入": "type"}.get(m[1], "key")
            value = m[2].replace("⌘", "cmd+").lower() if op == "key" else m[2]
            actions.append(Action(op=op, app=app, value=value))
        elif m := re.fullmatch(r"填写\s*(.+?)\s*[=＝]\s*(.+)", line):
            actions.append(Action(op="fill", app=app, target=m[1], value=m[2]))
        else:
            raise UnrecognizedStep("未识别这一步。请参考操作示例，多步用分号分隔。")
    return validate(actions)


def model_plan(text: str, cfg: dict) -> list[Action]:
    from openai import OpenAI

    prompt = (
        "把用户明确要求的 Mac 操作转成 JSON 数组，最多8步，不补充额外操作，不执行代码。"
        "不支持或有歧义时输出[]。只输出JSON。每步为{op,app,value,target}，不用的字段省略。"
        "windows查看窗口；open打开应用；inspect查看控件；click按控件名称；type输入文字；"
        "fill按target字段名填写value；key按快捷键；browse访问完整网址；search搜索网页。"
        "除windows和文件操作外每步都要给app，浏览器默认Safari。参数写入value，"
        "open/inspect/windows/organize没有value。文件路径相对于待选目录，"
        "find按文件名搜索，mkdir建目录，move从value移动到target完整相对文件名，"
        "organize按类型整理当前目录。禁止猜测个人信息、密码或网址。应用和快捷键分别为"
        + json.dumps([list(APPS), list(KEYS)], ensure_ascii=False)
    )
    try:
        with OpenAI(api_key=cfg["api_key"], base_url=cfg.get("base_url") or None,
                    timeout=25, max_retries=0) as client:
            response = client.chat.completions.create(
                model=cfg["model"], messages=[{"role": "system", "content": prompt},
                                              {"role": "user", "content": text}])
        raw = response.choices[0].message.content or ""
        actions = TypeAdapter(list[Action]).validate_json(raw)
    except Exception as exc:
        raise ValueError("模型没有返回可用的操作计划，请改用示例命令。") from exc
    return validate(actions)


def describe(a: Action) -> str:
    return {
        "windows": "列出当前窗口", "open": f"打开 {a.app}", "inspect": f"查看 {a.app} 可用控件",
        "browse": f"{a.app} 访问 {a.value}", "search": f"{a.app} 用必应搜索「{a.value}」",
        "click": f"{a.app} 点击「{a.value}」", "type": f"{a.app} 向当前焦点输入「{a.value}」",
        "fill": f"{a.app} 填写「{a.target}」为「{a.value}」", "key": f"{a.app} 按 {a.value}",
        "find": f"查找文件「{a.value or '全部'}」", "mkdir": f"新建文件夹 {a.value}",
        "move": f"移动 {a.value} → {a.target}", "organize": "按类型整理文件",
    }[a.op]


def _safe(root: Path, name: str) -> Path:
    parts = name.split("/")
    if any(not p or p.startswith(".") or p.endswith(".app") for p in parts):
        raise ValueError("只能使用选定目录内的普通相对路径，不能操作隐藏文件或应用包。")
    p = root
    for part in parts:
        p = p / part
        if p.is_symlink():
            raise ValueError("不能操作符号链接。")
    if not _visible(name) or p.resolve() != p or p.is_relative_to(DATA_DIR.resolve()):
        raise ValueError("不能操作工作台数据或目录外的文件。")
    return p


def prepare_files(actions: list[Action], root: Path) -> list[Action]:
    if not _visible(str(root)) or root == Path("/") or root == Path.home() or root.is_relative_to(DATA_DIR.resolve()):
        raise ValueError("请选择具体的工作文件夹。")
    if actions[0].op == "organize":
        actions = []
        for f in sorted(root.iterdir()):
            if f.name.startswith(".") or f.is_symlink() or not f.is_file() or not _visible(f.name):
                continue
            ext = f.suffix.lower().strip(".")
            if not re.fullmatch("[a-z0-9]{1,12}", ext):
                continue
            actions.append(Action(op="move", value=f.name, target=f"{ext.upper()}/{f.name}"))
            if len(actions) == 8:
                break
        if not actions:
            raise ValueError("没有可整理的普通文件。")
    targets = set()
    for a in actions:
        if a.op in ("move", "mkdir"):
            src = _safe(root, a.value)
            if a.op == "move" and not src.is_file():
                raise ValueError(f"未找到普通文件：{a.value}")
            dest = _safe(root, a.target) if a.op == "move" else src
            if dest.exists() or dest in targets:
                raise ValueError(f"目标已存在或重复，未执行：{dest.name}")
            targets.add(dest)
    return validate(actions)


def file_action(root: Path, a: Action) -> str:
    if a.op == "find":
        hits = []
        for folder, dirs, files in os.walk(root):
            dirs[:] = [n for n in dirs if not n.startswith(".") and not n.endswith(".app")
                       and not (Path(folder) / n).is_symlink() and Path(folder) / n != DATA_DIR.resolve()]
            for f in files:
                p = Path(folder) / f
                if not f.startswith(".") and a.value.casefold() in f.casefold() and not p.is_symlink():
                    hits.append(str(p.relative_to(root)))
                    if len(hits) >= 30:
                        return "前 30 个匹配文件\n" + "\n".join(hits)
        return "\n".join(hits) or "未找到匹配文件"
    src = _safe(root, a.value)
    if a.op == "mkdir":
        src.mkdir(parents=True)
    elif a.op == "move":
        if not src.is_file():
            raise ValueError("源文件已变更，已停止。")
        dest = _safe(root, a.target)
        if dest.exists():
            raise ValueError("目标已存在，已停止。")
        dest.parent.mkdir(parents=True, exist_ok=True)
        # macOS RENAME_EXCL 在系统调用内保证不覆盖同名文件。
        import ctypes
        rename = ctypes.CDLL(None, use_errno=True).renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        if rename(os.fsencode(src), os.fsencode(dest), 4):
            raise OSError(ctypes.get_errno(), "移动失败，未覆盖目标文件")
    else:
        raise ValueError("未知文件操作。")
    return describe(a)


def _audit(a: Action, ok: bool, detail: str, actor: str = "desktop") -> None:
    try:
        from workbench.db import audit
        audit("computer_" + a.op, "read" if a.op in READ else "write",
              {"app": a.app}, ok, detail, actor)
    except Exception:
        pass  # 审计故障不能让已执行的操作被误判为可重试


def run(window, origin: str, message: str, use_model: bool | None = None, *,
        activity: list[dict] | None = None) -> str:
    """仅从桌面桥接调用。计划、确认和执行在同一个调用内完成。"""
    from workbench import mac_control

    def local():
        return (window.get_current_url() or "").split("#")[0].split("?")[0] == origin + "/"

    if sys.platform != "darwin" or not local():
        return "电脑操作仅支持 Mac 桌面版主窗口。"
    if not LOCK.acquire(blocking=False):
        return "已有电脑操作正在进行。"
    done = []
    try:
        if settings.permission_mode == "readonly" and use_model:
            raise ValueError("只读模式下请使用本地指令。")
        if not isinstance(message, str) or not 0 < len(message) <= 600 or not _visible(message):
            raise ValueError("请输入 1 至 600 个可见字符。")
        # 新版界面传 None，旧版显式 False 保持仅本地，True 仍须本人确认。
        actions = None
        if not use_model:
            try:
                actions = parse(message)
            except UnrecognizedStep:
                if use_model is not None or settings.permission_mode == "readonly":
                    raise
        if actions is None:
            from workbench import models

            cfg = models.resolve()
            if not (settings.use_llm or models.llm_allowed()) or not cfg.get("ready"):
                raise ValueError("无法在本机解析这条指令。请参考操作示例，或在门户设置中启用模型。")
            if not local() or settings.permission_mode == "readonly":
                return "已停止，未发送指令。"
            reason = "本机未能识别这条指令。" if use_model is None else ""
            question = (f"{reason}允许将以下指令发给 {cfg['model']} 规划步骤吗？\n\n"
                        f"{message}\n\n可能产生模型费用。执行前会再请你核对操作。")
            if not window.create_confirmation_dialog("请求使用模型规划", question) or not local():
                return "已取消，未发送指令。"
            if activity is not None:
                activity.append(dict(phase="context", title="使用模型规划", detail=cfg["model"], kind="note"))
            actions = model_plan(message, cfg)
        root = None
        if any(a.op in FILES for a in actions):
            from webview import FileDialog
            selected = window.create_file_dialog(FileDialog.FOLDER)
            if not selected:
                return "未选择目录，已取消。"
            root = Path(selected[0]).resolve(strict=True)
            actions = prepare_files(actions, root)
        preview = "\n".join(f"{i}. {describe(a)}" for i, a in enumerate(actions, 1))
        if root:
            preview = f"目录：{root}\n" + preview
        if len(preview) > 750:
            raise ValueError("操作预览过长，请分批执行。")
        if not local() or not window.create_confirmation_dialog("电脑操作", "允许 Workbench 操作这台 Mac？\n" + preview):
            return "已取消，未执行。"
        previous = ""
        for a in actions:
            if not local():
                raise ValueError("工作台已切换页面，停止执行。")
            if activity is not None:
                # 只在用户确认之后记录。输入和表单值不在活动栏重复展示。
                title = f"{a.app} 输入文字" if a.op == "type" else (
                    f"{a.app} 填写表单" if a.op == "fill" else describe(a))
                event = dict(tool="computer", browser=a.app in ("Safari", "Chrome"),
                             kind="err", title=title, detail="操作未完成")
                activity.append(event)
            try:
                if a.op in FILES:
                    result = file_action(root, a)
                else:
                    result = mac_control.perform(a, APPS, KEYS, previous)
                previous = a.app
            except Exception:
                _audit(a, False, "停止")
                raise
            _audit(a, True, "完成")
            if activity is not None:
                event.update(kind="ok", detail=result)
            done.append(result)
    except ValidationError:
        done.append("参数格式或长度超出范围，请缩短指令。")
    except (ValueError, OSError) as exc:
        done.append(f"已停止：{exc}")
    except Exception as exc:
        done.append(f"操作中断（{type(exc).__name__}），请检查目标应用和系统权限。")
    finally:
        LOCK.release()
    return "\n".join(done)
