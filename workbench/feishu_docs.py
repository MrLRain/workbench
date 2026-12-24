"""飞书云文档：把工作台的内容作为真正的在线文档写进飞书云空间。

通道（飞书开放平台，自建应用）：
    app_id + app_secret
      → tenant_access_token（缓存到过期前 5 分钟）
      → POST medias/upload_all 上传 Markdown 素材（parent_type=ccm_import_open）
      → POST import_tasks 创建导入任务（type=docx）
      → GET import_tasks/{ticket} 轮询 → 拿到文档 URL / token

与 imgateway.py 的区别：那边是「群机器人 + 事件回调」做即时消息收发；
这里是「开放平台应用 + 云空间」做正式文档归档，凭证与权限都不同，互不复用。

凭证存本地 app_settings（跟模型 Key 一个口径），只回掩码、不进日志、只发 HTTPS。
内容全部来自工作台已有函数（周报草稿 / 任务导出 / 工作树 / 文档空间），不重新造数据。

安全边界：
- token / secret 永不出现在 API 响应与日志；配置接口只回掩码。
- 上传的文件名、标题都做清洗；单文档大小有上限。
- 任一环节失败抛出可读异常，由 API 层转成 4xx/5xx，不影响工作台主流程。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

from workbench.models import get_setting, set_setting

BASE = "https://open.feishu.cn"
PREFIX = "feishu.doc."
TOKEN_URL = "/open-apis/auth/v3/tenant_access_token/internal"
UPLOAD_URL = "/open-apis/drive/v1/medias/upload_all"
IMPORT_URL = "/open-apis/drive/v1/import_tasks"
MAX_BYTES = 20 * 1024 * 1024   # Markdown 导入上限 20MB，这里再收紧一点
REQUEST_TIMEOUT = 30

# 可注入的 HTTP 层：签名 (method, url, headers, body, raw_bytes) -> dict
# 默认 _http；测试时替换即可零网络验证整条链路。
_transport: Callable[[str, str, dict[str, str], dict[str, Any] | None, bytes | None], dict[str, Any]] | None = None
_token_cache: dict[str, Any] = {"token": "", "expire_at": 0.0}

# 推送历史（持久化到 app_settings，重启不丢；只记元数据不记 token）
_history: list[dict[str, Any]] = []
_history_loaded = False
MAX_HISTORY = 50

HISTORY_KEY = PREFIX + "history"
AUTO_KEY = PREFIX + "auto"
AUTO_KINDS_KEY = PREFIX + "auto_kinds"
AUTO_INTERVAL_KEY = PREFIX + "auto_interval_min"
AUTO_STATE_KEY = PREFIX + "auto_state"
DEFAULT_AUTO_KINDS = ("weekly", "tasks", "tree")
DEFAULT_INTERVAL_MIN = 30
# 同类内容自动写入的最小间隔（秒），避免事件密集时刷出一堆文档
_AUTO_GAP = {"weekly": 60, "tasks": 60, "tree": 0, "docs": 30}


def set_transport(fn: Callable[..., dict[str, Any]] | None) -> None:
    """注入测试用传输层；传 None 恢复默认 HTTPS。"""
    global _transport
    _transport = fn


# ---------------------------------------------------------------------------
# 配置：只写本地库，只回掩码
# ---------------------------------------------------------------------------

def _mask(value: str) -> str:
    v = str(value or "")
    return (v[:6] + "***" + v[-4:]) if len(v) > 12 else ("***" if v else "")


def get_config() -> dict[str, Any]:
    return {
        "app_id": get_setting(PREFIX + "app_id", ""),
        "app_secret": get_setting(PREFIX + "app_secret", ""),
        "folder_token": get_setting(PREFIX + "folder_token", ""),
        "configured": bool(
            get_setting(PREFIX + "app_id", "") and get_setting(PREFIX + "app_secret", "")
        ),
    }


def parse_folder_token(text: str) -> str:
    """从云盘文件夹链接 / 查询参数 / 裸 token 里提取 folder_token。"""
    s = str(text or "").strip()
    if not s:
        return ""
    m = re.search(r"/folder/([A-Za-z0-9]+)", s)
    if m:
        return m.group(1)
    m = re.search(r"[?&]folder_token=([A-Za-z0-9]+)", s)
    if m:
        return m.group(1)
    # 裸 token：只保留合法字符
    return re.sub(r"[^A-Za-z0-9]", "", s)[:80]


def set_config(payload: dict[str, Any]) -> dict[str, Any]:
    for key in ("app_id", "app_secret", "folder_token"):
        if key in payload:
            val = str(payload[key] or "").strip()
            if key == "folder_token":
                val = parse_folder_token(val)
            elif not val:
                # 凭证留空表示不改动，避免误清空已保存的 App ID / Secret
                continue
            set_setting(PREFIX + key, val)
    # 凭证变了，token 缓存作废
    _token_cache.update({"token": "", "expire_at": 0.0})
    return status()


def check_folder(folder_token: str = "") -> dict[str, Any]:
    """检查目标文件夹：能否被应用访问、名字是什么。"""
    cfg = get_config()
    token = parse_folder_token(folder_token) or cfg["folder_token"]
    if not token:
        return {"ok": False, "error": "未填写文件夹链接或 token"}
    if not cfg["configured"]:
        return {"ok": False, "error": "请先保存 App ID / App Secret"}
    try:
        tk = tenant_token()
        # 列目录验证读写可达
        listing = _call("GET", "/open-apis/drive/v1/files?folder_token=" + urllib.parse.quote(token) + "&page_size=1", token=tk)
        files = (listing.get("data") or {}).get("files") or []
        title = ""
        try:
            meta = _call("POST", "/open-apis/drive/v1/metas/batch_query",
                         {"request_docs": [{"doc_token": token, "doc_type": "folder"}], "with_url": False}, token=tk)
            metas = (meta.get("data") or {}).get("metas") or []
            if metas:
                title = str(metas[0].get("title") or "")
        except Exception:
            pass
        return {"ok": True, "folder_token": token, "title": title, "sample_files": len(files)}
    except Exception as exc:
        return {"ok": False, "folder_token": token, "error": str(exc)}


def migrate_history_to_folder(folder_token: str = "") -> dict[str, Any]:
    """把历史已写入的文档移动到指定文件夹（应用需对该文件夹有编辑权限）。"""
    cfg = get_config()
    target = parse_folder_token(folder_token) or cfg["folder_token"]
    if not target:
        return {"ok": False, "error": "未配置目标文件夹"}
    tk = tenant_token()
    moved, failed = 0, []
    for rec in _load_history():
        doc_id = str(rec.get("document_id") or "")
        if not doc_id:
            continue
        try:
            _call("POST", f"/open-apis/drive/v1/files/{doc_id}/move",
                  {"type": "docx", "folder_token": target}, token=tk)
            rec["folder_token"] = target
            moved += 1
        except Exception as exc:
            failed.append({"title": rec.get("title", ""), "error": str(exc)[:120]})
    if moved:
        _save_history()
    return {"ok": not failed, "moved": moved, "failed": failed}


def _load_history() -> list[dict[str, Any]]:
    global _history, _history_loaded
    if not _history_loaded:
        try:
            raw = get_setting(HISTORY_KEY, "")
            data = json.loads(raw) if raw else []
            _history = data if isinstance(data, list) else []
        except Exception:
            _history = []
        _history_loaded = True
    return _history


def _save_history() -> None:
    try:
        set_setting(HISTORY_KEY, json.dumps(_history[:MAX_HISTORY], ensure_ascii=False))
    except Exception:
        pass


def _append_history(record: dict[str, Any]) -> None:
    _load_history()
    _history.insert(0, record)
    del _history[MAX_HISTORY:]
    _save_history()


def _load_state() -> dict[str, Any]:
    try:
        raw = get_setting(AUTO_STATE_KEY, "")
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict[str, Any]) -> None:
    try:
        set_setting(AUTO_STATE_KEY, json.dumps(state, ensure_ascii=False))
    except Exception:
        pass


def auto_config() -> dict[str, Any]:
    """自动写入设置。未显式关闭时默认开启（配置好凭证即可自动归档）。"""
    raw_enabled = get_setting(AUTO_KEY, "")
    enabled = (raw_enabled or "1").strip() not in ("0", "false", "off", "no")
    raw_kinds = get_setting(AUTO_KINDS_KEY, "")
    if raw_kinds.strip():
        kinds = [k.strip() for k in raw_kinds.split(",") if k.strip() in KINDS]
    else:
        kinds = list(DEFAULT_AUTO_KINDS)
    try:
        interval = int(get_setting(AUTO_INTERVAL_KEY, str(DEFAULT_INTERVAL_MIN)) or DEFAULT_INTERVAL_MIN)
    except ValueError:
        interval = DEFAULT_INTERVAL_MIN
    return {"enabled": enabled, "kinds": kinds, "interval_min": max(1, min(interval, 24 * 60))}


def set_auto(payload: dict[str, Any]) -> dict[str, Any]:
    if "enabled" in payload:
        set_setting(AUTO_KEY, "1" if payload["enabled"] else "0")
    if "kinds" in payload:
        raw = payload["kinds"]
        if isinstance(raw, str):
            raw = [k.strip() for k in raw.split(",")]
        kinds = [k for k in (raw or []) if k in KINDS]
        set_setting(AUTO_KINDS_KEY, ",".join(dict.fromkeys(kinds)))
    if "interval_min" in payload and payload["interval_min"] is not None:
        try:
            mins = int(payload["interval_min"])
        except (TypeError, ValueError):
            mins = DEFAULT_INTERVAL_MIN
        set_setting(AUTO_INTERVAL_KEY, str(max(1, min(mins, 24 * 60))))
    # 反向同步自动化页的系统行：间隔 / 启停两处视图永远一致（单向直写，不回调）
    try:
        from workbench import automations

        ac = auto_config()
        automations.sync_system_schedule("feishu_docs_auto", ac["interval_min"], ac["enabled"])
    except Exception:
        pass  # 同步失败不影响本配置写入
    return status()


def auto_enabled() -> bool:
    cfg = get_config()
    ac = auto_config()
    return bool(cfg["configured"] and ac["enabled"] and ac["kinds"])


def status() -> dict[str, Any]:
    cfg = get_config()
    ac = auto_config()
    st = _load_state()
    return {
        "configured": cfg["configured"],
        "app_id_masked": _mask(cfg["app_id"]),
        "app_secret_masked": _mask(cfg["app_secret"]),
        "folder_token": cfg["folder_token"],  # 文件夹 token 非密钥，给回便于复用
        "history": list(_load_history()[:10]),
        "auto": {
            "enabled": ac["enabled"],
            "kinds": ac["kinds"],
            "interval_min": ac["interval_min"],
            "last_tick": st.get("last_tick_iso", ""),
            "last_error": st.get("last_error", ""),
            "last_error_at": st.get("last_error_at", ""),
            "last_push": st.get("last_push_iso", {}),
            "pushed_count": len(st.get("pushed") or {}),
        },
    }


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

def _raise_if_error(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("code") not in (0, None):
        detail = ""
        violations = ((result.get("error") or {}).get("field_violations") or [])
        if violations:
            detail = "；" + "；".join(
                f"{v.get('field')}: {v.get('description')}" for v in violations if isinstance(v, dict)
            )
        raise RuntimeError(f"飞书返回错误 {result.get('code')}: {result.get('msg', '')}{detail}")
    return result


def _http(
    method: str, url: str, headers: dict[str, str],
    body: dict[str, Any] | None, raw: bytes | None,
) -> dict[str, Any]:
    if not url.startswith("https://"):
        raise ValueError("飞书接口只允许 HTTPS")
    data = raw
    hdr = dict(headers)
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdr.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
    result = json.loads(text or "{}")
    return _raise_if_error(result)


def _call(
    method: str, path: str, body: dict[str, Any] | None = None,
    *, token: str = "", headers: dict[str, str] | None = None, raw: bytes | None = None,
) -> dict[str, Any]:
    fn = _transport or _http
    hdr = dict(headers or {})
    if token:
        hdr["Authorization"] = f"Bearer {token}"
    return _raise_if_error(fn(method, BASE + path, hdr, body, raw))


def tenant_token(force: bool = False) -> str:
    """拿 tenant_access_token，缓存到过期前 5 分钟。"""
    now = time.monotonic()
    if not force and _token_cache["token"] and now < _token_cache["expire_at"]:
        return _token_cache["token"]
    cfg = get_config()
    if not cfg["configured"]:
        raise RuntimeError("尚未配置飞书 App ID / App Secret")
    result = _call("POST", TOKEN_URL, {
        "app_id": cfg["app_id"], "app_secret": cfg["app_secret"],
    })
    token = str(result.get("tenant_access_token") or "")
    if not token:
        raise RuntimeError("飞书未返回 tenant_access_token")
    ttl = int(result.get("expire") or 7200)
    _token_cache.update({"token": token, "expire_at": now + max(60, ttl - 300)})
    return token


# ---------------------------------------------------------------------------
# 内容组装：四类工作台内容 → Markdown 文本
# ---------------------------------------------------------------------------

KINDS = {
    "weekly": "周报 / 汇总",
    "tasks": "任务清单 / 需求",
    "tree": "工作树 / 执行记录",
    "docs": "文档空间",
}


def _safe_name(text: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "-", str(text or "")).strip(" -")
    return (s or "document")[:80]


def build_content(kind: str, *, day: str = "", days: int | None = None,
                  status: str = "all", doc: str = "", run_id: int = 0) -> dict[str, Any]:
    """返回 {title, markdown, filename}。内容全部取工作台现成函数。"""
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"未知内容类型：{kind}（可选 {', '.join(KINDS)}）")
    stamp = time.strftime("%Y%m%d-%H%M")

    if kind == "weekly":
        from workbench import repo
        data = repo.weekly(day)
        title = f"工作台周总结 {data.get('start', '')} ~ {data.get('end', '')}"
        md = str(data.get("draft_md") or "")
        if not md:
            md = f"# {title}\n\n本周暂无完成任务。"
        return {"title": title, "markdown": md, "filename": _safe_name(title) + ".md"}

    if kind == "tasks":
        from workbench import exports
        d = exports.export_tasks("markdown", status, save=False)
        title = f"工作台任务清单（{status}）{stamp}"
        md = f"# {title}\n\n" + str(d.get("content") or "")
        return {"title": title, "markdown": md, "filename": _safe_name(title) + ".md"}

    if kind == "tree":
        from workbench import tree
        if run_id:
            try:
                md = tree.run_tree(run_id)
                title = f"执行记录 #{run_id}"
            except Exception:
                # 指定运行不存在时降级为清单，不让整个推送失败
                entries = tree.list_entries(limit=40)
                lines = [f"# 执行记录 #{run_id}（未找到，附最近记录）", ""]
                for e in entries:
                    lines.append(f"- {e.get('at', '')} · {e.get('kind', '')} · {e.get('title') or e.get('path', '')}")
                md = "\n".join(lines)
                title = f"工作台执行记录 {stamp}"
        else:
            entries = tree.list_entries(limit=40)
            lines = [f"# 工作台执行记录（最近 {len(entries)} 条）", ""]
            for e in entries:
                lines.append(f"- {e.get('at', '')} · {e.get('kind', '')} · {e.get('title') or e.get('path', '')}")
            md = "\n".join(lines)
            title = f"工作台执行记录 {stamp}"
        return {"title": title, "markdown": md, "filename": _safe_name(title) + ".md"}

    # docs：目录 + 指定文档正文（给了 doc 就取该文档，否则给目录概览）
    from workbench import docs
    if doc:
        try:
            toc = docs.toc(doc)
            sec = docs.section(doc, "", budget=4000, include_children=True)
            title = f"文档 · {doc}"
            md = f"# {doc}\n\n{toc.get('summary', '')}\n\n{sec.get('content', '') or sec.get('text', '')}"
        except Exception as exc:
            raise ValueError(f"文档「{doc}」读取失败：{exc}") from exc
    else:
        files = docs.list_docs()
        lines = [f"# 工作台文档空间索引 {stamp}", ""]
        lines.append(f"已索引 {len(files)} 篇文档。")
        lines.append("")
        for f in (files or [])[:80]:
            lines.append(f"- {f.get('path', '')}（{f.get('sections', 0)} 节 / {f.get('tokens', 0)} tokens）")
        md = "\n".join(lines)
        title = f"工作台文档空间索引 {stamp}"
    return {"title": title, "markdown": md, "filename": _safe_name(title) + ".md"}


# ---------------------------------------------------------------------------
# 上传 → 导入 → 轮询：把 Markdown 写成飞书云文档
# ---------------------------------------------------------------------------

def _multipart(fields: dict[str, str], filename: str, content: bytes) -> tuple[bytes, str]:
    boundary = "----wb" + uuid.uuid4().hex
    parts: list[bytes] = []
    for key, value in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    parts.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
         f"filename=\"{filename}\"\r\nContent-Type: text/markdown\r\n\r\n").encode("utf-8")
    )
    parts.append(content)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def upload_markdown(token: str, filename: str, markdown: str) -> str:
    raw = markdown.encode("utf-8")
    if not raw:
        raise ValueError("文档内容为空")
    if len(raw) > MAX_BYTES:
        raise ValueError(f"文档超过 {MAX_BYTES // 1024 // 1024}MB 上限")
    body, ctype = _multipart({
        "file_name": filename,
        "parent_type": "ccm_import_open",
        "size": str(len(raw)),
        "extra": json.dumps({"obj_type": "docx", "file_extension": "md"}, ensure_ascii=False),
    }, filename, raw)
    result = _call(
        "POST", UPLOAD_URL, token=token,
        headers={"Content-Type": ctype}, raw=body,
    )
    file_token = str((result.get("data") or {}).get("file_token") or "")
    if not file_token:
        raise RuntimeError("上传成功但未拿到 file_token")
    return file_token


def create_import(token: str, file_token: str, filename: str, folder_token: str = "") -> str:
    # 飞书 import_tasks 强制要求 point；mount_type=1 表示挂载到云空间文件夹，
    # mount_key 为空时落到应用云空间根目录。顶层 folder_token 不是合法字段，会校验失败。
    body: dict[str, Any] = {
        "file_extension": "md",
        "file_token": file_token,
        "type": "docx",
        "point": {"mount_type": 1, "mount_key": folder_token or ""},
    }
    if filename:
        body["file_name"] = filename
    result = _call("POST", IMPORT_URL, body, token=token)
    ticket = str((result.get("data") or {}).get("ticket") or "")
    if not ticket:
        raise RuntimeError("创建导入任务成功但未拿到 ticket")
    return ticket


def poll_import(token: str, ticket: str, *, tries: int = 20, interval: float = 1.2) -> dict[str, Any]:
    # 飞书 job_status：0=成功，1=初始化，2=处理中，其余（如 3）=失败
    for i in range(max(1, tries)):
        result = _call("GET", IMPORT_URL + "/" + urllib.parse.quote(ticket), token=token)
        data = result.get("data") or {}
        task = (data.get("result") or data.get("import_task") or {})
        status_code = task.get("job_status")
        try:
            job = int(status_code if status_code is not None else -1)
        except (TypeError, ValueError):
            job = -1
        if job == 0:  # 成功
            return {
                "ok": True,
                "url": str(task.get("url") or ""),
                "token": str(task.get("token") or ""),
                "type": str(task.get("type") or "docx"),
            }
        if job in (1, 2):  # 初始化 / 处理中，继续轮询
            time.sleep(interval)
            continue
        raise RuntimeError(
            f"导入失败：job_status={job}, {task.get('job_error_msg') or result.get('msg', '')}"
        )
    raise RuntimeError("导入超时（轮询次数用尽）")


def push(kind: str, *, day: str = "", days: int | None = None, status: str = "all",
         doc: str = "", run_id: int = 0, title: str = "", auto: bool = False,
         trigger: str = "") -> dict[str, Any]:
    """完整推送：组装内容 → 上传 → 导入 → 轮询，返回文档链接。"""
    content = build_content(kind, day=day, days=days, status=status, doc=doc, run_id=run_id)
    doc_title = title or content["title"]
    token = tenant_token()
    file_token = upload_markdown(token, content["filename"], content["markdown"])
    cfg = get_config()
    ticket = create_import(token, file_token, doc_title, cfg["folder_token"])
    result = poll_import(token, ticket)
    record = {
        "kind": kind, "title": doc_title,
        "url": result.get("url", ""), "document_id": result.get("token", ""),
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "bytes": len(content["markdown"].encode("utf-8")),
        "auto": bool(auto), "trigger": trigger,
    }
    _append_history(record)
    return {**result, **record, "size": record["bytes"]}


# ---------------------------------------------------------------------------
# 自动写入：定时巡检 + 事件触发，内容变化才写、同一内容不重复写
# ---------------------------------------------------------------------------

_STAMP_RE = re.compile(r"\d{8}-\d{4}")
_ISO_RE = re.compile(r"\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:\d{2}|Z)?")


def _content_key(kind: str, content: dict[str, Any], **ctx: Any) -> str:
    # 标题 / 正文里的生成时间、分钟级时间戳不参与去重，否则每次巡检哈希都变、重复写文档
    md = _ISO_RE.sub("", _STAMP_RE.sub("", str(content.get("markdown") or "")))
    title = _STAMP_RE.sub("", str(content.get("title") or ""))
    digest = hashlib.md5((title + "\n" + md).encode("utf-8")).hexdigest()[:10]
    if kind == "tree":
        scope = f"run{int(ctx.get('run_id') or 0)}"
    elif kind == "docs":
        scope = str(ctx.get("doc") or "index")
    else:
        scope = title
    return f"{kind}:{scope}:{digest}"


def auto_sync(kind: str, *, trigger: str = "", force: bool = False, **ctx: Any) -> dict[str, Any]:
    """自动写入单类内容。不抛异常：失败记到 state.last_error，返回 {ok, skipped/error}。"""
    if kind not in KINDS:
        return {"ok": False, "skipped": "unknown_kind"}
    if not get_config()["configured"]:
        return {"ok": False, "skipped": "unconfigured"}
    ac = auto_config()
    if not ac["enabled"]:
        return {"ok": False, "skipped": "disabled"}
    if kind not in ac["kinds"]:
        return {"ok": False, "skipped": "kind_not_enabled"}
    st = _load_state()
    now = time.time()
    try:
        content = build_content(
            kind, day=str(ctx.get("day") or ""), days=ctx.get("days"),
            status=str(ctx.get("status") or "all"), doc=str(ctx.get("doc") or ""),
            run_id=int(ctx.get("run_id") or 0),
        )
    except Exception as exc:
        _record_auto_error(st, f"组装内容失败：{exc}")
        return {"ok": False, "error": str(exc)}
    key = _content_key(kind, content, **ctx)
    pushed = st.get("pushed") or {}
    if not force and key in pushed:
        return {"ok": True, "skipped": "unchanged", "key": key}
    last_push = st.get("last_push") or {}
    gap = 0 if force else _AUTO_GAP.get(kind, 0)
    if gap and now - float(last_push.get(kind) or 0) < gap:
        return {"ok": True, "skipped": "throttled", "key": key}
    try:
        result = push(
            kind, day=str(ctx.get("day") or ""), days=ctx.get("days"),
            status=str(ctx.get("status") or "all"), doc=str(ctx.get("doc") or ""),
            run_id=int(ctx.get("run_id") or 0), title=str(ctx.get("title") or ""),
            auto=True, trigger=trigger,
        )
    except Exception as exc:
        _record_auto_error(st, f"{kind} 自动写入失败：{exc}")
        return {"ok": False, "error": str(exc)}
    pushed[key] = time.strftime("%Y-%m-%d %H:%M:%S")
    if len(pushed) > 300:
        for old in list(pushed.keys())[: len(pushed) - 300]:
            pushed.pop(old, None)
    st["pushed"] = pushed
    st["last_push"] = {**last_push, kind: now}
    st.setdefault("last_push_iso", {})[kind] = time.strftime("%Y-%m-%d %H:%M:%S")
    st["last_error"] = ""
    st["last_error_at"] = ""
    st["last_event"] = f"{trigger or 'auto'}:{kind}"
    _save_state(st)
    return {"ok": True, "kind": kind, "title": result.get("title", ""),
            "url": result.get("url", ""), "trigger": trigger}


def _record_auto_error(st: dict[str, Any], message: str) -> None:
    st["last_error"] = message[:300]
    st["last_error_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_state(st)


def auto_sync_bg(kind: str, **kwargs: Any) -> None:
    """事件触发入口：放后台线程，绝不阻塞主流程，也绝不抛异常。"""
    def _run() -> None:
        try:
            auto_sync(kind, **kwargs)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, name=f"wb-feishu-auto-{kind}", daemon=True).start()
    except Exception:
        pass


def auto_tick(force: bool = False) -> dict[str, Any]:
    """定时巡检：到间隔后对已勾选的类型各同步一次（内容没变则跳过）。"""
    if not get_config()["configured"]:
        return {"ok": False, "skipped": "unconfigured"}
    ac = auto_config()
    if not ac["enabled"]:
        return {"ok": False, "skipped": "disabled"}
    st = _load_state()
    now = time.time()
    if not force and now - float(st.get("last_tick") or 0) < ac["interval_min"] * 60:
        return {"ok": True, "skipped": "not_due"}
    st["last_tick"] = now
    st["last_tick_iso"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_state(st)
    results: dict[str, Any] = {}
    for kind in ac["kinds"]:
        # 执行记录的单次运行由 run_done 事件按 run_id 写入；巡检只写总览清单
        results[kind] = auto_sync(kind, trigger="cron", force=False)
    return {"ok": True, "results": results}


def test_connection() -> dict[str, Any]:
    """连通性自检：拿到 token 即视为凭证有效。"""
    token = tenant_token(force=True)
    return {"ok": bool(token), "token_masked": _mask(token)}
