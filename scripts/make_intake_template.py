#!/usr/bin/env python3
"""Regenerate knowledge_base/intake_template.xlsx from the labels in app/intake.py.

Run after changing FIELD_LABELS so the template, the web form and the extractor stay in sync:
    .venv/bin/python scripts/make_intake_template.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from openpyxl import Workbook  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402

from app.intake import FIELD_LABELS, REQUEST_LABEL, REQUIRED_INTAKE_FIELDS, TEMPLATE_REQUEST_ROWS  # noqa: E402

OUT = REPO_ROOT / "knowledge_base" / "intake_template.xlsx"


def main() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Intake"
    ws.column_dimensions["A"].width = 52
    ws.column_dimensions["B"].width = 90

    ws["A1"] = "Angad AI Services: business intake"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Fill in column B, save, and send this file back in the WhatsApp chat. Rows marked * are required."
    ws["A2"].font = Font(italic=True, color="555555")

    header_fill = PatternFill("solid", fgColor="E5E7EB")
    ws["A4"], ws["B4"] = "Question", "Your answer"
    for cell in (ws["A4"], ws["B4"]):
        cell.font = Font(bold=True)
        cell.fill = header_fill

    row = 5
    for field, label in FIELD_LABELS.items():
        ws.cell(row=row, column=1, value=label + (" *" if field in REQUIRED_INTAKE_FIELDS else ""))
        ws.cell(row=row, column=2).alignment = Alignment(wrap_text=True, vertical="top")
        row += 1
    for n in range(1, TEMPLATE_REQUEST_ROWS + 1):
        ws.cell(row=row, column=1, value=f"{REQUEST_LABEL} {n}")
        row += 1
    ws.freeze_panes = "A5"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT)
    print(f"Wrote {OUT}")


if __name__ == "__main__":
    main()
