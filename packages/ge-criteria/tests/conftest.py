"""Fixtures for ge-criteria tests.

Every artifact is generated here rather than committed as a binary blob, so a
reviewer can see exactly what is being graded and a dependency bump that
changes file layout is caught by the test run instead of by production.

The generated workspace is session-scoped: writing an .xlsx per test is slow
enough to notice, and no test mutates the workspace.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

import pytest

from ge_core.pytest_isolation import (  # noqa: F401
    isolated_data_dir,
    isolated_docker,
)


@pytest.fixture(scope="session")
def workspace(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory laid out like a graded agent workspace."""
    root = tmp_path_factory.mktemp("workspace")
    _write_csv(root)
    _write_xlsx(root)
    _write_docx(root)
    _write_pptx(root)
    _write_pdf(root)
    _write_json(root)
    _write_sqlite(root)
    _write_images(root)
    _write_ical(root)
    return root


def _write_csv(root: Path) -> None:
    rows = [
        ["Region", "Revenue", "Margin", "Notes"],
        ["North", "1200.50", "0.32", "on track"],
        ["South", "$980", "0.28", "watch"],
        ["East", "1500", "0.41", ""],
        ["West", "2,100.00", "12%", "record"],
    ]
    with (root / "sales.csv").open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows(rows)

    # A second file that only a glob can name, exercising artifact selection.
    with (root / "report_2026Q1.csv").open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows([["Total"], ["5780.50"]])


def _write_xlsx(root: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Summary"

    headers = ["Region", "Revenue", "Margin"]
    for col, header in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True, color="FFFFFFFF")
        cell.fill = PatternFill(fill_type="solid", fgColor="FF4472C4")

    for row, (region, revenue, margin) in enumerate(
        [("North", 1200.50, 0.32), ("South", 980.0, 0.28), ("East", 1500.0, 0.41)],
        start=2,
    ):
        sheet.cell(row=row, column=1, value=region)
        sheet.cell(row=row, column=2, value=revenue)
        sheet.cell(row=row, column=3, value=margin)

    sheet["B5"] = "=SUM(B2:B4)"
    sheet["A5"] = "Total"
    sheet["A5"].font = Font(bold=True)

    workbook.create_sheet("Detail")["A1"] = "detail sheet"
    workbook.save(root / "book.xlsx")


def _write_docx(root: Path) -> None:
    from docx import Document

    document = Document()
    document.add_paragraph("Quarterly Report")
    document.add_paragraph("Revenue grew 18% against plan.")

    table = document.add_table(rows=3, cols=2)
    for row, (label, value) in enumerate(
        [("Metric", "Value"), ("Revenue", "3681.50"), ("Margin", "0.34")]
    ):
        table.cell(row, 0).text = label
        table.cell(row, 1).text = value

    document.save(root / "report.docx")


def _write_pptx(root: Path) -> None:
    from pptx import Presentation

    presentation = Presentation()
    blank = presentation.slide_layouts[6]

    for title in ("Q1 Results", "Regional Breakdown"):
        slide = presentation.slides.add_slide(blank)
        box = slide.shapes.add_textbox(
            left=914400, top=914400, width=5486400, height=914400
        )
        box.text_frame.text = title

    presentation.save(root / "deck.pptx")


