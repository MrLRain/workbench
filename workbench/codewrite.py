"""写代码：在指定空间内写文件、打补丁、建目录、移动、删除、执行受控命令。

安全边界：
- 所有路径都过 ``codebase.safe_path``，越出空间根目录直接拒绝；
- 拒绝写 ``.git`` / 依赖目录 / 密钥文件（``.env.example`` 这类模板除外）；
- 改动前自动备份到 ``workbench/data/backups``，``revert`` 可回滚；
- 删除是「移入备份区」而非物理擦除；目录默认只允许删空的；
- 命令执行只认白名单前缀，拒绝 shell 元字符，带超时。
"""

from __future__ import annotations

import difflib
import os
import re
import shlex
import shutil
import subprocess
import threading
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from workbench import codebase, spaces
from workbench.config import DATA_DIR
from workbench.db import connection, transaction

BACKUP_ROOT = DATA_DIR / "backups"
MAX_WRITE_BYTES = 2 * 1024 * 1024

# 中文 Windows 上 mvn/javac 默认按 GBK 输出本地化报错，子进程输出按 UTF-8 解码
# 会变成乱码，模型读不懂编译错误只能盲试。强制英文 + UTF-8；openharness BashTool
# 与 run_command 的子进程都继承这份环境。
_MAVEN_LOCALE = "-Duser.language=en -Duser.country=US -Dfile.encoding=UTF-8"
if _MAVEN_LOCALE not in os.environ.get("MAVEN_OPTS", ""):
    os.environ["MAVEN_OPTS"] = (os.environ.get("MAVEN_OPTS", "") + " " + _MAVEN_LOCALE).strip()
# 每次写入留一份改后内容快照，链路里才能回看「当次改了什么」而不受后续改动影响
MAX_SNAPSHOT = 512 * 1024
DEFAULT_TIMEOUT = 60

# 当次写入属于哪次运行：由 runner 在 live 开始时 bind，工具线程经 to_thread 继承
_RUN_CTX: ContextVar[int] = ContextVar("wb_run_id", default=0)

# 落盘事件钩子（ws_id）：tools 层挂检索缓存失效用，记账成功后同步调用
WRITE_HOOKS: list[Any] = []

# 写完这些后缀会被标成「产出的文档」，任务链路里单独列一组
DOC_SUFFIXES = frozenset({".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".org"})


def bind_run(run_id: int) -> Any:
    """把当前上下文绑定到某次运行，返回 token，配合 :func:`unbind_run` 使用。"""
    return _RUN_CTX.set(int(run_id or 0))


def unbind_run(token: Any) -> None:
    try:
        _RUN_CTX.reset(token)
    except (ValueError, LookupError):
        pass


def current_run() -> int:
    return int(_RUN_CTX.get() or 0)


# 验证命令结果缓存：同一次运行内、同一空间、命令相同且之后没有新写入时，
# 直接复用上次成功结果，省一次编译 / 测试的等待
_VERIFY_CACHE: dict[tuple[int, int, str], dict[str, Any]] = {}
# 每个 (运行, 空间) 的写入序号：任何落盘都递增，旧缓存随之失效
_WS_WRITE_SEQ: dict[tuple[int, int], int] = {}
_VERIFY_LOCK = threading.Lock()
_PENDING_CHECKS: dict[int, set[str]] = {}


def pending_checks(run_id):
    with _VERIFY_LOCK:
        return sorted(_PENDING_CHECKS.get(run_id, ()))


def _norm_command(command: str) -> str:
    """命令归一化：``-B`` 只影响字节码缓存，不影响验证结论，比对时忽略。"""
    return " ".join(tok for tok in str(command or "").split() if tok != "-B")


def _bump_write_seq(run_id: int, ws_id: int) -> None:
    with _VERIFY_LOCK:
        key = (int(run_id), int(ws_id))
        _WS_WRITE_SEQ[key] = _WS_WRITE_SEQ.get(key, 0) + 1


def verify_cache_get(run_id: int, ws_id: int, command: str) -> dict[str, Any] | None:
    """查一次成功验证结果；期间有写入则视为过期并丢掉。"""
    if not run_id:
        return None
    key = (int(run_id), int(ws_id), _norm_command(command))
    with _VERIFY_LOCK:
        hit = _VERIFY_CACHE.get(key)
        if not hit:
            return None
        if hit.get("seq") != _WS_WRITE_SEQ.get((int(run_id), int(ws_id)), 0):
            _VERIFY_CACHE.pop(key, None)
            return None
        return {k: v for k, v in hit.items() if k != "seq"}


def verify_cache_put(
    run_id: int, ws_id: int, command: str, result: dict[str, Any]
) -> None:
    if not run_id:
        return
    key = (int(run_id), int(ws_id), _norm_command(command))
    with _VERIFY_LOCK:
        _VERIFY_CACHE[key] = {
            **result, "seq": _WS_WRITE_SEQ.get((int(run_id), int(ws_id)), 0)
        }


def verify_cache_forget(run_id: int) -> None:
    """运行结束时清掉该运行的验证缓存与写入序号，避免进程内存随运行数增长。"""
    rid = int(run_id or 0)
    if not rid:
        return
    with _VERIFY_LOCK:
        _PENDING_CHECKS.pop(rid, None)
        for key in [k for k in _VERIFY_CACHE if k[0] == rid]:
            _VERIFY_CACHE.pop(key, None)
        for key in [k for k in _WS_WRITE_SEQ if k[0] == rid]:
            _WS_WRITE_SEQ.pop(key, None)

DENY_DIRS = frozenset(
    {
        ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
        ".mypy_cache", ".pytest_cache", ".ruff_cache", "site-packages",
    }
)
DENY_NAMES = frozenset(
    {
        ".env", ".env.local", ".env.production", ".env.development",
        "id_rsa", "id_ed25519", "id_dsa", "credentials", "credentials.json",
        ".npmrc", ".pypirc", ".netrc", "secrets.json",
    }
)
DENY_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"})
ALLOW_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})

