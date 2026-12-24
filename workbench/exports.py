"""导出与打印排版：CSV / JSON / Markdown / 可打印 HTML。"""

from __future__ import annotations

import csv
import html
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from workbench import repo
from workbench.config import DATA_DIR

EXPORT_DIR = DATA_DIR / "exports"
FORMATS = ("csv", "json", "markdown", "print")
MIMES = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "markdown": "text/markdown; charset=utf-8",
    "print": "text/html; charset=utf-8",
}
EXTS = {"csv": "csv", "json": "json", "markdown": "md", "print": "html"}


def _items(status: str = "all") -> list[dict[str, Any]]:
    s = None if status in ("all", "", None) else status
    return repo.list_tasks(status=s, limit=1000)


def _stamp() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")


def _csv(items: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "标题", "状态", "优先级", "负责人", "标签", "创建时间", "完成时间", "汇总", "描述"])
    for item in items:
        writer.writerow([
            item["id"], item["title"], item["status_label"], item["priority_label"],
            item["assignee"], ",".join(item["tags"]), item["created_at"],
            item["completed_at"], item["summary"], item["description"],
        ])
    return "\ufeff" + buf.getvalue()  # BOM，Excel 直接打开不乱码


def _json(items: list[dict[str, Any]]) -> str:
    return json.dumps(
        {
            "generated_at": repo.now(),
            "count": len(items),
            "stats": repo.stats(),
            "tasks": items,
        },
        ensure_ascii=False, indent=2, default=str,
    )


def _markdown(items: list[dict[str, Any]], status: str) -> str:
    s = repo.stats()
    lines = [
        "# 任务汇总",
        "",
        f"> 生成时间：{repo.now()}　范围：{status}　共 {len(items)} 项",
        "",
        f"完成率 **{s['completion_rate']}%**　待处理 **{s['open']}** 项　已完成 **{s['done']}** 项",
        "",
    ]
    for key, label in repo.STATUS_LABELS.items():
        group = [i for i in items if i["status"] == key]
        if not group:
            continue
        lines += [f"## {label}（{len(group)}）", "", "| # | 优先级 | 任务 | 负责人 | 完成汇总 |", "| --- | --- | --- | --- | --- |"]
        for item in group:
            cell = lambda v: str(v).replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| {item['id']} | {item['priority_label']} | {cell(item['title'])} | "
                f"{cell(item['assignee'] or '-')} | {cell(item['summary'] or '-')} |"
            )
        lines.append("")
    return "\n".join(lines)


def _print_html(items: list[dict[str, Any]], status: str) -> str:
    s = repo.stats()
    esc = lambda v: html.escape(str(v if v is not None else ""))
    rows: list[str] = []
    for key, label in repo.STATUS_LABELS.items():
        group = [i for i in items if i["status"] == key]
        if not group:
            continue
        rows.append(f'<section class="group"><h2>{esc(label)} <small>{len(group)} 项</small></h2><table>')
        rows.append("<thead><tr><th>#</th><th>优先级</th><th>任务</th><th>负责人</th><th>完成说明</th></tr></thead><tbody>")
        for item in group:
            tags = " ".join(f'<span class="tag">{esc(t)}</span>' for t in item["tags"])
            rows.append(
                "<tr>"
                f"<td class=\"num\">{item['id']}</td>"
                f"<td><span class=\"p p-{esc(item['priority'])}\">{esc(item['priority_label'])}</span></td>"
                f"<td><strong>{esc(item['title'])}</strong>{tags}"
                f"<div class=\"desc\">{esc(item['description'][:160])}</div></td>"
                f"<td>{esc(item['assignee'] or '-')}</td>"
                f"<td class=\"sum\">{esc(item['summary'] or '-')}</td>"
                "</tr>"
            )
        rows.append("</tbody></table></section>")
    body = "\n".join(rows) or "<p class='empty'>暂无任务</p>"
    return PRINT_TEMPLATE.format(
        generated=esc(repo.now()),
        scope=esc(status),
        total=len(items),
        done=s["done"],
        open_count=s["open"],
        rate=s["completion_rate"],
        body=body,
    )


