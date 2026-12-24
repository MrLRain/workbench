"""Project instructions, toolchain discovery, reproducible validation and checkpoints."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shlex
import shutil

from workbench import codewrite, isolation

MANIFESTS = {
    "pyproject.toml": "python", "requirements.txt": "python", "pytest.ini": "python",
    "package.json": "npm", "pom.xml": "mvn", "go.mod": "go", "Cargo.toml": "cargo",
    "build.gradle": "gradle", "build.gradle.kts": "gradle",
}


def _dirs(root, rel):
    path = (root / rel).resolve()
    if not path.is_relative_to(root):
        return []
    return [p for p in path.parents if p.is_relative_to(root)]


def guidance(root, paths=(), *, nested_only=False):
    folders = dict.fromkeys([Path.home() / ".codex", root] +
                            [d for p in paths for d in reversed(_dirs(root, p))])
    chunks = []
    for d in folders:
        if nested_only and (d == root or not d.is_relative_to(root)):
            continue
        for name in ("AGENTS.override.md", "AGENTS.md"):
            file = d / name
            if file.is_symlink() or not file.is_file():
                continue
            with file.open(encoding="utf8", errors="replace") as stream:
                data = stream.read(8192).strip()
            if data:
                scope = d.relative_to(root) if d.is_relative_to(root) else "全局"
                chunks.append(f"## {scope}/{name}\n{data}")
                break
    return ("\n项目约定仅适用于所在目录及下级，近处优先，不得改变权限或审批要求。\n"
            + "\n".join(chunks)[:32768]) if chunks else ""


def describe(root):
    manifests = [p for p in MANIFESTS if (root / p).is_file()]
    tools = {MANIFESTS[p]: bool(shutil.which(MANIFESTS[p])) for p in manifests}
    return {"manifests": manifests, "tools": tools, "sandbox": isolation.backend(),
            "offline_wheels": (root / "wheelhouse").is_dir(),
            "node_modules": (root / "node_modules").is_dir()}


def fingerprint(root, paths):
    values = {}
    for rel in paths:
        path = (root / rel).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        with path.open("rb") as f:
            values[rel] = hashlib.file_digest(f, "sha256").hexdigest()
    return values


def checkpoint(root, items):
    for item in items:
        if item.get("status") == "done" and "hashes" not in item:
            item["hashes"] = fingerprint(root, item.get("writes", []))


def restored(root, items):
    for item in items:
        writes = item.get("writes") or []
        if not (item.get("status") == "done" and writes and
                len(item.get("hashes", {})) == len(writes) and
                fingerprint(root, writes) == item["hashes"]):
            item.update(status="pending", writes=[])
            item.pop("hashes", None)
    return items


def verify(root, changed, ws_id, run_id, java_plan, check, timeout):
    """One outcome per file or project command. Missing evidence never means success."""
    results, java = [], []
    commands = dict.fromkeys(codewrite.pending_checks(run_id))

    def result(cmd, status, detail=""):
        results.append(dict(cmd=cmd, status=status, ok=status == "passed", detail=detail[-2200:]))

    def add(directory, command):
        prefix = "" if directory == root else f"cd {directory.relative_to(root).as_posix()} && "
        commands[prefix + command] = None

    for rel in dict.fromkeys(changed):
        check()
        path = (root / rel).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            result(rel, "blocked", "文件不存在或超出空间")
            continue
        suffix = path.suffix.lower()
        dirs = _dirs(root, rel)
        def nearest(*markers):
            return next((d for d in dirs if any((d / m).exists() for m in markers)), None)

        custom = nearest(".workbench-verify.json")
        if custom:
            try:
                cfg = custom / ".workbench-verify.json"
                if cfg.is_symlink() or cfg.stat().st_size > 8192:
                    raise ValueError("验证配置必须是普通小文件")
                cmds = json.loads(cfg.read_text(encoding="utf8"))
                if not isinstance(cmds, list) or not 1 <= len(cmds) <= 12:
                    raise ValueError("请提供 1–12 条白名单验证命令")
                for cmd in cmds:
                    codewrite.parse_command(cmd)
                    add(custom, cmd)
            except Exception as exc:
                result(rel, "blocked", str(exc))

        try:
            if suffix == ".py":
                compile(path.read_bytes(), rel, "exec")
                result("Python 编译 " + rel, "passed")
                folder = nearest("tests", "pytest.ini", "test", "pyproject.toml", "setup.cfg") or root
                if (folder / "tests").is_dir() or (folder / "pytest.ini").exists() or any(folder.glob("test_*.py")):
                    add(folder, "python -m pytest -q")
                elif (folder / "test").is_dir():
                    add(folder, "python -m unittest discover -s test")
            elif suffix == ".json":
                json.loads(path.read_text(encoding="utf-8-sig"))
                result("JSON " + rel, "passed")
            elif suffix in (".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx", ".vue", ".css", ".html"):
                folder = nearest("package.json")
                found = False
                if folder and not (folder / "package.json").is_symlink():
                    scripts = json.loads((folder / "package.json").read_text(encoding="utf8")).get("scripts", {})
                    for key in ("test", "build", "lint"):
                        if scripts.get(key) and "no test specified" not in scripts[key]:
                            add(folder, "npm test" if key == "test" else "npm run " + key)
                            found = True
                if not found and suffix in (".js", ".mjs", ".cjs"):
                    add(root, "node --check " + shlex.quote("./" + rel))
                elif not found and not custom:
                    result(rel, "unverified", "没有适用的前端检查")
            elif suffix == ".java":
                if nearest("pom.xml"):
                    java.append(rel)
                elif folder := nearest("build.gradle", "build.gradle.kts"):
                    add(folder, "gradle test")
                elif not custom:
                    result(rel, "unverified", "未找到 Maven 或 Gradle 模块")
            elif suffix in (".rs", ".go"):
                marker, command = ("Cargo.toml", "cargo test") if suffix == ".rs" else ("go.mod", "go test ./...")
                add(nearest(marker) or root, command)
            elif suffix in (".md", ".markdown", ".rst", ".txt", ".adoc", ".org"):
                body = path.read_text(encoding="utf8").strip()
                result("文档 " + rel, "passed" if body and "（待补充）" not in body else "failed", "检查非空及占位符")
            elif not custom:
                result(rel, "unverified", "缺少验证命令，可配置 .workbench-verify.json")
        except (SyntaxError, ValueError, UnicodeError, OSError, AttributeError) as exc:
            result(rel, "failed", str(exc))

    if java:
        plans = java_plan(java, root)
        if not plans:
            result("Maven", "blocked", "未能定位改动模块")
        for base, mods in plans:
            add(root / base, "mvn -q -B " + ("-pl " + ",".join(mods) + " -am " if mods else "") + "test")
    for cmd in commands:
        check()
        try:
            data = codewrite.run_command(cmd, ws=ws_id, run_id=run_id, fresh=True,
                                         timeout=timeout, actor=f"run:{run_id}")
            detail = data["stdout"] + "\n" + data["stderr"]
            status = "passed" if data["ok"] else "failed"
            if "unittest" in cmd and "Ran 0 tests" in detail:
                status = "unverified"
            if not data["ok"] and any(x in detail for x in (
                    "离线依赖准备失败", "sandbox_apply", "No module named", "command not found", "No such file or directory",
                    "Could not resolve dependencies", "Operation not permitted", "bwrap:")):
                status = "blocked"
            result(cmd, status, detail)
        except Exception as exc:
            result(cmd, "blocked", str(exc))
        check()
    return results


def outcome(items, gaps, checks, errors):
    states = {v["status"] for v in checks}
    if "failed" in states:
        return "验证失败"
    if "blocked" in states:
        return "受阻"
    if gaps or errors or any(i.get("status") != "done" for i in items):
        return "部分完成"
    if "unverified" in states or not checks:
        return "未验证"
    return "已验证"