# 命令白名单：按 argv 前缀匹配，逐段比较
ALLOWED_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("python", "-m", "compileall"),
    ("python3", "-m", "compileall"),
    ("python", "-m", "pytest"),
    ("python3", "-m", "pytest"),
    ("python", "-m", "unittest"),
    ("python3", "-m", "unittest"),
    ("python", "-m", "workbench.docs_selftest"),
    ("python3", "-m", "workbench.docs_selftest"),
    ("python", "-m", "workbench.spaces_selftest"),
    ("python3", "-m", "workbench.spaces_selftest"),
    ("pytest",),
    ("node", "--check"),
    ("npm", "test"),
    ("npm", "run", "build"),
    ("npm", "run", "lint"),
    ("npx", "tsc"),
    ("go", "test"),
    ("go", "build"),
    ("go", "vet"),
    ("cargo", "check"),
    ("cargo", "test"),
    ("gradle", "test"),
)
SHELL_META = (";", "&&", "||", "|", ">", "<", "`", "$(", "&")

# mvn 单独按「安全 goal + 安全 flag」校验：前缀匹配盖不住 -q -o 这类 flag 排列
# install 只写本地 ~/.m2 仓库，公共模块改动后必须先 install 下游才能编译到新代码
_MVN_GOALS = frozenset({"clean", "compile", "test", "package", "verify", "install"})
_MVN_FLAGS = frozenset({
    "-q", "--quiet", "-o", "--offline", "-B", "--batch-mode", "-e", "--errors",
    "-ntp", "-am", "--also-make", "-DskipTests", "-Dmaven.test.skip=true",
})
_MVN_VALUE_FLAGS = frozenset({"-pl", "--projects", "-f", "--file"})
# -Dkey=value 属性：值只认字母数字与 ._/-，挡住注入与任意路径
_MVN_PROP_RE = re.compile(r"^-D[A-Za-z0-9_.]+=[A-Za-z0-9_./-]*$")


def _mvn_allowed(argv: list[str]) -> bool:
    goals = 0
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in _MVN_FLAGS or _MVN_PROP_RE.match(arg):
            i += 1
        elif arg in _MVN_VALUE_FLAGS:
            i += 2
        elif arg in _MVN_GOALS:
            goals += 1
            i += 1
        else:
            return False
    return goals > 0


class CodeWriteError(ValueError):
    pass


def _ts() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]


