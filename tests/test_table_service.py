import asyncio
import datetime
import io
import json
import re
import zipfile
from collections import defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from openpyxl.styles import Font

from anony_mate_api.models.table_models import (
    TableCellText,
    TableColumnChoice,
    TableRedactOptions,
    TableWriteInput,
)
from anony_mate_api.services import table_service
from anony_mate_api.services.redact_service import RedactService
from anony_mate_api.services.table_service import TableService
from anony_mate_api.utils.app_config import AppConfig

#: What the stand-in for Gliner finds, wherever it stands in a text.
KNOWN = {"Hans Frei": "person", "Anna Wolf": "person", "Basel": "ort"}

CSV = "Name;PLZ;Notiz\r\nHans Frei;0400;Rückruf aus Basel\r\nAnna Wolf;4051;\r\n"


def _gliner(request: httpx.Request) -> httpx.Response:
    lines = []
    for text in json.loads(request.content)["texts"]:
        entities = defaultdict(list)
        for mention, label in KNOWN.items():
            for match in re.finditer(re.escape(mention), text):
                entities[label].append({
                    "text": mention,
                    "start": match.start(),
                    "end": match.end(),
                    "confidence": 0.99,
                })
        lines.append(json.dumps({"entities": entities}))
    return httpx.Response(200, content="\n".join(lines))


def _run[T](work: Callable[[TableService], Awaitable[T]]) -> T:
    async def scenario() -> T:
        redact_service = RedactService(AppConfig.from_env(), transport=httpx.MockTransport(_gliner))
        try:
            return await work(TableService(redact_service))
        finally:
            await redact_service.close()

    return asyncio.run(scenario())


