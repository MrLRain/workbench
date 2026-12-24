"""User-driven Git actions for a registered project. Only managed branches can be published."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
from uuid import uuid4

from workbench import db, project, spaces
from workbench.config import DATA_DIR

_lock = threading.Lock()


def _call(root, args, allowed=(0,)):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1", GIT_LITERAL_PATHSPECS="1")
    try:
        p = subprocess.run(args, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf8", errors="replace", timeout=90)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"无法运行 {args[0]}，请检查安装及网络") from exc
    if p.returncode not in allowed:
        raise ValueError((p.stderr or p.stdout or "Git 操作失败")[:1200])
    return p.stdout.rstrip("\n")


def git(root, *args, allowed=(0,)):
    return _call(root, ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                        "-c", "core.quotePath=false", *args], allowed)


def _repo(root):
    if not (root / ".git").exists() or Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("请选择包含 .git 且已有提交的仓库根目录")


def _meta(ws_id):
    return json.loads(db.kv_get(f"git-worktree:{ws_id}", "{}"))


def create(ws_id, task_id, *, expected=None):
    root = spaces.space_root(ws_id)
    _repo(root)
    name = f"wb-{task_id}-{uuid4().hex[:8]}"
    target = DATA_DIR / "worktrees" / name
    if target.is_relative_to(root):
        target = root.parent / ".workbench-worktrees" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    branch = "workbench/" + name
    info = {"source": ws_id, "root": str(root), "branch": branch, "path": str(target),
            "base": git(root, "rev-parse", "HEAD"), "parent": git(root, "branch", "--show-current")}
    if expected and expected != info["base"]:
        raise ValueError("确认后 HEAD 已变化，未创建分支")
    git(root, "worktree", "add", "-b", branch, str(target), info["base"])
    space = spaces.create_space(name, target, note=f"任务 #{task_id} · {branch}", activate=False)
    db.kv_set(f"git-worktree:{space['id']}", json.dumps(info))
    return space["id"]


def _changes(root):
    files = git(root, "diff", "--no-ext-diff", "--name-only", "--no-renames", "-z", "HEAD")
    files += git(root, "ls-files", "--others", "--exclude-standard", "-z")
    return set(files.split("\0")) - {""}


def review(run):
    root = spaces.space_root(run["ws_id"])
    env = project.describe(root)
    if not (root / ".git").exists():
        return {"project": env, "git": False}
    _repo(root)
    info = _meta(run["ws_id"])
    branch = git(root, "branch", "--show-current")
    head = git(root, "rev-parse", "HEAD")
    base = info.get("base", "HEAD")
    diff = git(root, "diff", "--no-ext-diff", "--no-textconv", base, "--")
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    verified = json.loads(db.kv_get(f"verified:{run['id']}", "{}"))
    for rel in untracked:
        if rel in verified and (root / rel).is_file() and not (root / rel).is_symlink():
            diff += "\n" + git(root, "diff", "--no-index", "--no-ext-diff", "--no-textconv",
                               "--", "/dev/null", rel, allowed=(0, 1))
    from workbench.runner import _redact
    return {"git": True, "project": env, "branch": branch, "head": head, "parent": info.get("parent", ""),
            "status": git(root, "status", "--short")[:10000], "diff": _redact(diff[:100000]),
            "truncated": len(diff) > 100000, "managed": bool(info), "gh": bool(shutil.which("gh")),
            "verified": bool(verified), "committed": bool(info and info.get("commit") == head)}


def integrate(run_id, ws_id, title):
    info = _meta(ws_id)
    run = dict(id=run_id, ws_id=ws_id, title=title, status="running", mode="live")
    commit = action(run, "commit", info["base"], automatic=True)
    return action(run, "merge", commit, automatic=True)


def action(run, op, expected, number=0, *, automatic=False):
    from workbench.runner import _space_lock
    root = spaces.space_root(run["ws_id"])
    with _lock, _space_lock(root):
        _repo(root)
        if op == "pr-diff" and number > 0:
            return _call(root, ["gh", "pr", "diff", str(number)])[:100000]
        info = _meta(run["ws_id"])
        if not info or info["path"] != str(root) or info["branch"] != git(root, "branch", "--show-current"):
            raise ValueError("只允许操作本工作台创建的独立分支")
        ready = run["status"] == "done" or (run.get("error") == "自动合并受阻" and run["status"] == "failed")
        if run["mode"] != "live" or not (ready or (automatic and run["status"] == "running")):
            raise ValueError("仅允许提交通过验证的实际运行")
        head = git(root, "rev-parse", "HEAD")
        hashes = json.loads(db.kv_get(f"verified:{run['id']}", "{}"))
        if head != expected or not hashes or project.fingerprint(root, hashes) != hashes:
            raise ValueError("分支或已验证文件已变化，请重新验证")
        if op == "commit":
            changed = _changes(root)
            if head != info["base"] or not changed or not changed.issubset(hashes):
                raise ValueError("存在未验证文件、分支已移动或没有变更")
            if git(root, "diff", "--cached", "--name-only"):
                raise ValueError("已有暂存的变更，请先人工处理")
            paths = sorted(changed)
            git(root, "diff", "--check", "HEAD")
            git(root, "add", "--", *paths)
            git(root, "diff", "--cached", "--check")
            git(root, "commit", "-m", run["title"], "--", *paths)
            info["commit"] = git(root, "rev-parse", "HEAD")
            info["run"] = run["id"]
            db.kv_set(f"git-worktree:{run['ws_id']}", json.dumps(info))
            return info["commit"]
        if head != info.get("commit") or info.get("run") != run["id"] or _changes(root):
            raise ValueError("请先提交本次运行，确认工作区干净")
        if op == "merge":
            source = spaces.space_root(info["source"])
            if str(source) != info["root"] or not info["parent"]:
                raise ValueError("原仓库路径或基线分支无效")
            if source == root:
                raise ValueError("原仓库与工作区不能相同")
            with _space_lock(source):
                if git(source, "branch", "--show-current") != info["parent"] or _changes(source):
                    raise ValueError("原分支已切换或有未提交改动，停止合并")
                if automatic and git(source, "rev-parse", "HEAD") != info["base"]:
                    raise ValueError("基线发生变化，请审查差异后手动合并")
                git(source, "merge-tree", "--write-tree", "HEAD", head)
                return git(source, "merge", "--ff-only" if automatic else "--no-edit", head)
        if op == "publish" and info["parent"]:
            if not shutil.which("gh"):
                raise ValueError("需要安装并登录 GitHub CLI")
            git(root, "push", "origin", f"{head}:refs/heads/{info['branch']}")
            return _call(root, ["gh", "pr", "create", "--base", info["parent"], "--head", info["branch"],
                                "--title", run["title"], "--body", f"Workbench #{run['id']} · 已通过本地检查"])
        raise ValueError("无效的 Git 操作或基线分支")