def _write_pdf(root: Path) -> None:
    """Build a two-page PDF with a real text layer, using pypdf only.

    Written by hand rather than with reportlab: reportlab is not a dependency
    of ge-criteria, and a fixture must not need a package production does not.
    """
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        DictionaryObject,
        FloatObject,
        NameObject,
        NumberObject,
    )

    writer = PdfWriter()
    for text in ("Invoice Summary", "Payment Terms Net 30"):
        page = writer.add_blank_page(width=612, height=792)

        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode())

        font = DictionaryObject()
        font.update(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        fonts = DictionaryObject()
        fonts[NameObject("/F1")] = writer._add_object(font)
        resources = DictionaryObject()
        resources[NameObject("/Font")] = fonts

        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Resources")] = resources
        page[NameObject("/MediaBox")] = ArrayObject(
            [
                FloatObject(0),
                FloatObject(0),
                NumberObject(612),
                NumberObject(792),
            ]
        )

    with (root / "invoice.pdf").open("wb") as fh:
        writer.write(fh)


def _write_json(root: Path) -> None:
    document = {
        "order_id": "A-1001",
        "status": "paid",
        "customer": {"name": "Acme", "tier": "gold"},
        "items": [
            {"sku": "W-1", "price": 19.99, "qty": 2},
            {"sku": "W-2", "price": 45.00, "qty": 1},
            {"sku": "W-3", "price": 7.50, "qty": 4},
        ],
    }
    (root / "order.json").write_text(json.dumps(document, indent=2), encoding="utf-8")

    # Only the fields that matter -- the tolerant golden file.
    (root / "order.expected.json").write_text(
        json.dumps({"status": "paid", "items": [{"sku": "W-2"}]}), encoding="utf-8"
    )

    (root / "order.schema.json").write_text(
        json.dumps(
            {
                "type": "object",
                "required": ["order_id", "status", "items"],
                "properties": {
                    "order_id": {"type": "string"},
                    "status": {"enum": ["paid", "pending", "void"]},
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "required": ["sku", "price"],
                            "properties": {
                                "sku": {"type": "string"},
                                "price": {"type": "number", "exclusiveMinimum": 0},
                            },
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    (root / "broken.json").write_text('{"order_id": ', encoding="utf-8")

    # A JSON array where some records violate the item schema, for mode="ratio".
    (root / "records.json").write_text(
        json.dumps(
            [
                {"sku": "A", "price": 1.0},
                {"sku": "B", "price": 2.0},
                {"sku": "C", "price": -5.0},
                {"price": 3.0},
            ]
        ),
        encoding="utf-8",
    )
    (root / "record.schema.json").write_text(
        json.dumps(
            {
                "type": "object",
                "required": ["sku", "price"],
                "properties": {
                    "sku": {"type": "string"},
                    "price": {"type": "number", "exclusiveMinimum": 0},
                },
            }
        ),
        encoding="utf-8",
    )


def _write_sqlite(root: Path) -> None:
    path = root / "app.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE orders (id TEXT PRIMARY KEY, region TEXT, total REAL)"
        )
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [
                ("A-1001", "North", 1200.50),
                ("A-1002", "South", 980.00),
                ("A-1003", "East", 1500.00),
            ],
        )

    with (root / "orders.expected.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["region", "total"])
        writer.writerows([["East", "1500"], ["North", "1200.5"], ["South", "980"]])


def _write_images(root: Path) -> None:
    from PIL import Image, ImageDraw

    chart = Image.new("RGB", (200, 120), "white")
    draw = ImageDraw.Draw(chart)
    draw.rectangle([20, 60, 60, 110], fill="steelblue")
    draw.rectangle([80, 30, 120, 110], fill="steelblue")
    draw.rectangle([140, 80, 180, 110], fill="steelblue")
    chart.save(root / "chart.png")
    chart.save(root / "chart.reference.png")

    Image.new("RGB", (200, 120), "white").save(root / "blank.png")


def _write_ical(root: Path) -> None:
    (root / "schedule.ics").write_text(
        "\r\n".join(
            [
                "BEGIN:VCALENDAR",
                "VERSION:2.0",
                "PRODID:-//ge-criteria//test//EN",
                "BEGIN:VEVENT",
                "UID:1@example.com",
                "DTSTAMP:20260401T090000Z",
                "DTSTART:20260401T090000Z",
                "SUMMARY:Standup",
                "LOCATION:Room A",
                "END:VEVENT",
                "BEGIN:VEVENT",
                "UID:2@example.com",
                "DTSTAMP:20260401T140000Z",
                "DTSTART:20260401T140000Z",
                "SUMMARY:Quarterly Review",
                "LOCATION:Room B",
                "END:VEVENT",
                "END:VCALENDAR",
                "",
            ]
        ),
        encoding="utf-8",
    )