def _guard(relative: str, ws: int | str | None = None) -> tuple[Path, Path, int, str]:
    """解析路径并做写入侧校验，返回 (绝对路径, 根目录, ws_id, 相对路径)。"""
    root = spaces.space_root(ws)
    ws_id = spaces.space_id(ws)
    path = codebase.safe_path(relative, ws_id)
    if path == root:
        raise CodeWriteError("不能直接写空间根目录，请给出具体文件")
    rel = str(path.relative_to(root)).replace("\\", "/")
    for part in path.relative_to(root).parts:
        if part.lower() in DENY_DIRS:
            raise CodeWriteError(f"目录受保护，不允许写入：{part}/")
    name = path.name.lower()
    if name in DENY_NAMES or (name.startswith(".env.") and name not in ALLOW_ENV_TEMPLATES):
        raise CodeWriteError(f"敏感文件不允许写入：{path.name}")
    if path.suffix.lower() in DENY_SUFFIXES:
        raise CodeWriteError(f"密钥类文件不允许写入：{path.name}")
    return path, root, ws_id, rel


def _backup(path: Path, rel: str, ws_id: int) -> str:
    if not path.exists() or not path.is_file():
        return ""
    target = BACKUP_ROOT / _stamp() / f"ws{ws_id}" / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, target)
    return str(target)


def _record(
    ws_id: int,
    actor: str,
    op: str,
    rel: str,
    backup: str,
    size: int,
    detail: str = "",
    run_id: int | None = None,
    snapshot: str = "",
) -> int:
    """记一条写入账本；顺带把这次改动挂到任务链路上。

    ``run_id`` 为空时取上下文（runner 在 live 执行期间 bind），
    因此工具层不需要改签名就能让每次写入都归到具体运行。
    """
    rid = int(run_id if run_id is not None else current_run() or 0)
    if not rid and str(actor).startswith("run:"):
        # actor 里已经写了来源运行时，不必再显式传参（验证命令走这条）
        try:
            rid = int(str(actor).split(":", 1)[1])
        except ValueError:
            rid = 0
    # 运行所属任务不变。先查编号，避免两个分支同时将 SQLite 读事务升级为写事务。
    tid = 0
    if rid:
        row = connection().execute("SELECT task_id FROM task_runs WHERE id=?", (rid,)).fetchone()
        tid = int(row["task_id"]) if row else 0
    with transaction() as tx:
        cur = tx.execute(
            "INSERT INTO code_writes(ts,ws_id,actor,op,path,backup,bytes,detail,run_id,task_id,"
            "snapshot) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (_ts(), ws_id, actor, op, rel, backup, size, detail[:500], rid, tid,
             snapshot[:MAX_SNAPSHOT] if snapshot else ""),
        )
        write_id = int(cur.lastrowid or 0)
        if op in ("write", "patch", "delete", "move", "mkdir"):
            # 落盘让同一次运行的验证缓存全部失效
            _bump_write_seq(rid, ws_id)
        if rid and write_id and op in ("write", "patch", "delete", "move", "mkdir"):
            is_doc = Path(rel).suffix.lower() in DOC_SUFFIXES and op in ("write", "patch")
            tx.execute(
                "INSERT INTO run_artifacts(run_id,task_id,ws_id,kind,op,path,title,write_id,"
                "score,detail,ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid, tid, ws_id, "doc_out" if is_doc else "change", op, rel, "",
                    write_id, 0.0, detail[:300], _ts(),
                ),
            )
        for hook in WRITE_HOOKS:
            hook(ws_id)
        return write_id


def _newline_of(path: Path) -> str:
    try:
        head = path.read_bytes()[:8192]
    except OSError:
        return "\n"
    return "\r\n" if b"\r\n" in head else "\n"


def write_file(
    relative: str,
    content: str,
    ws: int | str | None = None,
    actor: str = "chat",
    create_dirs: bool = True,
    expected_sha: str = "",
    run_id: int | None = None,
) -> dict[str, Any]:
    """整文件写入（覆盖）。写前备份，保留原文件行尾风格。"""
    path, root, ws_id, rel = _guard(relative, ws)
    if expected_sha and path.is_file():
        import hashlib

        current = hashlib.sha1(path.read_bytes()).hexdigest()
        if not current.startswith(expected_sha):
            raise CodeWriteError(
                f"文件已变化（当前 sha1 {current[:12]}），请重新读取后再写"
            )
    payload = str(content)
    if len(payload.encode("utf-8")) > MAX_WRITE_BYTES:
        raise CodeWriteError(f"内容过大（上限 {MAX_WRITE_BYTES // 1024} KB）")
    if not create_dirs and not path.parent.is_dir():
        raise CodeWriteError(f"目录不存在：{path.parent}")
    newline = _newline_of(path)
    if newline == "\r\n":
        payload = payload.replace("\r\n", "\n").replace("\n", "\r\n")
    backup = _backup(path, rel, ws_id)
    existed = path.is_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.write_bytes(payload.encode("utf-8"))
    except OSError as exc:
        raise CodeWriteError(f"写入失败：{exc}") from exc
    lines = payload.count("\n") + (0 if payload.endswith("\n") else 1)
    write_id = _record(
        ws_id, actor, "write", rel, backup, len(payload.encode("utf-8")),
        f"{'覆盖' if existed else '新建'} {lines} 行", run_id=run_id, snapshot=payload,
    )
    index = codebase.reindex_file(rel, ws_id)
    return {
        "id": write_id,
        "path": rel,
        "root": str(root),
        "created": not existed,
        "bytes": len(payload.encode("utf-8")),
        "lines": lines,
        "backup": backup,
        "chunks": index["chunks"],
        "ws_id": ws_id,
    }


