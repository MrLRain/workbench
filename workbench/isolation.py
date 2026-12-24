"""Run project commands in disposable copies. Never fall back to a host shell."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

_jobs: dict[int, set] = {}
_lock = threading.Lock()
_cancelled: set[int] = set()


def backend():
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists():
        return "sandbox-exec"
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        return "bwrap"
    return ""


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def cancel(run_id):
    with _lock:
        _cancelled.add(run_id)
        for proc in _jobs.get(run_id, ()):
            _kill(proc)


def finish(run_id):
    with _lock:
        _cancelled.discard(run_id)


def _isolate(work, cwd, argv):
    system = ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt/homebrew",
              "/Library/Frameworks", "/Library/Developer", "/Library/Java", "/System",
              "/Applications/Xcode.app", "/private/etc", "/private/var/db/timezone"]
    if not getattr(sys, "frozen", False):
        system.extend(str(Path(p).resolve()) for p in (sys.prefix, sys.base_prefix))
    if backend() == "sandbox-exec":
        reads = " ".join(f"(subpath {json.dumps(p)})" for p in system)
        profile = f"""(version 1)
(deny default)
(allow process-fork process-exec sysctl-read mach-lookup file-read-metadata file-map-executable)
(allow file-read* (literal "/") {reads} (subpath "/dev") (subpath "/etc"))
(allow file-read* file-write* (subpath {json.dumps(str(work))}))
(allow file-write* (literal "/dev/null"))
(allow signal (target same-sandbox))"""
        return ["/usr/bin/sandbox-exec", "-p", profile, *argv]
    if backend() == "bwrap":
        args = [shutil.which("bwrap"), "--unshare-all", "--die-with-parent",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        for path in system + ["/etc/alternatives", "/etc/ssl", "/etc/ld.so.cache"]:
            if Path(path).exists():
                args.extend(["--ro-bind", path, path])
        return [*args, "--bind", str(work), str(work), "--chdir", str(cwd), "--", *argv]
    raise RuntimeError("没有可用沙箱。macOS 需要 sandbox-exec，Linux 需要 bubblewrap")


def _ignore(folder, names):
    from workbench.config import DATA_DIR
    from workbench.codewrite import DENY_NAMES, DENY_SUFFIXES
    return [n for n in names if n.lower() in DENY_NAMES or n.lower().startswith((".env", ".venv"))
            or Path(n).suffix.lower() in DENY_SUFFIXES
            or n in {".git", ".hg", ".ssh", ".aws", ".venv", ".mcp.json", "__pycache__"}
            or Path(folder, n) == DATA_DIR or n.startswith("wb-isolated-")]


def execute(root, cwd, argv, timeout, run_id=0):
    """Only the temporary project is writable. No secrets from the parent environment."""
    root, cwd = root.resolve(), cwd.resolve()
    rel = cwd.relative_to(root)
    if not backend():
        raise RuntimeError("此系统没有可用的命令沙箱，已拒绝执行")
    if not argv or not argv[0] or any("\0" in a for a in argv):
        raise ValueError("无效命令")
    with tempfile.TemporaryDirectory(prefix="wb-isolated-") as tmp:
        work = Path(tmp).resolve()
        project = work / "project"
        shutil.copytree(root, project, symlinks=True, ignore=_ignore)
        # Symlinks are copied as links, never traversed by the host copier.
        wd = project / rel
        if not wd.resolve().is_relative_to(project):
            raise ValueError("命令目录越界")
        env = {"HOME": str(work), "TMPDIR": str(work), "LANG": "en_US.UTF-8",
               "PATH": os.defpath + ":/usr/local/bin:/opt/homebrew/bin",
               "PYTHONIOENCODING": "utf-8", "CI": "true", "PIP_NO_INDEX": "1",
               "npm_config_offline": "true", "GOPROXY": "off", "CARGO_NET_OFFLINE": "true"}
        if not getattr(sys, "frozen", False):
            env["PATH"] = str(Path(sys.executable).parent) + ":" + env["PATH"]
        if argv[0] == "python" and not shutil.which("python", path=env["PATH"]):
            argv = ["python3", *argv[1:]]
        deadline = time.monotonic() + max(1, min(timeout, 300))
        # Project-local wheel archives support offline, disposable dependency installation.
        if argv[0] in ("python", "python3", "pytest") and (wd / "wheelhouse").is_dir() and (wd / "requirements.txt").is_file():
            vendor = work / "vendor"
            prep = ["python3", "-m", "pip", "install", "--no-index", "--find-links=wheelhouse",
                    "--only-binary=:all:", "--target", str(vendor), "-r", "requirements.txt"]
            prepared = _launch(work, wd, env, prep, deadline, run_id)
            if prepared.returncode:
                prepared.stderr = "离线依赖准备失败\n" + prepared.stderr
                return prepared
            env["PYTHONPATH"] = str(vendor)
        return _launch(work, wd, env, argv, deadline, run_id)


def _launch(work, wd, env, argv, deadline, run_id):
    cmd = _isolate(work, wd, argv)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        with _lock:
            if run_id in _cancelled:
                raise RuntimeError("运行已停止")
            proc = subprocess.Popen(cmd, cwd=wd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=err, start_new_session=True)
            _jobs.setdefault(run_id, set()).add(proc)
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            with _lock:
                _kill(proc)
                _jobs[run_id].discard(proc)
                if not _jobs[run_id]:
                    del _jobs[run_id]
            proc.wait()

        def tail(stream):
            stream.seek(max(0, stream.tell() - 12000))
            return stream.read().decode("utf-8", "replace")

        return subprocess.CompletedProcess(argv, proc.returncode, tail(out), tail(err))
