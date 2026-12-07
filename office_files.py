"""Word、Excel、PDF 的读取和生成。

确认前先生成字节，预览从这一份里抽出来。确认时原样落盘，不再生成一版。
版式不能和原来的复杂文件逐项对上：Word 只保留标题、段落和表格文字，
Excel 只保留单元格里的文字和数字，PDF 是一页页的正文。
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

OFFICE_SUFFIXES = {".docx", ".xlsx", ".pdf"}
LABELS = {".docx": "Word", ".xlsx": "Excel", ".pdf": "PDF"}
MAX_OFFICE_BYTES = 8_000_000
MAX_OFFICE_CHARS = 80_000
MAX_MODEL_CHARS = 8_000
MAX_SHEETS = 20
MAX_ROWS = 2000
MAX_COLS = 40
PREVIEW_ROWS = 20
PREVIEW_SHEETS = 4

_FONT: dict[str, object] = {"ready": False, "name": "", "embedded": False, "source": ""}


class OfficeError(Exception):
    pass


@dataclass
class Artifact:
    data: bytes
    preview: str
    blocks: list[dict]
    note: str
    label: str
    kind: str
    truncated: bool = False


def build(suffix: str, content: str, sheets=None) -> Artifact:
    suffix = (suffix or "").lower()
    if suffix == ".docx":
        return _build_docx(content)
    if suffix == ".xlsx":
        return _build_xlsx(content, sheets)
    if suffix == ".pdf":
        return _build_pdf(content)
    raise OfficeError("只能生成 Word（.docx）、Excel（.xlsx）或 PDF（.pdf）。")


def build_docx_bytes(content: str) -> bytes:
    document = _docx_document(content)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def read_for_model(path: Path, display: str) -> str:
    suffix = path.suffix.lower()
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise OfficeError(f"没有读到这个文件：{exc}") from exc
    if len(data) > MAX_OFFICE_BYTES:
        raise OfficeError("这个办公文件超过 8MB，助手不读。")
    try:
        text, _blocks, note = _describe_bytes(suffix, data)
    except OfficeError:
        raise
    except Exception as exc:
        raise OfficeError(f"这个{LABELS.get(suffix, '办公')}文件读不出来：{exc}") from exc
    if not text.strip():
        raise OfficeError(f"这个{LABELS.get(suffix, '办公')}文件里没有抽出文字。")
    total = len(text)
    body = text
    if len(body) > MAX_MODEL_CHARS:
        body = body[:MAX_MODEL_CHARS] + f"\n… 后面省略了，全文 {total} 字。"
    header = f"文件 {display}（{LABELS.get(suffix, '办公文件')}，{note}）共 {total} 字。\n"
    return header + body


def describe_file(path: Path) -> dict:
    suffix = path.suffix.lower()
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise OfficeError(f"没有读到这个文件：{exc}") from exc
    if len(data) > MAX_OFFICE_BYTES:
        raise OfficeError("这个办公文件超过 8MB，页面上不预览。可以下载后打开。")
    text, blocks, note = _describe_bytes(suffix, data)
    truncated = False
    if len(text) > 20_000:
        text = text[:20_000] + "\n…"
        truncated = True
    return {
        "content": text,
        "blocks": blocks,
        "note": note,
        "format": suffix.lstrip("."),
        "format_label": LABELS.get(suffix, "文件"),
        "truncated": truncated,
    }


def _describe_bytes(suffix: str, data: bytes) -> tuple[str, list[dict], str]:
    if suffix == ".docx":
        text, blocks = _docx_preview(data)
        note = "抽出的是标题、段落和表格里的文字。页眉、批注和复杂排版没有带上。"
        return text, blocks, note
    if suffix == ".xlsx":
        text, blocks = _xlsx_preview(data)
        note = "抽出的是单元格里的文字和数字。公式、图表和原来的格式没有带上。"
        return text, blocks, note
    if suffix == ".pdf":
        text, blocks = _pdf_preview(data)
        note = "抽出的是页面上的文字。扫描件如果没有文字层，这里读不到。"
        return text, blocks, note
    raise OfficeError("这个格式页面上预览不了。")


def _check_text(content: str, label: str) -> str:
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        raise OfficeError(f"{label}的内容是空的，没有生成。")
    if len(text) > MAX_OFFICE_CHARS:
        raise OfficeError(f"{label}超过 {MAX_OFFICE_CHARS} 字，没有生成。")
    return text


def _build_docx(content: str) -> Artifact:
    data = build_docx_bytes(content)
    text, blocks = _docx_preview(data)
    note = (
        "预览是从将要保存的 Word 里读出来的。确认后写入的就是这一份，不会再生成。"
        "页眉、批注和复杂排版不能逐项保留。"
    )
    return Artifact(data, text, blocks, note, "Word", "docx")


def _docx_document(content: str):
    text = _check_text(content, "Word")
    try:
        from docx import Document
    except ImportError as exc:
        raise OfficeError("没有安装 python-docx，不能处理 Word。") from exc

    document = Document()
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            document.add_paragraph(" ".join(paragraph))
            paragraph.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        if stripped.startswith("### "):
            flush()
            document.add_heading(_inline(stripped[4:]), level=3)
            continue
        if stripped.startswith("## "):
            flush()
            document.add_heading(_inline(stripped[3:]), level=2)
            continue
        if stripped.startswith("# "):
            flush()
            document.add_heading(_inline(stripped[2:]), level=1)
            continue
        if stripped.startswith(("- ", "* ")):
            flush()
            item = _inline(stripped[2:])
            try:
                document.add_paragraph(item, style="List Bullet")
            except KeyError:
                document.add_paragraph("• " + item)
            continue
        paragraph.append(_inline(stripped))
    flush()
    if not document.paragraphs:
        document.add_paragraph("")
    return document


def _inline(text: str) -> str:
    return re.sub(r"[*_`]+", "", text).strip()


def _docx_preview(data: bytes) -> tuple[str, list[dict]]:
    try:
        from docx import Document
    except ImportError as exc:
        raise OfficeError("没有安装 python-docx，不能预览 Word。") from exc
    try:
        document = Document(io.BytesIO(data))
    except Exception as exc:
        raise OfficeError("这个 Word 文件读不出来。可能已损坏，或不是真正的 docx。") from exc
    blocks: list[dict] = []
    lines: list[str] = []
    for paragraph in document.paragraphs:
        raw = paragraph.text.strip()
        if not raw:
            continue
        style = ""
        if paragraph.style is not None and paragraph.style.name:
            style = paragraph.style.name
        if style.startswith("Heading"):
            blocks.append({"kind": "heading", "text": raw})
            lines.append(raw)
        else:
            blocks.append({"kind": "paragraph", "text": raw})
            lines.append(raw)
    for table in document.tables:
        rows: list[list[str]] = []
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                rows.append(cells)
        if not rows:
            continue
        blocks.append({"kind": "table", "name": "表格", "rows": rows[:PREVIEW_ROWS], "truncated": len(rows) > PREVIEW_ROWS})
        for cells in rows[:PREVIEW_ROWS]:
            lines.append(" | ".join(cells))
    return "\n".join(lines), blocks


def _build_xlsx(content: str, sheets) -> Artifact:
    try:
        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise OfficeError("没有安装 openpyxl，不能处理 Excel。") from exc

    parsed = _coerce_sheets(content, sheets)
    workbook = Workbook()
    first = True
    for name, rows in parsed:
        sheet = workbook.active if first else workbook.create_sheet()
        first = False
        sheet.title = _sheet_title(name, workbook)
        widths: dict[int, int] = {}
        for row_index, row in enumerate(rows, start=1):
            for col_index, value in enumerate(row, start=1):
                cell = sheet.cell(row_index, col_index, value)
                if isinstance(value, str):
                    cell.data_type = "s"
                    widths[col_index] = min(40, max(widths.get(col_index, 8), len(value) + 2))
                elif value is not None:
                    widths[col_index] = min(20, max(widths.get(col_index, 8), len(str(value)) + 2))
        for col_index, width in widths.items():
            sheet.column_dimensions[get_column_letter(col_index)].width = width
    buffer = io.BytesIO()
    workbook.save(buffer)
    data = buffer.getvalue()
    text, blocks = _xlsx_preview(data)
    note = (
        "预览是从将要保存的 Excel 里读出来的。确认后写入的就是这一份，不会再生成。"
        "只保留单元格里的文字和数字，公式、图表和原来的复杂格式不会带上。"
        "以等号开头的内容按文字保存，不会当成公式去算。"
    )
    return Artifact(data, text, blocks, note, "Excel", "xlsx")


def _coerce_sheets(content: str, sheets) -> list[tuple[str, list[list]]]:
    parsed = _parse_sheets(sheets)
    text = (content or "").strip()
    if parsed is None and text[:1] in {"{", "["}:
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError:
            loaded = None
        else:
            parsed = _parse_sheets(loaded)
    if parsed is None:
        if not text:
            raise OfficeError("写 Excel 需要表格。请给 sheets，或把内容写成逗号分隔的表。")
        parsed = [("表格", _parse_csv(text))]
    if not parsed:
        raise OfficeError("表格是空的，没有写入。")
    if len(parsed) > MAX_SHEETS:
        raise OfficeError(f"工作表超过 {MAX_SHEETS} 个，没有写入。")
    return parsed


def _parse_sheets(raw) -> list[tuple[str, list[list]]] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError:
            return None
    if isinstance(raw, dict) and isinstance(raw.get("sheets"), list):
        raw = raw["sheets"]
    if isinstance(raw, list) and raw and all(isinstance(item, list) for item in raw):
        return [("表格", _clean_rows(raw))]
    if isinstance(raw, list):
        found: list[tuple[str, list[list]]] = []
        for index, item in enumerate(raw, start=1):
            if not isinstance(item, dict):
                raise OfficeError("sheets 里每一项都要有 name 和 rows。")
            name = str(item.get("name") or f"Sheet{index}").strip() or f"Sheet{index}"
            rows = item.get("rows")
            if not isinstance(rows, list):
                raise OfficeError(f"工作表「{name}」没有 rows。")
            found.append((name, _clean_rows(rows)))
        return found
    return None


def _clean_rows(raw: list) -> list[list]:
    if len(raw) > MAX_ROWS:
        raise OfficeError(f"表格超过 {MAX_ROWS} 行，没有写入。")
    rows: list[list] = []
    for row in raw:
        if not isinstance(row, list):
            raise OfficeError("表格的每一行都要是数组。")
        if len(row) > MAX_COLS:
            raise OfficeError(f"表格超过 {MAX_COLS} 列，没有写入。")
        rows.append([_cell_value(value) for value in row])
    if not rows or not any(any(str(value).strip() for value in row if value is not None) for row in rows):
        raise OfficeError("表格是空的，没有写入。")
    return rows


def _cell_value(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return value
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > 32767:
        text = text[:32767]
    if re.fullmatch(r"-?\d+", text) and not (len(text) > 1 and text[0] == "0"):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _parse_csv(content: str) -> list[list]:
    sample = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if "，" in sample and "," not in sample:
        sample = sample.replace("，", ",")
    try:
        dialect = csv.Sniffer().sniff(sample[:2048], delimiters=",\t;")
    except csv.Error:
        dialect = csv.excel
    rows = [list(row) for row in csv.reader(io.StringIO(sample), dialect)]
    return _clean_rows(rows)


def _sheet_title(name: str, workbook) -> str:
    cleaned = re.sub(r"[:\\/?*\[\]]", " ", name).strip() or "Sheet"
    cleaned = cleaned[:31]
    existing = {sheet.title for sheet in workbook.worksheets}
    if cleaned not in existing:
        return cleaned
    for index in range(2, 100):
        suffix = f" {index}"
        candidate = (cleaned[: 31 - len(suffix)] + suffix).strip()
        if candidate not in existing:
            return candidate
    return cleaned[:28] + "…"


def _xlsx_preview(data: bytes) -> tuple[str, list[dict]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise OfficeError("没有安装 openpyxl，不能预览 Excel。") from exc
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    except Exception as exc:
        raise OfficeError("这个 Excel 文件读不出来。可能已损坏，或不是真正的 xlsx。") from exc
    lines: list[str] = []
    blocks: list[dict] = []
    try:
        for sheet in workbook.worksheets:
            rows: list[list[str]] = []
            for row in sheet.iter_rows(values_only=True):
                values = ["" if value is None else str(value) for value in row]
                if any(value.strip() for value in values):
                    rows.append(values)
            if not rows:
                continue
            lines.append(f"工作表 {sheet.title}，{len(rows)} 行")
            shown = rows[:PREVIEW_ROWS]
            for values in shown:
                lines.append(" | ".join(values[:MAX_COLS]))
            blocks.append({
                "kind": "table",
                "name": sheet.title,
                "rows": [values[:12] for values in shown],
                "row_count": len(rows),
                "truncated": len(rows) > PREVIEW_ROWS,
            })
            if len(blocks) >= PREVIEW_SHEETS:
                break
    finally:
        workbook.close()
    if not lines:
        raise OfficeError("这个 Excel 里没有读到单元格。")
    return "\n".join(lines), blocks


def _build_pdf(content: str) -> Artifact:
    text = _check_text(content, "PDF")
    font_name, embedded, source = _pdf_font()
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError as exc:
        raise OfficeError("没有安装 reportlab，不能生成 PDF。") from exc

    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=_pdf_title(text),
    )
    body = ParagraphStyle("Body", fontName=font_name, fontSize=11, leading=18, wordWrap="CJK")
    heading = ParagraphStyle("Heading", fontName=font_name, fontSize=16, leading=22, wordWrap="CJK", spaceAfter=8)
    small = ParagraphStyle("Small", fontName=font_name, fontSize=12, leading=18, wordWrap="CJK")
    story = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            story.append(Spacer(1, 6))
            continue
        if stripped.startswith("#"):
            story.append(Paragraph(_xml(stripped.lstrip("#").strip()), heading))
            continue
        if stripped.startswith(("- ", "* ")):
            story.append(Paragraph("• " + _xml(_inline(stripped[2:])), body))
            continue
        style = small if stripped.startswith("##") else body
        story.append(Paragraph(_xml(_inline(stripped)), style))
    if not story:
        story.append(Paragraph(" ", body))
    try:
        document.build(story)
    except Exception as exc:
        raise OfficeError(f"PDF 没有生成：{exc}") from exc
    data = buffer.getvalue()
    preview, blocks = _pdf_preview(data)
    if embedded:
        font_note = f"文件里嵌了本机中文字体（{source}），换台电脑一般也能看。"
    else:
        font_note = "这台电脑没找到中文字体文件，PDF 用的是内置宋体名。有的阅读器会显示不出中文，文字仍可复制。"
    note = (
        "预览是从将要保存的 PDF 里抽出的文字。确认后写入的就是这一份，不会再生成。"
        + font_note
        + "复杂版式不会保留。"
    )
    return Artifact(data, preview, blocks, note, "PDF", "pdf")


def _pdf_title(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:80]
    return "办公助手"


def _xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _pdf_preview(data: bytes) -> tuple[str, list[dict]]:
    try:
        import logging

        from pypdf import PdfReader

        logging.getLogger("pypdf").setLevel(logging.ERROR)
    except ImportError as exc:
        raise OfficeError("没有安装 pypdf，不能读取 PDF。") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise OfficeError("这个 PDF 读不出来。可能已损坏。") from exc
    if getattr(reader, "is_encrypted", False):
        raise OfficeError("这个 PDF 加了密，读不了。")
    blocks: list[dict] = []
    parts: list[str] = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            extracted = page.extract_text() or ""
        except Exception as exc:
            raise OfficeError(f"第 {index} 页的文字没有抽出来：{exc}") from exc
        extracted = extracted.strip()
        if not extracted:
            continue
        parts.append(f"第 {index} 页\n{extracted}")
        for line in extracted.splitlines():
            line = line.strip()
            if line:
                blocks.append({"kind": "paragraph", "text": line})
    if not parts:
        raise OfficeError("这个 PDF 里没有抽出文字。扫描件需要先做文字识别，这里做不了。")
    return "\n\n".join(parts), blocks


def _pdf_font() -> tuple[str, bool, str]:
    if _FONT["ready"]:
        return str(_FONT["name"]), bool(_FONT["embedded"]), str(_FONT["source"])
    path = _find_cjk_font()
    if path is not None:
        try:
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont

            kwargs = {"subfontIndex": 0} if path.suffix.lower() == ".ttc" else {}
            pdfmetrics.registerFont(TTFont("OfficeCJK", str(path), **kwargs))
            _FONT.update(ready=True, name="OfficeCJK", embedded=True, source=path.name)
            return "OfficeCJK", True, path.name
        except Exception:
            pass
    try:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    except Exception as exc:
        raise OfficeError(f"PDF 用的中文字体没有准备好：{exc}") from exc
    _FONT.update(ready=True, name="STSong-Light", embedded=False, source="")
    return "STSong-Light", False, ""


def _find_cjk_font() -> Path | None:
    configured = os.environ.get("OFFICE_PDF_FONT", "").strip()
    candidates = []
    if configured:
        candidates.append(Path(configured))
    windir = os.environ.get("WINDIR", r"C:\Windows")
    fonts = Path(windir) / "Fonts"
    candidates.extend(
        [
            fonts / "msyh.ttc",
            fonts / "msyh.ttf",
            fonts / "simsun.ttc",
            fonts / "simhei.ttf",
            fonts / "simfang.ttf",
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
            Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
            Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
            Path("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"),
            Path("/System/Library/Fonts/PingFang.ttc"),
            Path("/System/Library/Fonts/STHeiti Light.ttc"),
            Path("/Library/Fonts/Arial Unicode.ttf"),
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None