PRINT_TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>任务汇总打印页</title>
<style>
  @page {{ size: A4; margin: 16mm 14mm; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif;
         color: #1c2430; margin: 0; font-size: 11pt; line-height: 1.5; }}
  header {{ border-bottom: 2px solid #1c2430; padding-bottom: 10px; margin-bottom: 18px; }}
  h1 {{ font-size: 20pt; margin: 0 0 6px; letter-spacing: 1px; }}
  .meta {{ color: #667; font-size: 9pt; }}
  .kpis {{ display: flex; gap: 10px; margin: 14px 0 20px; }}
  .kpi {{ flex: 1; border: 1px solid #d7dde5; border-radius: 6px; padding: 8px 10px; }}
  .kpi b {{ display: block; font-size: 17pt; }}
  .kpi span {{ color: #667; font-size: 9pt; }}
  .group {{ break-inside: avoid; page-break-inside: avoid; margin-bottom: 18px; }}
  h2 {{ font-size: 12pt; border-left: 4px solid #2f6feb; padding-left: 8px; margin: 0 0 8px; }}
  h2 small {{ font-weight: normal; color: #778; font-size: 9pt; }}
  table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
  th, td {{ border-bottom: 1px solid #e2e7ee; padding: 6px 7px; text-align: left;
            vertical-align: top; word-break: break-word; font-size: 9.5pt; }}
  th {{ background: #f2f5f9; font-weight: 600; }}
  tr {{ break-inside: avoid; page-break-inside: avoid; }}
  th:nth-child(1), td.num {{ width: 6%; }}
  th:nth-child(2) {{ width: 10%; }}
  th:nth-child(4) {{ width: 13%; }}
  th:nth-child(5) {{ width: 24%; }}
  .desc {{ color: #889; font-size: 8pt; margin-top: 2px; }}
  .sum {{ color: #445; }}
  .tag {{ display: inline-block; background: #eef3fb; color: #3763a8; border-radius: 3px;
          padding: 0 4px; margin-left: 5px; font-size: 8pt; }}
  .p {{ border-radius: 3px; padding: 1px 5px; font-size: 8pt; white-space: nowrap; }}
  .p-urgent {{ background: #ffe4e4; color: #b42318; }}
  .p-high {{ background: #fff1dc; color: #a15c00; }}
  .p-medium {{ background: #eaf1ff; color: #2f5fb0; }}
  .p-low {{ background: #eef1f4; color: #667; }}
  footer {{ margin-top: 22px; border-top: 1px solid #ccd; padding-top: 8px;
            color: #889; font-size: 8pt; }}
  .empty {{ color: #889; }}
  @media print {{ .noprint {{ display: none !important; }} }}
  @media screen {{ body {{ padding: 24px; max-width: 900px; margin: auto; }} }}
</style></head><body>
<div class="noprint" style="margin-bottom:14px">
  <button onclick="window.print()" style="padding:7px 16px;cursor:pointer">打印 / 另存为 PDF</button>
</div>
<header><h1>任务汇总</h1>
<div class="meta">生成时间 {generated}　·　导出范围 {scope}　·　Workbench 打印排版</div></header>
<div class="kpis">
  <div class="kpi"><b>{total}</b><span>任务总数</span></div>
  <div class="kpi"><b>{done}</b><span>已完成</span></div>
  <div class="kpi"><b>{open_count}</b><span>待处理</span></div>
  <div class="kpi"><b>{rate}%</b><span>完成率</span></div>
</div>
{body}
<footer>由 Workbench 自动生成 · A4 纵向 · 分组与表格行已设置避免跨页断裂</footer>
</body></html>"""


def export_tasks(fmt: str = "csv", status: str = "all", save: bool = True) -> dict[str, Any]:
    fmt = (fmt or "csv").lower().strip()
    if fmt in ("md", "markdown"):
        fmt = "markdown"
    if fmt in ("html", "print", "pdf"):
        fmt = "print"
    if fmt not in FORMATS:
        raise ValueError(f"不支持的导出格式：{fmt}（可选 {', '.join(FORMATS)}）")
    items = _items(status)
    content = {
        "csv": _csv,
        "json": _json,
        "markdown": lambda xs: _markdown(xs, status),
        "print": lambda xs: _print_html(xs, status),
    }[fmt](items)
    filename = f"tasks-{status}-{_stamp()}.{EXTS[fmt]}"
    path: str | None = None
    if save:
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        target = EXPORT_DIR / filename
        target.write_text(content, encoding="utf-8")
        path = str(target)
    return {
        "format": fmt,
        "filename": filename,
        "path": path,
        "mime": MIMES[fmt],
        "count": len(items),
        "size": len(content.encode("utf-8")),
        "content": content,
    }
