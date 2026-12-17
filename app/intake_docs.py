"""Turn an uploaded intake file (xlsx, docx, pdf, csv, txt) into plain text for extraction.

Only the extracted text is kept; the raw bytes are discarded by the caller. Files are parsed as
data, never executed: openpyxl reads cached cell values (no formulas run, no macros), and
python-docx / pypdf only read text.
"""

from __future__ import annotations

import csv
import io
from pathlib import PurePath

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 20_000

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PDF_MIME = "application/pdf"

_KIND_BY_MIME: dict[str, str] = {
    XLSX_MIME: "xlsx",
    DOCX_MIME: "docx",
    PDF_MIME: "pdf",
    "text/csv": "csv",
    "text/plain": "txt",
}
_KIND_BY_EXTENSION: dict[str, str] = {
    ".xlsx": "xlsx",
    ".docx": "docx",
    ".pdf": "pdf",
    ".csv": "csv",
    ".txt": "txt",
}


class UnsupportedDocument(ValueError):
    """The file can't be used. ``reason`` is one of: type, too_large, no_text, unreadable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def document_kind(mime_type: str, filename: str = "") -> str:
    """Return xlsx/docx/pdf/csv/txt, or raise UnsupportedDocument('type')."""
    kind = _KIND_BY_MIME.get((mime_type or "").split(";")[0].strip().lower())
    if kind is None and filename:
        kind = _KIND_BY_EXTENSION.get(PurePath(filename).suffix.lower())
    if kind is None:
        raise UnsupportedDocument("type")
    return kind


def _xlsx_text(data: bytes) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    lines: list[str] = []
    try:
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows(values_only=True):
                cells = [str(value).strip() for value in row if value is not None and str(value).strip()]
                if not cells:
                    continue
                # Template rows are "Question | Answer": render as "Question: Answer".
                lines.append(f"{cells[0]}: {' | '.join(cells[1:])}" if len(cells) > 1 else cells[0])
    finally:
        workbook.close()
    return "\n".join(lines)


def _docx_text(data: bytes) -> str:
    from docx import Document

    document = Document(io.BytesIO(data))
    lines = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                lines.append(f"{cells[0]}: {' | '.join(cells[1:])}" if len(cells) > 1 else cells[0])
    return "\n".join(lines)


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "").strip() for page in reader.pages[:30])


def _csv_text(data: bytes) -> str:
    rows = csv.reader(io.StringIO(data.decode("utf-8", errors="replace")))
    lines = []
    for row in rows:
        cells = [c.strip() for c in row if c.strip()]
        if cells:
            lines.append(f"{cells[0]}: {' | '.join(cells[1:])}" if len(cells) > 1 else cells[0])
    return "\n".join(lines)


def read_document(data: bytes, mime_type: str, filename: str = "") -> str:
    """Extract readable text. Raises UnsupportedDocument with a reason the bot can explain."""
    if len(data) > MAX_FILE_BYTES:
        raise UnsupportedDocument("too_large")
    kind = document_kind(mime_type, filename)
    try:
        if kind == "xlsx":
            text = _xlsx_text(data)
        elif kind == "docx":
            text = _docx_text(data)
        elif kind == "pdf":
            text = _pdf_text(data)
        elif kind == "csv":
            text = _csv_text(data)
        else:
            text = data.decode("utf-8", errors="replace")
    except UnsupportedDocument:
        raise
    except Exception as exc:  # corrupt or password-protected file
        raise UnsupportedDocument("unreadable") from exc

    text = "\n".join(line.rstrip() for line in text.splitlines() if line.strip())
    if len(text.strip()) < 20:
        raise UnsupportedDocument("no_text")  # e.g. a scanned PDF with no text layer
    return text[:MAX_TEXT_CHARS]
