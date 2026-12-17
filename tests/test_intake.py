"""Intake rules (merge, required fields) and document reading, without the web app."""

from __future__ import annotations

import io

import pytest

from app.intake import (
    describe_missing,
    extracted_from_form,
    looks_like_intake,
    merge_intake,
    missing_fields,
    mock_extract_intake,
    split_requests,
)
from app.intake_docs import (
    DOCX_MIME,
    MAX_FILE_BYTES,
    PDF_MIME,
    UnsupportedDocument,
    document_kind,
    read_document,
)
from app.schemas import ExtractedIntake, IntakeFormInput


def _minimal_pdf(lines: list[str]) -> bytes:
    """A tiny valid PDF with a text layer (no PDF-writing dependency needed)."""
    text_ops = " ".join(f"({line}) Tj 0 -16 Td" for line in lines)
    stream = f"BT /F1 12 Tf 40 760 Td {text_ops} ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return out.getvalue()


# --- document reading --------------------------------------------------------------------------


def test_reads_docx_paragraphs_and_tables() -> None:
    from docx import Document

    doc = Document()
    doc.add_paragraph("Our business: a bakery chain with five stores in Halifax")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Tools and systems you use"
    table.rows[0].cells[1].text = "Square, Gmail"
    buf = io.BytesIO()
    doc.save(buf)
    text = read_document(buf.getvalue(), DOCX_MIME)
    assert "bakery chain" in text
    assert "Tools and systems you use: Square, Gmail" in text


def test_reads_pdf_text_layer_and_rejects_scans() -> None:
    text = read_document(_minimal_pdf(["Team size: 8", "Tools: Xero, Slack"]), PDF_MIME)
    assert "Team size: 8" in text and "Xero" in text
    with pytest.raises(UnsupportedDocument) as exc:
        read_document(_minimal_pdf([]), PDF_MIME)  # no text layer, like a scanned page
    assert exc.value.reason == "no_text"


def test_reads_csv_and_falls_back_to_file_extension() -> None:
    data = b"Workflows,Quoting jobs and scheduling crews\nTeam size,20\n"
    assert document_kind("application/octet-stream", "intake.csv") == "csv"
    text = read_document(data, "application/octet-stream", "intake.csv")
    assert "Workflows: Quoting jobs and scheduling crews" in text


@pytest.mark.parametrize(
    "data,mime,filename,reason",
    [
        (b"PK\x03\x04 zip", "application/zip", "intake.zip", "type"),
        (b"x" * (MAX_FILE_BYTES + 1), "text/plain", "", "too_large"),
        (b"garbage that is not a spreadsheet", "", "intake.xlsx", "unreadable"),
        (b"hi", "text/plain", "", "no_text"),
    ],
)
def test_unusable_files_raise_with_a_reason(data: bytes, mime: str, filename: str, reason: str) -> None:
    with pytest.raises(UnsupportedDocument) as exc:
        read_document(data, mime, filename)
    assert exc.value.reason == reason


# --- intake rules ------------------------------------------------------------------------------


def test_missing_fields_and_friendly_description() -> None:
    assert missing_fields(None) == ["business_description", "workflows", "pain_points", "team_size", "systems_used"]
    assert describe_missing(["team_size"]) == "your team size"
    assert describe_missing(["team_size", "systems_used", "workflows"]) == (
        "your team size, the tools and systems you use and which workflows you want to improve"
    )


def test_merge_keeps_old_values_accumulates_tools_and_numbers_requests() -> None:
    first = merge_intake(
        None,
        ExtractedIntake(
            business_description="Clinic",
            systems_used=["Gmail", "Dentrix"],
            specific_requests=["Booking bot", "Data in Canada"],
        ),
        "form",
    )
    second = merge_intake(
        first,
        ExtractedIntake(
            team_size=7,
            systems_used=["gmail", "Slack"],
            specific_requests=["booking bot", "Weekly report"],
        ),
        "message",
    )
    assert second.business_description == "Clinic"  # not erased by an empty value
    assert second.team_size == 7
    assert second.systems_used == ["Gmail", "Dentrix", "Slack"]  # case-insensitive de-dupe
    assert [(r.id, r.text, r.source) for r in second.specific_requests] == [
        ("R1", "Booking bot", "form"),
        ("R2", "Data in Canada", "form"),
        ("R3", "Weekly report", "message"),
    ]
    assert first.team_size is None  # merge never mutates its input


def test_form_input_splits_tools_and_request_lines() -> None:
    form = IntakeFormInput(
        business_description="Logistics broker",
        workflows="Load matching",
        pain_points="Manual emails",
        team_size=30,
        systems_used="McLeod; Outlook,\nExcel",
        specific_requests="1. Auto-reply to carriers\n- Track loads on a map\n\n• x",
    )
    extracted = extracted_from_form(form)
    assert extracted.systems_used == ["McLeod", "Outlook", "Excel"]
    assert extracted.specific_requests == ["Auto-reply to carriers", "Track loads on a map"]
    assert split_requests("") == []


def test_mock_extractor_reads_template_lines_and_direct_answers() -> None:
    text = (
        "What does your business do? *: Roofing contractor\n"
        "Team size (people who would use the AI) *: about 25 people\n"
        "Specific request 1: Instant quotes from photos\n"
        "Specific request 2:\n"
    )
    out = mock_extract_intake(text)
    assert out.business_description == "Roofing contractor"
    assert out.team_size == 25
    assert out.specific_requests == ["Instant quotes from photos"]
    assert mock_extract_intake("Mostly Jobber and QuickBooks", ["systems_used"]).systems_used == ["Mostly Jobber and QuickBooks"]
    assert mock_extract_intake("we are a team of 4").team_size == 4


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ok thanks", False),
        ("Wait where is the link?", False),
        ("Note: call me later", False),
        ("Team size: 5\nTools: QuickBooks, Gmail", True),
        ("word " * 25, True),
    ],
)
def test_looks_like_intake(text: str, expected: bool) -> None:
    assert looks_like_intake(text) is expected