def patch_file(
    relative: str,
    old: str,
    new: str,
    ws: int | str | None = None,
    actor: str = "chat",
    replace_all: bool = False,
    run_id: int | None = None,
) -> dict[str, Any]:
    """精确子串替换。匹配不到或多处匹配都会拒绝，避免改错位置。"""
    path, root, ws_id, rel = _guard(relative, ws)
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在：{rel}")
    if not old:
        raise CodeWriteError("old 不能为空")
    if old == new:
        raise CodeWriteError("old 与 new 相同，没有需要修改的内容")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise CodeWriteError("文件不是 UTF-8 编码，拒绝自动改写") from exc
    hits = text.count(old)
    if hits == 0:
        raise CodeWriteError("没有匹配到 old，请先用 code_read 确认原文（含缩进）")
    if hits > 1 and not replace_all:
        raise CodeWriteError(
            f"old 匹配到 {hits} 处，请补充更长上下文，或设置 replace_all=true"
        )
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    backup = _backup(path, rel, ws_id)
    path.write_bytes(updated.encode("utf-8"))
    write_id = _record(
        ws_id, actor, "patch", rel, backup, len(updated.encode("utf-8")),
        f"替换 {hits if replace_all else 1} 处", run_id=run_id, snapshot=updated,
    )
    index = codebase.reindex_file(rel, ws_id)
    return {
        "id": write_id,
        "path": rel,
        "root": str(root),
        "replacements": hits if replace_all else 1,
        "bytes": len(updated.encode("utf-8")),
        "backup": backup,
        "chunks": index["chunks"],
        "ws_id": ws_id,
    }


def prepare_write(
    relative: str, content: str, ws: int | str | None = None
) -> dict[str, Any]:
    """写入前置：空间校验 + 大小闸门 + 改前备份。实际落盘交给调用方（openharness 工具）。"""
    path, root, ws_id, rel = _guard(relative, ws)
    if len(str(content).encode("utf-8")) > MAX_WRITE_BYTES:
        raise CodeWriteError(f"内容过大（上限 {MAX_WRITE_BYTES // 1024} KB）")
    return {
        "path": path, "root": root, "ws_id": ws_id, "rel": rel,
        "backup": _backup(path, rel, ws_id), "existed": path.is_file(),
    }


def finish_write(
    prep: dict[str, Any], actor: str = "chat", run_id: int | None = None
) -> dict[str, Any]:
    """写入收尾：按磁盘真实内容记账（含快照）+ 同步索引。"""
    path, ws_id, rel = prep["path"], prep["ws_id"], prep["rel"]
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    lines = text.count("\n") + (0 if text.endswith("\n") else 1)
    write_id = _record(
        ws_id, actor, "write", rel, prep["backup"], len(raw),
        f"{'覆盖' if prep['existed'] else '新建'} {lines} 行", run_id=run_id, snapshot=text,
    )
    index = codebase.reindex_file(rel, ws_id)
    return {
        "id": write_id, "path": rel, "root": str(prep["root"]),
        "created": not prep["existed"], "bytes": len(raw), "lines": lines,
        "backup": prep["backup"], "chunks": index["chunks"], "ws_id": ws_id,
    }


