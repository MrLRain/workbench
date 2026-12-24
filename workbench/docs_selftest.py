"""文档空间自测：临时库 + 临时文档目录，全程离线。

    python -m workbench.docs_selftest
    wb.cmd docs selftest

覆盖分块边界（围栏代码块里的 ``#`` 不算标题）、目录、取节、预算截断、
BM25 检索、引用校验、增量索引、路径越界，以及
**多格式抽取（docx / html / txt）** 与 **按工作空间隔离**。
"""

from __future__ import annotations

import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from workbench import db as db_module
from workbench import docs, spaces
from workbench.config import settings

_GUIDE = """---
title: 测试指南
---

# 使用指南

这是开头段落，用于确认前导内容被收进文档开头一节。

## 安装

运行 `pip install demo` 即可。

```python
# 这不是标题，不能被当成 Markdown 标题
def install() -> None:
    pass
```

## 检索

BM25 打分叠加标题加权，用于定位该读哪一节。

| 列一 | 列二 |
| --- | --- |
| a | b |
| c | d |

### 子节

子节内容引用 `workbench/docs.py:1`，同时故意留一条失效引用 `nope/missing.py:5`。
"""

_DOCX_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:body>
  <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>客户画像改造方案</w:t></w:r></w:p>
  <w:p><w:r><w:t>本文说明画像标签的接入方式。</w:t></w:r></w:p>
  <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>接口约定</w:t></w:r></w:p>
  <w:p><w:r><w:t>标签接口按 customerId 返回标签列表。</w:t></w:r></w:p>
  <w:tbl>
    <w:tr><w:tc><w:p><w:r><w:t>字段</w:t></w:r></w:p></w:tc>
          <w:tc><w:p><w:r><w:t>含义</w:t></w:r></w:p></w:tc></w:tr>
    <w:tr><w:tc><w:p><w:r><w:t>tagCode</w:t></w:r></w:p></w:tc>
          <w:tc><w:p><w:r><w:t>标签编码</w:t></w:r></w:p></w:tc></w:tr>
  </w:tbl>
  <w:p><w:pPr><w:outlineLvl w:val="2"/></w:pPr><w:r><w:t>上线计划</w:t></w:r></w:p>
  <w:p><w:r><w:t>分两批灰度。</w:t></w:r></w:p>