def _workbook() -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Kunden"
    sheet.append(["Name", "Betrag", "Datum"])
    sheet.append(["Hans Frei", 1234.5, datetime.datetime(1980, 5, 17)])
    sheet.append(["Anna Wolf", 12.0, None])
    sheet["A1"].font = Font(bold=True)
    workbook.create_sheet("Notizen").append(["Notiz"])
    workbook["Notizen"].append(["Anruf von Anna Wolf aus Basel"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def test_layout_finds_the_csv_separator_and_the_columns() -> None:
    layout = _run(lambda tables: tables.layout(CSV.encode("cp1252"), "kunden.csv"))

    assert layout.delimiter == ";"
    (sheet,) = layout.sheets
    assert sheet.rows == 2
    assert [(column.header, column.samples) for column in sheet.columns] == [
        ("Name", ["Hans Frei", "Anna Wolf"]),
        ("PLZ", ["0400", "4051"]),
        ("Notiz", ["Rückruf aus Basel"]),
    ]


def test_layout_reads_every_sheet_of_a_workbook_as_it_reads_in_excel() -> None:
    layout = _run(lambda tables: tables.layout(_workbook(), "kunden.xlsx"))

    assert [sheet.name for sheet in layout.sheets] == ["Kunden", "Notizen"]
    assert [column.samples for column in layout.sheets[0].columns] == [
        ["Hans Frei", "Anna Wolf"],
        ["1234.5", "12"],
        ["1980-05-17"],
    ]


def test_redact_replaces_an_entity_column_whole_and_scans_free_text() -> None:
    options = TableRedactOptions(
        entity_types=["person", "ort"],
        columns=[
            TableColumnChoice(sheet="CSV", index=1, entity="plz"),
            TableColumnChoice(sheet="CSV", index=2),
        ],
    )

    result = _run(lambda tables: tables.redact(CSV.encode("cp1252"), "kunden.csv", options))

    assert [(column.header, column.values) for column in result.columns] == [
        ("PLZ", ["0400", "4051"]),
        ("Notiz", ["Rückruf aus Basel", ""]),
    ]
    assert [(e.row, e.column, e.label, e.text, e.start, e.end) for e in result.entities] == [
        (1, 1, "plz", "0400", 0, 4),
        (2, 1, "plz", "4051", 0, 4),
        (1, 2, "ort", "Basel", 12, 17),
    ]


def test_csv_is_written_back_with_its_encoding_separator_and_line_endings() -> None:
    payload = TableWriteInput(cells=[TableCellText(sheet="CSV", row=1, column=2, text="Rückruf aus Ort-1")])

    written = _run(lambda tables: tables.write(CSV.encode("cp1252"), "kunden.csv", payload))

    assert written.filename == "kunden.anonymisiert.csv"
    assert written.content.decode("cp1252") == CSV.replace("aus Basel", "aus Ort-1")


def test_xlsx_changes_only_the_cells_written() -> None:
    payload = TableWriteInput(cells=[TableCellText(sheet="Kunden", row=1, column=0, text="Person-1")])

    written = _run(lambda tables: tables.write(_workbook(), "kunden.xlsx", payload))

    workbook = openpyxl.load_workbook(io.BytesIO(written.content))
    assert list(workbook["Kunden"].values)[:2] == [
        ("Name", "Betrag", "Datum"),
        ("Person-1", 1234.5, datetime.datetime(1980, 5, 17)),
    ]
    assert workbook["Kunden"]["A1"].font.b
    assert workbook["Notizen"]["A2"].value == "Anruf von Anna Wolf aus Basel"


def test_a_workbook_as_csv_is_one_csv_per_sheet() -> None:
    payload = TableWriteInput(
        format="csv", cells=[TableCellText(sheet="Notizen", row=1, column=0, text="Anruf von Person-2")]
    )

    written = _run(lambda tables: tables.write(_workbook(), "kunden.xlsx", payload))

    assert written.filename == "kunden.anonymisiert.zip"
    with zipfile.ZipFile(io.BytesIO(written.content)) as archive:
        assert archive.namelist() == ["kunden.anonymisiert.Kunden.csv", "kunden.anonymisiert.Notizen.csv"]
        assert archive.read("kunden.anonymisiert.Notizen.csv").decode("utf-8-sig") == (
            "Notiz\r\nAnruf von Person-2\r\n"
        )


def test_xls_comes_back_as_xlsx_with_its_dates_and_numbers() -> None:
    content = (Path(__file__).parent / "data" / "personen.xls").read_bytes()
    payload = TableWriteInput(cells=[TableCellText(sheet="Personen", row=1, column=0, text="Person-1")])

    written = _run(lambda tables: tables.write(content, "personen.xls", payload))

    assert written.filename == "personen.anonymisiert.xlsx"
    rows = list(openpyxl.load_workbook(io.BytesIO(written.content))["Personen"].values)
    assert rows[1] == ("Person-1", datetime.datetime(1980, 5, 17), 1234.5, True)


def test_parquet_keeps_its_schema_where_no_column_had_to_become_text() -> None:
    table = pa.table({
        "name": pa.array(["Hans Frei", None], pa.large_string()),
        "plz": pa.array([4051, 4058], pa.int32()),
        "jahr": pa.array([1980, 1990], pa.int64()),
    }).replace_schema_metadata({"source": "test"})
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    payload = TableWriteInput(
        cells=[
            TableCellText(sheet="Parquet", row=1, column=0, text="Person-1"),
            TableCellText(sheet="Parquet", row=2, column=1, text="PLZ-2"),
        ]
    )

    written = _run(lambda tables: tables.write(buffer.getvalue(), "kunden.parquet", payload))

    result = pq.read_table(io.BytesIO(written.content))
    assert result.schema.metadata == table.schema.metadata
    assert result.schema.field("name").type == pa.large_string()
    assert result.schema.field("plz").type == pa.string()
    assert result.schema.field("jahr").type == pa.int64()
    assert result.column("name").to_pylist() == ["Person-1", None]
    assert result.column("plz").to_pylist() == ["4051", "PLZ-2"]


def test_a_cell_outside_the_file_is_refused() -> None:
    for cell in (
        TableCellText(sheet="CSV", row=3, column=0, text="x"),
        TableCellText(sheet="CSV", row=1, column=3, text="x"),
        TableCellText(sheet="Kunden", row=1, column=0, text="x"),
    ):
        payload = TableWriteInput(cells=[cell])
        with pytest.raises(ValueError, match="No cell"):
            _run(lambda tables, payload=payload: tables.write(CSV.encode("cp1252"), "kunden.csv", payload))


def test_a_csv_says_the_charset_it_was_written_in() -> None:
    written = _run(lambda tables: tables.write(CSV.encode("cp1252"), "kunden.csv", TableWriteInput(cells=[])))

    assert written.media_type == "text/csv; charset=windows-1252"


def test_text_that_starts_with_an_equals_sign_is_written_as_text_not_as_a_formula() -> None:
    payload = TableWriteInput(cells=[TableCellText(sheet="Kunden", row=1, column=0, text='=HYPERLINK("http://x")')])

    written = _run(lambda tables: tables.write(_workbook(), "kunden.xlsx", payload))

    cell = openpyxl.load_workbook(io.BytesIO(written.content))["Kunden"]["A2"]
    assert cell.data_type == "s"
    assert cell.value == '=HYPERLINK("http://x")'


def test_a_table_past_the_cell_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(table_service, "MAX_CELLS", 8)

    with pytest.raises(ValueError, match="more than 8 cells"):
        _run(lambda tables: tables.layout(_workbook(), "kunden.xlsx"))


def test_a_workbook_that_unpacks_past_the_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    workbook = _workbook()
    with zipfile.ZipFile(io.BytesIO(workbook)) as archive:
        unpacked = sum(entry.file_size for entry in archive.infolist())
    monkeypatch.setattr(table_service, "MAX_UNPACKED_BYTES", unpacked - 1)

    with pytest.raises(ValueError, match="unpacks to more than"):
        _run(lambda tables: tables.layout(workbook, "kunden.xlsx"))


def test_a_parquet_file_that_unpacks_past_the_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = io.BytesIO()
    pq.write_table(pa.table({"name": ["Hans Frei" * 1000] * 100}), buffer, compression="zstd")
    monkeypatch.setattr(table_service, "MAX_UNPACKED_BYTES", len(buffer.getvalue()) * 2)

    with pytest.raises(ValueError, match="unpacks to more than"):
        _run(lambda tables: tables.layout(buffer.getvalue(), "kunden.parquet"))


def test_a_sheet_name_cannot_lead_out_of_the_folder_a_zip_is_unpacked_into() -> None:
    workbook = openpyxl.Workbook()
    workbook.active.title = "Daten"
    workbook.active.append(["A"])
    workbook.create_sheet("..").append(["B"])
    buffer = io.BytesIO()
    workbook.save(buffer)

    written = _run(lambda tables: tables.write(buffer.getvalue(), "x.xlsx", TableWriteInput(format="csv", cells=[])))

    with zipfile.ZipFile(io.BytesIO(written.content)) as archive:
        assert archive.namelist() == ["x.anonymisiert.Daten.csv", "x.anonymisiert.__.csv"]


def test_a_legacy_workbook_keeps_text_that_starts_with_an_equals_sign_as_text() -> None:
    content = (Path(__file__).parent / "data" / "personen.xls").read_bytes()
    payload = TableWriteInput(cells=[TableCellText(sheet="Personen", row=1, column=0, text="=1+1")])

    written = _run(lambda tables: tables.write(content, "personen.xls", payload))

    cell = openpyxl.load_workbook(io.BytesIO(written.content))["Personen"]["A2"]
    assert (cell.data_type, cell.value) == ("s", "=1+1")