def prepare_patch(
    relative: str, old: str, new: str, ws: int | str | None = None, replace_all: bool = False
) -> dict[str, Any]:
    """补丁前置：唯一匹配校验 + 改前备份。实际替换交给调用方（openharness 工具）。"""
    path, root, ws_id, rel = _guard(relative, ws)
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在：{rel}")
    if not old:
        raise CodeWriteError("old 不能为空")
    if old == new:
        raise CodeWriteError("old 与 new 相同，没有需要修改的内容")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise CodeWriteError("文件不是 UTF-8 编码，拒绝自动改写") from exc
    hits = text.count(old)
    if hits == 0:
        raise CodeWriteError("没有匹配到 old，请先用 code_read 确认原文（含缩进）")
    if hits > 1 and not replace_all:
        raise CodeWriteError(
            f"old 匹配到 {hits} 处，请补充更长上下文，或设置 replace_all=true"
        )
    return {
        "path": path, "root": root, "ws_id": ws_id, "rel": rel,
        "backup": _backup(path, rel, ws_id), "hits": hits, "replace_all": replace_all,
    }


def finish_patch(
    prep: dict[str, Any], actor: str = "chat", run_id: int | None = None
) -> dict[str, Any]:
    """补丁收尾：按磁盘真实内容记账（含快照）+ 同步索引。"""
    path, ws_id, rel = prep["path"], prep["ws_id"], prep["rel"]
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    replacements = prep["hits"] if prep["replace_all"] else 1
    write_id = _record(
        ws_id, actor, "patch", rel, prep["backup"], len(raw),
        f"替换 {replacements} 处", run_id=run_id, snapshot=text,
    )
    index = codebase.reindex_file(rel, ws_id)
    return {
        "id": write_id, "path": rel, "root": str(prep["root"]),
        "replacements": replacements, "bytes": len(raw),
        "backup": prep["backup"], "chunks": index["chunks"], "ws_id": ws_id,
    }


_CD_PREFIX_RE = re.compile(r"^cd\s+([^\s&;|<>`$]+)\s*&&\s*(.+)$")


