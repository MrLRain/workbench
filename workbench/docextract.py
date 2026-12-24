"""多格式文档抽取：把 md / txt / rst / docx / html / pdf 统一变成「带标题层级的 Markdown」。

为什么要统一成 Markdown：``docs.py`` 的分块、目录、按节读取全部建立在
``#`` 标题层级之上。Word 没有 Markdown 源码，但它的段落样式里有大纲级别
（``w:outlineLvl``）和 ``Heading N`` / ``标题 N`` 样式，映射成 ``#`` 之后，
同一套分块与检索逻辑可以直接复用，不需要为每种格式再写一套切分器。

不引第三方依赖：``.docx`` 本质是 zip + XML，用 ``zipfile`` + ``ElementTree``
就够；``.pdf`` 需要 ``pypdf``，装了才启用，没装则返回「未支持」并说明原因。
"""

from __future__ import annotations

import html as html_module
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

TEXT_EXTS = frozenset({".md", ".markdown", ".mdx", ".txt", ".rst"})
WORD_EXTS = frozenset({".docx"})
WORD_LEGACY_EXTS = frozenset({".doc"})
HTML_EXTS = frozenset({".html", ".htm"})
PDF_EXTS = frozenset({".pdf"})

SUPPORTED_EXTS = TEXT_EXTS | WORD_EXTS | HTML_EXTS | PDF_EXTS
# 默认扫描的文档格式：不含 html —— 代码工程里的 .html 多是界面/文档站皮肤，
# 当文档索引会把检索污染成标签汤；确实要读某个 html 时可用 extract() 单独抽。
SCAN_EXTS = TEXT_EXTS | WORD_EXTS | PDF_EXTS
KNOWN_EXTS = SUPPORTED_EXTS | WORD_LEGACY_EXTS


@dataclass(slots=True)
class Extract:
    text: str
    kind: str = "text"          # text / docx / html / pdf
    note: str = ""              # 给页面看的说明（例如「按样式还原 12 个标题」）


class UnsupportedDocument(Exception):
    """格式认识但这次解析不了（缺依赖、二进制 .doc 等）。"""


# ---------------------------------------------------------------------------
# Word（.docx）
# ---------------------------------------------------------------------------


def _heading_level(paragraph: ET.Element) -> int:
    """从 Word 段落推标题级别：优先 outlineLvl，其次 Heading N / 标题 N 样式。"""
    ppr = paragraph.find(f"{W}pPr")
    if ppr is None:
        return 0
    outline = ppr.find(f"{W}outlineLvl")
    if outline is not None:
        try:
            level = int(outline.get(f"{W}val", ""))
        except (TypeError, ValueError):
            level = -1
        if 0 <= level <= 8:
            return level + 1
    style = ppr.find(f"{W}pStyle")
    if style is None:
        return 0
    value = (style.get(f"{W}val") or "").strip()
    if not value:
        return 0
    lowered = value.lower().replace(" ", "")
    if lowered in ("title", "标题"):
        return 1
    match = re.search(r"(?:heading|标题|h)(\d)$", lowered)
    if match:
        return max(1, min(6, int(match.group(1))))
    return 0


def _paragraph_text(paragraph: ET.Element) -> str:
    parts: list[str] = []
    for node in paragraph.iter():
        tag = node.tag
        if tag == f"{W}t":
            parts.append(node.text or "")
        elif tag == f"{W}tab":
            parts.append("\t")
        elif tag in (f"{W}br", f"{W}cr"):
            parts.append("\n")
    return "".join(parts).strip()


def _table_rows(table: ET.Element) -> list[list[str]]:
    rows: list[list[str]] = []
    for tr in table.findall(f"{W}tr"):
        cells: list[str] = []
        for tc in tr.findall(f"{W}tc"):
            texts = [
                _paragraph_text(p)
                for p in tc.findall(f"{W}p")
            ]
            cells.append(" ".join(t for t in texts if t).replace("|", "\\|"))
        if any(cells):
            rows.append(cells)
    return rows