</w:body></w:document>"""

_HTML = """<html><head><style>p{color:#333}</style></head><body>
<h1>运维手册</h1><p>重启服务前先备份数据库。</p>
<h2>回滚</h2><p>用 wb.cmd code writes 查看写记录。</p>
</body></html>"""

_TXT = """项目约定
========

所有接口统一返回 JSON。
"""


def _long_doc() -> str:
    para = "这是一段用于压测分块边界的中文段落，重复出现以超过单块 token 上限。" * 3
    body = "\n\n".join(para for _ in range(24))
    return f"# 长文档\n\n## 长节\n\n{body}\n\n## 结尾\n\n收尾一句。\n"


def _write_docx(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", _DOCX_XML)


def _prepare(root: Path) -> list[str]:
    (root / "guide.md").write_text(_GUIDE, encoding="utf-8")
    (root / "long.md").write_text(_long_doc(), encoding="utf-8")
    _write_docx(root / "spec.docx")
    (root / "ops.html").write_text(_HTML, encoding="utf-8")  # 仅验证抽取，不入索引
    (root / "note.txt").write_text(_TXT, encoding="utf-8")
    (root / "legacy.doc").write_bytes(b"\xd0\xcf\x11\xe0 binary")
    return ["guide.md", "long.md", "spec.docx", "note.txt"]


def run() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    old_db, old_root = settings.db_path, settings.doc_root
    old_url, old_pinned = settings.db_url, settings.doc_root_pinned
    old_index = settings.index_db_path
    # macOS 下 /var 是 /private/var 的符号链接，临时目录放项目目录里，
    # 避免 /private/var 与 /var 的子路径比对炸掉，也避开系统目录判定。
    tmp = Path(tempfile.mkdtemp(prefix="wb-docs-", dir=Path.cwd()))
    tmp2 = Path(tempfile.mkdtemp(prefix="wb-docs2-", dir=Path.cwd()))
    try:
        settings.db_path = tmp / "test.db"
        settings.doc_root = tmp
        settings.doc_root_pinned = True
        settings.db_url = ""  # 自测固定走临时 SQLite，不碰线上库
        settings.index_db_path = tmp / "index.db"  # 索引库也隔离，避免串生产空间号
        db_module.dbio.reset()
        db_module.init_db()
        expected = _prepare(tmp)

        first = docs.index_docs()
        check("索引全部文档", first["indexed_files"] == len(expected),
              f"{first['indexed_files']}/{len(expected)}")
        check("产生节数大于文件数", first["indexed_chunks"] > first["indexed_files"])

        second = docs.index_docs()
        check("增量索引不重复处理",
              second["indexed_files"] == 0 and second["skipped_files"] == len(expected),
              f"indexed={second['indexed_files']} skipped={second['skipped_files']}")

        check("旧版 .doc 归入不支持并说明原因",
              any(item["path"] == "legacy.doc" for item in first["unsupported"]),
              str(first["unsupported"][:2]))

        rows = docs._rows_of("guide.md")
        headings = [row["heading"] for row in rows]
        check("代码块里的 # 未被当成标题", "这不是标题，不能被当成 Markdown 标题" not in headings)
        check("标题层级完整", {"使用指南", "安装", "检索", "子节"} <= set(headings), str(headings))

        toc_result = docs.toc("guide.md")
        levels = {entry["level"] for entry in toc_result["entries"]}
        check("目录含多级标题", levels >= {1, 2, 3}, str(sorted(levels)))
        check("目录文本远短于全文",
              docs.estimate_tokens(docs.render_toc(toc_result)) < toc_result["tokens"])

        install = docs.section("guide.md", "安装")
        check("取节命中安装段", "pip install demo" in install["content"])
        check("取节不串到下一节", "BM25" not in install["content"])

        search = docs.section("guide.md", "检索")
        check("默认包含子节", "子节内容引用" in search["content"])

        shallow = docs.section("guide.md", "检索", include_children=False)
        check("关闭子节后不含子节", "子节内容引用" not in shallow["content"])

        truncated = docs.section("guide.md", "检索", budget=20)
        check("预算截断生效", truncated["truncated"] and truncated["tokens"] <= 40,
              f"tokens={truncated['tokens']}")

        try:
            docs.section("guide.md", "不存在的标题")
            check("未知标题应报错", False)
        except KeyError:
            check("未知标题应报错", True)

        hits = docs.search("检索", k=3)
        check("检索有结果", bool(hits))
        check("标题加权把目标节排第一", hits and hits[0]["heading"] == "检索",
              hits[0]["heading"] if hits else "")

        long_rows = docs._rows_of("long.md")
        long_parts = [row for row in long_rows if row["heading"] == "长节"]
        check("超长节被切成多块", len(long_parts) >= 2, f"parts={len(long_parts)}")
        check("切块后仍保留同一标题路径",
              all(row["heading_path"] for row in long_parts))

        refs = docs.verify_refs("guide.md")
        check("引用校验统计正常", refs["checked"] >= 2, str(refs["checked"]))
        check("失效引用被识别", refs["missing"] >= 1, str(refs["missing"]))
        check("有效引用通过", refs["ok"] >= 1, str(refs["ok"]))

        measured = docs.measure("long.md", "长节")
        check("目录+取节显著省 token", measured["saved_ratio"] > 0.3,
              f"{measured['full_tokens']} → {measured['compact_tokens']} "
              f"({measured['saved_ratio']:.0%})")

        try:
            docs.toc("../outside.md")
            check("路径越界应拒绝", False)
        except Exception:
            check("路径越界应拒绝", True)

        # ---- Word / HTML 抽取 ----
        docx_toc = docs.toc("spec.docx")
        docx_headings = [entry["heading"] for entry in docx_toc["entries"]]
        check("docx 标题按样式还原",
              {"客户画像改造方案", "接口约定", "上线计划"} <= set(docx_headings),
              str(docx_headings))
        docx_section = docs.section("spec.docx", "接口约定")
        check("docx 正文可取节", "customerId" in docx_section["content"])
        check("docx 表格转成管道表", "| tagCode |" in docx_section["content"],
              docx_section["content"][-80:])
        from workbench import docextract

        html_text = docextract.extract(tmp / "ops.html").text
        check("html 可抽取但默认不入库（避免界面页污染检索）",
              "运维手册" in html_text and "回滚" in html_text,
              html_text[:40].replace("\n", " "))
        types = docs.status()["by_type"]
        check("按格式统计文件数",
              types.get("docx") == 1 and types.get("text") == 3,
              str(types))

        # ---- 按空间隔离 ----
        settings.doc_root_pinned = False
        (tmp2 / "only-b.md").write_text(
            "# B 空间专属\n\n## 独有内容\n\n这里只有 B 空间才有的关键词：onlybtoken。\n",
            encoding="utf-8",
        )
        space_b = spaces.create_space("文档空间B", str(tmp2), activate=False)
        b_result = docs.index_docs(ws=space_b["id"])
        check("新空间独立索引", b_result["indexed_files"] == 1,
              f"{b_result['indexed_files']} 篇")
        check("文档根目录跟随空间", Path(b_result["root"]) == tmp2.resolve(),
              b_result["root"])
        check("B 空间状态与 A 空间分开",
              docs.status(space_b["id"])["files"] == 1 and docs.status()["files"] == len(expected),
              f"B={docs.status(space_b['id'])['files']} A={docs.status()['files']}")
        cross = docs.search("onlybtoken")
        check("检索不会串到其它空间", not cross, f"hits={len(cross)}")
        own = docs.search("onlybtoken", ws=space_b["id"])
        check("指定空间能检索到自己的文档", bool(own), f"hits={len(own)}")
        check("B 空间看不到 A 空间的文档",
              all(item["path"] != "guide.md" for item in docs.list_docs(space_b["id"])),
              str(docs.list_docs(space_b["id"])))
    finally:
        settings.db_path, settings.doc_root = old_db, old_root
        settings.db_url, settings.doc_root_pinned = old_url, old_pinned
        settings.index_db_path = old_index
        db_module.dbio.reset()
        # 临时目录放在项目根目录下（macOS /var 限制），跑完清掉，免得被默认空间索引当文件收
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmp2, ignore_errors=True)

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