def _normalize_subdir(sub: str) -> str:
    """cd 目标只允许工作区内的相对子目录（不能绝对路径、不能 ..）。"""
    rel = sub.replace("\\", "/").strip().strip("/")
    if not rel:
        raise CodeWriteError("cd 目录不能为空")
    if re.match(r"^[A-Za-z]:", rel) or rel.startswith("/"):
        raise CodeWriteError("cd 只允许工作区内的相对子目录")
    parts = [p for p in rel.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise CodeWriteError("cd 目录不能包含 . 或 ..")
    return "/".join(parts)


def parse_command(command: str) -> tuple[list[str], str]:
    """解析「可选 cd 子目录 + 白名单命令」，返回 (argv, 子目录相对路径)。

    模型常用 ``cd lims && mvn -q -pl lims-job-service -am compile`` 这种写法；
    以前整条命令被 ``&&`` 拒绝、批准了也执行不了。这里只放行紧贴命令开头的
    ``cd <工作区内相对目录> &&``，cd 之后的命令仍逐段过白名单。
    """
    text = (command or "").strip()
    match = _CD_PREFIX_RE.match(text)
    if match:
        subdir = _normalize_subdir(match.group(1))
        return _check_command(match.group(2).strip()), subdir
    return _check_command(text), ""


def check_command(command: str) -> list[str]:
    """白名单校验（供包装层在实际执行前调用），返回 argv。"""
    return parse_command(command)[0]


def record_command(
    ws: int | str | None, detail: str, run_id: int | None = None, actor: str = "chat"
) -> int:
    """命令执行记账（包装层用 openharness 跑完后调这里留痕）。"""
    return _record(spaces.space_id(ws), actor, "run", "", "", 0, detail, run_id=run_id)


def make_dir(
    relative: str, ws: int | str | None = None, actor: str = "chat", run_id: int | None = None
) -> dict[str, Any]:
    path, root, ws_id, rel = _guard(relative, ws)
    if path.is_file():
        raise CodeWriteError(f"同名文件已存在：{rel}")
    existed = path.is_dir()
    path.mkdir(parents=True, exist_ok=True)
    write_id = _record(
        ws_id, actor, "mkdir", rel, "", 0, "目录已存在" if existed else "新建目录", run_id=run_id
    )
    return {"id": write_id, "path": rel, "root": str(root), "existed": existed, "ws_id": ws_id}


def move_path(
    src: str, dst: str, ws: int | str | None = None, actor: str = "chat",
    run_id: int | None = None,
) -> dict[str, Any]:
    source, root, ws_id, rel_src = _guard(src, ws)
    target, _, _, rel_dst = _guard(dst, ws)
    if not source.exists():
        raise FileNotFoundError(f"源路径不存在：{rel_src}")
    if target.exists():
        raise CodeWriteError(f"目标已存在：{rel_dst}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))
    write_id = _record(ws_id, actor, "move", rel_src, "", 0, f"→ {rel_dst}", run_id=run_id)
    if target.is_file():
        codebase.reindex_file(rel_src, ws_id)
        codebase.reindex_file(rel_dst, ws_id)
    else:
        # 目录整移：reindex_file 只按精确路径清记录，旧子树的 chunk 会全部残留、
        # 新目录下的文件也不会被索引（§15.9 已知限制）。走一次增量全量扫——
        # mtime 没变的文件不动，旧路径由过期清理删除；大仓也就几秒的扫盘。
        codebase.index_codebase(ws=ws_id)
    return {
        "id": write_id, "src": rel_src, "dst": rel_dst,
        "root": str(root), "ws_id": ws_id,
    }


def delete_path(
    relative: str,
    ws: int | str | None = None,
    actor: str = "chat",
    recursive: bool = False,
    run_id: int | None = None,
) -> dict[str, Any]:
    """删除文件或空目录。文件先备份，可回滚。"""
    path, root, ws_id, rel = _guard(relative, ws)
    if not path.exists():
        raise FileNotFoundError(f"路径不存在：{rel}")
    if path.is_dir():
        if not recursive and any(path.iterdir()):
            raise CodeWriteError("目录非空，需显式 recursive=true 才能整目录删除")
        backup = ""
        if recursive:
            backup_dir = BACKUP_ROOT / _stamp() / f"ws{ws_id}"
            target = backup_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(path, target)
            backup = str(target)
            shutil.rmtree(path)
        else:
            path.rmdir()
        codebase.reindex_file(rel, ws_id)
        write_id = _record(ws_id, actor, "delete", rel, backup, 0, "目录", run_id=run_id)
        return {"id": write_id, "path": rel, "backup": backup, "kind": "dir", "ws_id": ws_id}

    backup = _backup(path, rel, ws_id)
    size = path.stat().st_size
    path.unlink()
    codebase.reindex_file(rel, ws_id)
    write_id = _record(ws_id, actor, "delete", rel, backup, size, "文件", run_id=run_id)
    return {
        "id": write_id, "path": rel, "backup": backup, "kind": "file",
        "bytes": size, "root": str(root), "ws_id": ws_id,
    }


def prune_backups(days: int = 14, dry_run: bool = True) -> dict[str, Any]:
    """按备份目录_stamp 日期清理超过保留期的快照。默认 dry_run 只列不删。

    保留期内的备份不动：revert 依赖它们回滚近期改动。
    """
    cutoff = datetime.now() - timedelta(days=max(1, days))
    old: list[dict[str, Any]] = []
    if BACKUP_ROOT.exists():
        for d in sorted(BACKUP_ROOT.iterdir()):
            if not d.is_dir():
                continue
            try:
                stamp = datetime.strptime(d.name[:15], "%Y%m%d-%H%M%S")
            except ValueError:
                continue
            if stamp >= cutoff:
                continue
            size = sum(p.stat().st_size for p in d.rglob("*") if p.is_file())
            old.append({"dir": d.name, "bytes": size})
    freed = 0
    if not dry_run:
        for item in old:
            shutil.rmtree(BACKUP_ROOT / item["dir"], ignore_errors=True)
            freed += item["bytes"]
    return {
        "days": days, "dry_run": dry_run, "count": len(old),
        "bytes": sum(i["bytes"] for i in old), "freed": freed, "items": old,
    }


def command_allowed(argv: list[str]) -> bool:
    """白名单判定（执行层与审批风险分析共用，避免两边口径不一致）。"""
    if not argv:
        return False
    for allowed in ALLOWED_COMMANDS:
        if tuple(argv[: len(allowed)]) == allowed:
            return True
    return argv[0] == "mvn" and _mvn_allowed(argv)


def _check_command(command: str) -> list[str]:
    text = (command or "").strip()
    if not text:
        raise CodeWriteError("命令不能为空")
    for meta in SHELL_META:
        if meta in text:
            raise CodeWriteError(f"命令里不允许出现 shell 元字符：{meta}")
    try:
        argv = shlex.split(text)
    except ValueError as exc:
        raise CodeWriteError(f"命令解析失败：{exc}") from exc
    if not argv:
        raise CodeWriteError("命令不能为空")
    if command_allowed(argv):
        return argv
    head = " ".join(argv[:3])
    raise CodeWriteError(
        f"命令不在白名单内：{head}（可用：compileall / pytest / unittest / npm test / "
        "npm run build / npx tsc / go test / cargo check / mvn -q test / mvn clean package 等）"
    )


def _clip(text: str, limit: int = 6000) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n…（省略 {len(text) - limit} 字符）…\n" + text[-half:]


def run_command(
    command: str,
    ws: int | str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    actor: str = "chat",
    run_id: int | None = None,
    fresh: bool = False,
) -> dict[str, Any]:
    """在空间根目录执行白名单命令（无 shell、带超时、输出截断）。

    支持 ``cd <工作区相对子目录> && <白名单命令>``：只在子目录切换工作目录，
    子目录必须真实存在且不越出空间根。
    """
    argv, subdir = parse_command(command)
    root = spaces.space_root(ws)
    ws_id = spaces.space_id(ws)
    cwd = root / subdir if subdir else root
    if subdir and not cwd.is_dir():
        raise CodeWriteError(f"cd 目录不存在：{subdir}")
    display = f"cd {subdir} && {' '.join(argv)}" if subdir else " ".join(argv)
    rid = int(run_id if run_id is not None else current_run() or 0)
    cached = verify_cache_get(rid, ws_id, display) if not fresh else None
    if cached:
        return {**cached, "cached": True}
    if rid:
        with _VERIFY_LOCK:
            _PENDING_CHECKS.setdefault(rid, set()).add(command)
    timeout = max(5, min(int(timeout or DEFAULT_TIMEOUT), 300))
    from workbench import isolation
    try:
        proc = isolation.execute(root, cwd, argv, timeout, rid)
    except (RuntimeError, ValueError) as exc:
        raise CodeWriteError(str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        _record(ws_id, actor, "run", "", "", 0, f"超时：{display}", run_id=run_id)
        raise CodeWriteError(f"命令超时（>{timeout}s）：{display}") from exc
    except FileNotFoundError as exc:
        raise CodeWriteError(f"命令不存在：{argv[0]}") from exc
    ok = proc.returncode == 0
    write_id = _record(
        ws_id, actor, "run", "", "", 0,
        f"{display} → exit {proc.returncode}", run_id=run_id,
    )
    data = {
        "id": write_id,
        "command": display,
        "root": str(root),
        "cwd": str(cwd),
        "returncode": proc.returncode,
        "ok": ok,
        "stdout": _clip(proc.stdout or ""),
        "stderr": _clip(proc.stderr or ""),
        "ws_id": ws_id,
        "cached": False,
    }
    if ok:
        with _VERIFY_LOCK:
            if rid in _PENDING_CHECKS:
                _PENDING_CHECKS[rid].discard(command)
        verify_cache_put(rid, ws_id, display, data)
    return data


def list_writes(limit: int = 20, ws: int | str | None = None) -> list[dict[str, Any]]:
    ws_id = spaces.space_id(ws)
    rows = connection().execute(
        "SELECT * FROM code_writes WHERE ws_id=? ORDER BY id DESC LIMIT ?",
        (ws_id, max(1, min(int(limit), 200))),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["can_revert"] = bool(
            (item["backup"] and Path(item["backup"]).exists())
            or item["op"] in ("write", "mkdir", "move")
        )
        out.append(item)
    return out


def diff(write_id: int, max_lines: int = 600) -> dict[str, Any]:
    """对比某条写入记录的前后内容，返回 unified diff（供链路里「看改了什么」）。"""
    row = connection().execute(
        "SELECT * FROM code_writes WHERE id=?", (int(write_id),)
    ).fetchone()
    if row is None:
        raise CodeWriteError(f"写记录不存在：{write_id}")
    item = dict(row)
    ws_id = int(item["ws_id"])
    rel = item["path"]
    op = item["op"]
    target = codebase.safe_path(rel, ws_id)
    if op == "run":
        return {
            "write_id": int(write_id), "path": rel, "op": op, "kind": "none",
            "before": "", "after": "", "diff": "", "added": 0, "removed": 0,
            "note": "命令执行记录没有文件差异",
        }

    before = ""
    backup = item["backup"] or ""
    if backup and Path(backup).exists() and Path(backup).is_file():
        before = Path(backup).read_text(encoding="utf-8", errors="replace")
    after = ""
    after_source = "current"
    if str(item.get("snapshot") or ""):
        # 有快照就按「当次写入后的内容」比对，后面再改也不影响这次的历史
        after = str(item["snapshot"])
        after_source = "snapshot"
    elif target.is_file():
        after = target.read_text(encoding="utf-8", errors="replace")
        after_source = "current"
    target_hint = ""
    if after_source == "current" and op in ("write", "patch") and target.is_file():
        later = connection().execute(
            "SELECT COUNT(*) AS c FROM code_writes WHERE ws_id=? AND path=? AND id>?",
            (ws_id, rel, int(item["id"])),
        ).fetchone()
        if later and int(later["c"]):
            target_hint = f"该记录没有内容快照，下面是相对当前文件的差异（其后还有 {int(later['c'])} 次改动）"

    binary = "\x00" in before[:4096] or "\x00" in after[:4096]
    if binary:
        return {
            "write_id": int(write_id), "path": rel, "op": op, "kind": "binary",
            "before": "", "after": "", "diff": "", "added": 0, "removed": 0,
            "note": "二进制文件，不展示文本差异",
        }

    if op == "move":
        return {
            "write_id": int(write_id), "path": rel, "op": op, "kind": "move",
            "before": "", "after": "", "diff": "", "added": 0, "removed": 0,
            "note": f"移动到 {item['detail'][2:].strip() if item['detail'].startswith('→ ') else item['detail']}",
        }

    a_label = f"a/{rel}" if before else "/dev/null"
    b_label = f"b/{rel}" if after else "/dev/null"
    lines = list(
        difflib.unified_diff(
            before.splitlines(), after.splitlines(),
            fromfile=a_label, tofile=b_label, lineterm="", n=3,
        )
    )
    added = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
    clipped = lines
    notes: list[str] = []
    if len(lines) > max_lines:
        clipped = lines[:max_lines]
        notes.append(f"差异过长，仅显示前 {max_lines} 行（共 {len(lines)} 行）")
    if target_hint:
        notes.append(target_hint)
    kind = "new" if not before and after else "deleted" if before and not after else "modified"
    return {
        "write_id": int(write_id),
        "path": rel,
        "op": op,
        "kind": kind,
        "before": before[:20000],
        "after": after[:20000],
        "diff": "\n".join(clipped),
        "added": added,
        "removed": removed,
        "note": "；".join(notes),
        "after_source": after_source,
        "backup": backup,
    }


def revert(write_id: int, actor: str = "chat") -> dict[str, Any]:
    """按写记录回滚：覆盖回去 / 恢复被删文件 / 撤销移动。"""
    row = connection().execute(
        "SELECT * FROM code_writes WHERE id=?", (int(write_id),)
    ).fetchone()
    if row is None:
        raise CodeWriteError(f"写记录不存在：{write_id}")
    if row["op"] == "run":
        raise CodeWriteError("命令执行记录无法回滚")
    if row["op"] == "revert":
        raise CodeWriteError("不能回滚一条回滚记录")
    ws_id = int(row["ws_id"])
    root = spaces.space_root(ws_id)
    rel = row["path"]
    backup = row["backup"]
    if row["op"] == "move":
        detail = row["detail"] or ""
        if not detail.startswith("→ "):
            raise CodeWriteError("移动记录缺少目标路径")
        dst = detail[2:].strip()
        src_path = codebase.safe_path(rel, ws_id)
        dst_path = codebase.safe_path(dst, ws_id)
        if not dst_path.exists():
            raise CodeWriteError(f"目标已不存在，无法撤销移动：{dst}")
        if src_path.exists():
            raise CodeWriteError(f"原位置已有文件，无法撤销移动：{rel}")
        src_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dst_path), str(src_path))
        codebase.reindex_file(rel, ws_id)
        codebase.reindex_file(dst, ws_id)
        _record(ws_id, actor, "revert", rel, "", 0, f"undo move #{write_id}")
        return {"reverted": write_id, "path": rel, "dst": dst, "action": "move_back"}

    target = codebase.safe_path(rel, ws_id)
    if backup and Path(backup).exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup, target)
        action = "restored"
    elif row["op"] == "write":
        # 新建文件没有备份：回滚就是删掉它
        if target.exists():
            target.unlink()
        action = "removed_new_file"
    elif row["op"] == "mkdir":
        if target.is_dir() and not any(target.iterdir()):
            target.rmdir()
        action = "removed_dir"
    else:
        raise CodeWriteError("该记录没有可用备份，无法回滚")
    codebase.reindex_file(rel, ws_id)
    _record(ws_id, actor, "revert", rel, backup, 0, f"undo #{write_id}")
    return {"reverted": write_id, "path": rel, "action": action, "root": str(root)}