def docx_to_markdown(path: Path) -> Extract:
    """把 docx 正文转成 Markdown：标题按样式还原，表格转管道表。"""
    try:
        with zipfile.ZipFile(path) as archive:
            raw = archive.read("word/document.xml")
    except (KeyError, OSError, zipfile.BadZipFile) as exc:
        raise UnsupportedDocument(f"不是有效的 docx（{type(exc).__name__}）") from exc

    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise UnsupportedDocument(f"docx XML 解析失败：{exc}") from exc

    body = root.find(f"{W}body")
    if body is None:
        return Extract("", "docx", "文档为空")

    lines: list[str] = []
    headings = 0
    for child in body:
        if child.tag == f"{W}p":
            text = _paragraph_text(child)
            if not text:
                if lines and lines[-1] != "":
                    lines.append("")
                continue
            level = _heading_level(child)
            if level:
                headings += 1
                lines.append("#" * level + " " + text)
            else:
                lines.append(text)
        elif child.tag == f"{W}tbl":
            rows = _table_rows(child)
            if not rows:
                continue
            width = max(len(r) for r in rows)
            normalized = [r + [""] * (width - len(r)) for r in rows]
            lines.append("| " + " | ".join(normalized[0]) + " |")
            lines.append("| " + " | ".join(["---"] * width) + " |")
            for row in normalized[1:]:
                lines.append("| " + " | ".join(row) + " |")
            lines.append("")

    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n")
    note = f"按样式还原 {headings} 个标题" if headings else "未发现标题样式，整篇按段落切分"
    return Extract(text, "docx", note)


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

_BLOCK_TAGS = {
    "p": "\n", "div": "\n", "section": "\n", "article": "\n", "br": "\n",
    "li": "\n- ", "tr": "\n", "table": "\n", "ul": "\n", "ol": "\n",
    "h1": "\n# ", "h2": "\n## ", "h3": "\n### ", "h4": "\n#### ",
    "h5": "\n##### ", "h6": "\n###### ",
}


def html_to_markdown(path: Path) -> Extract:
    """粗粒度 HTML → Markdown：只保留块级换行与标题，够分块用。"""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise UnsupportedDocument(f"读取失败：{exc}") from exc

    text = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", raw)
    text = re.sub(r"(?is)<!--.*?-->", " ", text)

    def replace_tag(match: re.Match[str]) -> str:
        closing = match.group(1) == "/"
        name = match.group(2).lower()
        if name in _BLOCK_TAGS:
            prefix = _BLOCK_TAGS[name]
            return "\n" if closing else prefix
        if name in ("td", "th"):
            return " | "
        return ""

    text = re.sub(r"(?is)<\s*(/?)\s*([a-zA-Z][a-zA-Z0-9]*)[^>]*>", replace_tag, text)
    text = html_module.unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"\n\s*\|\s*\n", "\n", text)
    return Extract(text.strip(), "html", "")


# ---------------------------------------------------------------------------
# PDF（可选依赖）
# ---------------------------------------------------------------------------


def pdf_to_markdown(path: Path) -> Extract:
    """PDF → 文本；每页加一个二级标题，便于按页定位。装了 pypdf 才可用。"""
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception as exc:  # pragma: no cover - 取决于环境
        raise UnsupportedDocument("需要 pypdf：pip install pypdf") from exc

    try:
        reader = PdfReader(str(path))
        pages: list[str] = []
        for index, page in enumerate(reader.pages, start=1):
            content = (page.extract_text() or "").strip()
            if content:
                pages.append(f"## 第 {index} 页\n\n{content}")
    except Exception as exc:  # pragma: no cover - 坏 PDF
        raise UnsupportedDocument(f"PDF 解析失败：{type(exc).__name__}") from exc
    if not pages:
        return Extract("", "pdf", "没有可抽取的文字（可能是扫描件）")
    return Extract("\n\n".join(pages), "pdf", f"共 {len(pages)} 页有文字层")


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------


def extract(path: Path) -> Extract:
    """按扩展名抽取正文；不认识的格式抛 UnsupportedDocument。"""
    suffix = path.suffix.lower()
    if suffix in TEXT_EXTS:
        try:
            return Extract(path.read_text(encoding="utf-8", errors="replace"), "text")
        except OSError as exc:
            raise UnsupportedDocument(f"读取失败：{exc}") from exc
    if suffix in WORD_EXTS:
        return docx_to_markdown(path)
    if suffix in WORD_LEGACY_EXTS:
        raise UnsupportedDocument("旧版 .doc 是二进制格式，请在 Word 里另存为 .docx")
    if suffix in HTML_EXTS:
        return html_to_markdown(path)
    if suffix in PDF_EXTS:
        return pdf_to_markdown(path)
    raise UnsupportedDocument(f"不支持的扩展名：{suffix or '(无)'}")


def label_of(path: Path) -> str:
    """给页面/清单用的格式标签。"""
    suffix = path.suffix.lower()
    if suffix in WORD_EXTS:
        return "word"
    if suffix in WORD_LEGACY_EXTS:
        return "word(旧)"
    if suffix in PDF_EXTS:
        return "pdf"
    if suffix in HTML_EXTS:
        return "html"
    if suffix in (".md", ".markdown", ".mdx"):
        return "markdown"
    return suffix.lstrip(".") or "text"
