"""Table files (CSV, Excel, Parquet) read as plain sheets, redacted by column, written back.

A sheet is read as it stands from its first cell: the first row is the header,
every row below it a record. Nothing is guessed about where a table starts or
which column holds what; the caller picks the columns from the layout and says
for each whether it is free text to scan or one entity type throughout.

Writing changes only the cells it is given. The file keeps its own format, so
styles, formulas and column types elsewhere stay; a legacy .xls comes back as
.xlsx, which nothing writes the old format for any more.
"""

import asyncio
import codecs
import csv
import datetime
import io
import re
import zipfile
from collections.abc import Callable, Iterable
from itertools import islice
from pathlib import Path

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import xlrd
from dcc_backend_common.logger import get_logger
from openpyxl.cell import WriteOnlyCell
from openpyxl.worksheet._write_only import WriteOnlyWorksheet

from anony_mate_api.models.redact_models import RedactBatchInput, RedactionSettings, RedactOutput
from anony_mate_api.models.table_models import (
    TableColumn,
    TableColumnOutput,
    TableEntity,
    TableFile,
    TableLayout,
    TableRedactOptions,
    TableRedactOutput,
    TableSheet,
    TableWriteInput,
)
from anony_mate_api.services.redact_service import RedactService

logger = get_logger("table_service")

#: The cells of one sheet as text, header row first; empty where a cell is empty.
Grid = list[list[str]]
#: The new text of each changed cell, by sheet, then by row and column.
Changes = dict[str, dict[tuple[int, int], str]]

#: Texts per detection call: each call is answered whole, so a big table goes in parts.
BATCH_SIZE = 64
#: Values shown per column in the layout, enough to tell what a column holds.
SAMPLES = 3
#: Cells a table file may hold. A workbook is a ZIP, so a small upload can unpack
#: to millions of cells; past this it is refused rather than read into memory.
MAX_CELLS = 2_000_000
#: Bytes a workbook or Parquet file may unpack to. The cells are only counted as
#: they are read, and a few long strings can unpack to gigabytes before that.
MAX_UNPACKED_BYTES = 512 * 1024 * 1024
#: The separators a CSV is looked for with.
DELIMITERS = ",;\t|"

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
#: Per file suffix: the suffix and media type it is written back with.
FORMATS: dict[str, tuple[str, str]] = {
    ".csv": (".csv", "text/csv"),
    ".xlsx": (".xlsx", XLSX),
    ".xlsm": (".xlsm", "application/vnd.ms-excel.sheet.macroEnabled.12"),
    ".xls": (".xlsx", XLSX),
    ".parquet": (".parquet", "application/vnd.apache.parquet"),
}
#: The file suffixes read as tables.
TABLE_SUFFIXES = frozenset(FORMATS)
#: The media types a written table comes back as.
TABLE_MEDIA_TYPES = frozenset({media_type for _, media_type in FORMATS.values()} | {"application/zip"})


def _text(value: object) -> str:
    """A cell's value as it reads in the sheet: whole numbers without `.0`, dates without midnight."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime.datetime):
        return value.date().isoformat() if value.time() == datetime.time() else value.isoformat(sep=" ")
    if isinstance(value, datetime.date | datetime.time):
        return value.isoformat()
    return str(value)


def _refuse_past_limit(cells: int, limit: int | None = None) -> None:
    """Refuse a table that holds more cells than the limit, `MAX_CELLS` unless given.

    Raises:
        ValueError: If it does.
    """
    if cells > (MAX_CELLS if limit is None else limit):
        raise ValueError(f"The table holds more than {MAX_CELLS:,} cells")


def _within_limit(rows: Iterable[list[str]], limit: int | None = None) -> list[list[str]]:
    """Collect rows, stopping as soon as they hold more cells than the limit, `MAX_CELLS` unless given.

    Raises:
        ValueError: If they do.
    """
    collected: list[list[str]] = []
    cells = 0
    for row in rows:
        cells += len(row)
        _refuse_past_limit(cells, limit)
        collected.append(row)
    return collected


def _tidy(rows: list[list[str]]) -> Grid:
    """Drop empty rows at the end and give every row the same width."""
    while rows and not any(cell.strip() for cell in rows[-1]):
        rows.pop()
    width = max((max((c + 1 for c, cell in enumerate(row) if cell.strip()), default=0) for row in rows), default=0)
    return [(row + [""] * width)[:width] for row in rows]


def _decode(content: bytes) -> tuple[str, str]:
    """A CSV's text and the encoding it was saved in."""
    encoding = "utf-8-sig" if content.startswith(codecs.BOM_UTF8) else "utf-8"
    try:
        return content.decode(encoding), encoding
    except UnicodeDecodeError:
        # Excel on Windows saves CSV in cp1252.
        return content.decode("cp1252"), "cp1252"


def _csv_charset(content: bytes) -> str:
    """The charset a CSV is written back in, as a media type names it."""
    return {"utf-8-sig": "utf-8", "cp1252": "windows-1252"}.get(_decode(content)[1], "utf-8")


def _csv_rows(content: bytes, delimiter: str | None) -> tuple[list[list[str]], str, str, str]:
    """A CSV's rows, with the separator, encoding and line ending it was written with."""
    text, encoding = _decode(content)
    if delimiter is None:
        try:
            delimiter = csv.Sniffer().sniff(text[:65536], delimiters=DELIMITERS).delimiter
        except csv.Error:
            # A single column has no separator to find.
            delimiter = ","
    line_ending = "\r\n" if "\r\n" in text else "\n"
    rows = _within_limit(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    return rows, delimiter, encoding, line_ending


def _xls_value(cell: xlrd.sheet.Cell, datemode: int) -> object:
    """A legacy cell's value as openpyxl writes it: a date as a date, not as a day number."""
    if cell.ctype == xlrd.XL_CELL_DATE:
        return xlrd.xldate_as_datetime(cell.value, datemode)
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
        return None
    return cell.value


def _refuse_unpacking_past_limit(content: bytes, suffix: str) -> None:
    """Refuse a workbook or Parquet file that declares more than `MAX_UNPACKED_BYTES` unpacked.

    The sizes are the ones the file declares: a ZIP entry stops at its declared size, and
    Parquet allocates by its pages' declared sizes, so neither unpacks past them.

    Raises:
        ValueError: If it does.
    """
    if suffix in (".xlsx", ".xlsm"):
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            unpacked = sum(entry.file_size for entry in archive.infolist())
    elif suffix == ".parquet":
        metadata = pq.ParquetFile(io.BytesIO(content)).metadata
        unpacked = sum(metadata.row_group(index).total_byte_size for index in range(metadata.num_row_groups))
    else:
        return
    if unpacked > MAX_UNPACKED_BYTES:
        raise ValueError(f"The table unpacks to more than {MAX_UNPACKED_BYTES:,} bytes")


def _read(content: bytes, suffix: str, delimiter: str | None) -> tuple[dict[str, Grid], str | None]:
    """Every sheet of a table file as text, and the separator a CSV was read with."""
    _refuse_unpacking_past_limit(content, suffix)
    if suffix == ".csv":
        rows, delimiter, _, _ = _csv_rows(content, delimiter)
        return {"CSV": _tidy(rows)}, delimiter
    if suffix in (".xlsx", ".xlsm"):
        # The values Excel last calculated, not the formulas behind them.
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            # The size each sheet declares, read without its cells: an honest big one is
            # refused at once. A file that understates it still stops at the count below.
            _refuse_past_limit(sum((sheet.max_row or 0) * (sheet.max_column or 0) for sheet in workbook.worksheets))
            sheets: dict[str, Grid] = {}
            left = MAX_CELLS
            for sheet in workbook.worksheets:
                rows = _within_limit(
                    ([_text(value) for value in row] for row in sheet.iter_rows(values_only=True)), left
                )
                left -= sum(map(len, rows))
                sheets[sheet.title] = _tidy(rows)
            return sheets, None
        finally:
            workbook.close()
    if suffix == ".xls":
        book = xlrd.open_workbook(file_contents=content)
        _refuse_past_limit(sum(sheet.nrows * sheet.ncols for sheet in book.sheets()))
        return {
            sheet.name: _tidy([
                [_text(_xls_value(cell, book.datemode)) for cell in sheet.row(r)] for r in range(sheet.nrows)
            ])
            for sheet in book.sheets()
        }, None
    metadata = pq.ParquetFile(io.BytesIO(content)).metadata
    _refuse_past_limit(metadata.num_rows * metadata.num_columns)
    table = pq.read_table(io.BytesIO(content))
    values = [[_text(value) for value in column.to_pylist()] for column in table.columns]
    return {"Parquet": [table.column_names, *(list(row) for row in zip(*values, strict=True))]}, None


def _write_csv(content: bytes, changes: Changes, delimiter: str | None) -> bytes:
    """Write the changes into a CSV with its own encoding, separator and line endings."""
    rows, delimiter, encoding, line_ending = _csv_rows(content, delimiter)
    for (r, c), text in changes.get("CSV", {}).items():
        rows[r].extend([""] * (c + 1 - len(rows[r])))
        rows[r][c] = text
    out = io.StringIO(newline="")
    csv.writer(out, delimiter=delimiter, lineterminator=line_ending).writerows(rows)
    return out.getvalue().encode(encoding)


def _write_xlsx(content: bytes, changes: Changes, keep_vba: bool) -> bytes:
    """Write the changes into a workbook in place, so its styles, formulas and macros stay."""
    workbook = openpyxl.load_workbook(io.BytesIO(content), keep_vba=keep_vba)
    for name, cells in changes.items():
        sheet = workbook[name]
        for (r, c), text in cells.items():
            cell = sheet.cell(row=r + 1, column=c + 1)
            cell.value = text
            # Text, even where it starts with "=": openpyxl would make it a formula.
            cell.data_type = "s"
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def _as_text(sheet: WriteOnlyWorksheet, value: object) -> object:
    """A value to append as it stands: text that starts with "=" stays text, not a formula."""
    if isinstance(value, str) and value.startswith("="):
        cell = WriteOnlyCell(sheet, value)
        cell.data_type = "s"
        return cell
    return value


def _write_xls(content: bytes, changes: Changes) -> bytes:
    """Write a legacy workbook with the changes as .xlsx, its dates and numbers kept as such."""
    book = xlrd.open_workbook(file_contents=content)
    workbook = openpyxl.Workbook(write_only=True)
    for sheet in book.sheets():
        by_row: dict[int, dict[int, str]] = {}
        for (r, c), text in changes.get(sheet.name, {}).items():
            by_row.setdefault(r, {})[c] = text
        out = workbook.create_sheet(sheet.name)
        for r in range(sheet.nrows):
            row = [_xls_value(cell, book.datemode) for cell in sheet.row(r)]
            for c, text in by_row.get(r, {}).items():
                row.extend([None] * (c + 1 - len(row)))
                row[c] = text
            out.append([_as_text(out, value) for value in row])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _write_parquet(content: bytes, changes: Changes) -> bytes:
    """Write the changes into a Parquet table; a changed column that held no text becomes a text column."""
    table = pq.read_table(io.BytesIO(content))
    by_column: dict[int, dict[int, str]] = {}
    for (r, c), text in changes.get("Parquet", {}).items():
        by_column.setdefault(c, {})[r - 1] = text
    for c, cells in by_column.items():
        field = table.schema.field(c)
        is_text = pa.types.is_string(field.type) or pa.types.is_large_string(field.type)
        values = table.column(c).to_pylist()
        if not is_text:
            values = [None if value is None else _text(value) for value in values]
            field = field.with_type(pa.string())
        for r, text in cells.items():
            values[r] = text
        table = table.set_column(c, field, pa.array(values, field.type))
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    return buffer.getvalue()


def _write_original(content: bytes, suffix: str, changes: Changes, delimiter: str | None) -> bytes:
    """Write the changes into the file in its own format."""
    if suffix == ".csv":
        return _write_csv(content, changes, delimiter)
    if suffix in (".xlsx", ".xlsm"):
        return _write_xlsx(content, changes, keep_vba=suffix == ".xlsm")
    if suffix == ".xls":
        return _write_xls(content, changes)
    return _write_parquet(content, changes)


def _csv_of(grid: Grid) -> bytes:
    """One sheet as CSV, with a byte order mark so Excel reads it as UTF-8."""
    out = io.StringIO(newline="")
    csv.writer(out, lineterminator="\r\n").writerows(grid)
    return out.getvalue().encode("utf-8-sig")


def table_suffix(filename: str) -> str | None:
    """The suffix a table file is read by, or None when the file is no table."""
    suffix = Path(filename).suffix.lower()
    return suffix if suffix in TABLE_SUFFIXES else None


class TableService:
    """Reads table files, redacts the columns picked in them, and writes the reviewed cells back."""

    def __init__(self, redact_service: RedactService) -> None:
        self.redact_service = redact_service

    async def layout(self, content: bytes, filename: str, delimiter: str | None = None) -> TableLayout:
        """What a table file holds: its sheets, their columns and a few values of each.

        Args:
            content: The file as uploaded.
            filename: The file's name; its suffix, one of `TABLE_SUFFIXES`, picks the format.
            delimiter: Separator of a CSV; detected when not given.

        Returns:
            The sheets that hold anything, with the separator a CSV was read with.
        """
        sheets, delimiter = await asyncio.to_thread(_read, content, Path(filename).suffix.lower(), delimiter)
        return TableLayout(
            delimiter=delimiter,
            sheets=[
                TableSheet(
                    name=name,
                    rows=len(grid) - 1,
                    columns=[
                        TableColumn(
                            index=c,
                            header=header.strip(),
                            samples=list(islice((row[c] for row in grid[1:] if row[c].strip()), SAMPLES)),
                        )
                        for c, header in enumerate(grid[0])
                    ],
                )
                for name, grid in sheets.items()
                if grid
            ],
        )

    async def redact(
        self,
        content: bytes,
        filename: str,
        options: TableRedactOptions,
        on_progress: Callable[[float | None], None] | None = None,
    ) -> TableRedactOutput:
        """Detect what is to be redacted in the picked columns.

        A column with an entity is that entity in every cell, as a whole. A free-text
        column is scanned for the entity types cell by cell; a value that stands in
        several cells is scanned once.

        Args:
            content: The file as uploaded.
            filename: The file's name; its suffix picks the format.
            options: The columns and the detection settings.
            on_progress: Told the share of values scanned after each detection call.

        Returns:
            The picked columns with their values, and every detection in them.

        Raises:
            ValueError: If a picked sheet or column is not in the file.
        """
        sheets, _ = await asyncio.to_thread(_read, content, Path(filename).suffix.lower(), options.delimiter)

        columns: list[TableColumnOutput] = []
        for choice in options.columns:
            grid = sheets.get(choice.sheet)
            if not grid or choice.index >= len(grid[0]):
                raise ValueError(f"No column {choice.index} on sheet {choice.sheet!r}")
            columns.append(
                TableColumnOutput(
                    sheet=choice.sheet,
                    index=choice.index,
                    header=grid[0][choice.index].strip(),
                    entity=choice.entity,
                    values=[row[choice.index] for row in grid[1:]],
                )
            )

        free_text = sorted({
            value for column in columns if column.entity is None for value in column.values if value.strip()
        })
        found = await self._detect(free_text, options, on_progress)

        entities: list[TableEntity] = []
        for column in columns:
            for row, value in enumerate(column.values, start=1):
                if not value.strip():
                    continue
                cell = {"sheet": column.sheet, "row": row, "column": column.index}
                if column.entity is not None:
                    # The whole value, without the blanks around it.
                    start = len(value) - len(value.lstrip())
                    entities.append(
                        TableEntity(
                            id=f"{column.sheet}:{row}:{column.index}:{start}",
                            text=value.strip(),
                            label=column.entity,
                            confidence=1.0,
                            start=start,
                            end=len(value.rstrip()),
                            **cell,
                        )
                    )
                    continue
                for mentions in found[value].entities.values():
                    entities.extend(
                        TableEntity(
                            **(mention.model_dump() | {"id": f"{column.sheet}:{row}:{column.index}:{mention.start}"}),
                            **cell,
                        )
                        for mention in mentions
                    )

        logger.info("Table scanned", filename=filename, columns=len(columns), detections=len(entities))
        return TableRedactOutput(columns=columns, entities=entities)

    async def write(self, content: bytes, filename: str, payload: TableWriteInput) -> TableFile:
        """Write the reviewed cells into the table file.

        Args:
            content: The file as uploaded.
            filename: The file's name; its suffix picks the format.
            payload: The cells to change and the format to write.

        Returns:
            The file in its own format, or as CSV (several sheets as one ZIP of CSVs).

        Raises:
            ValueError: If a cell is not in the file as it reads: an unknown sheet, the
                header row, or a row or column past its end.
        """
        suffix = Path(filename).suffix.lower()
        stem = f"{Path(filename).stem}.anonymisiert"
        sheets, _ = await asyncio.to_thread(_read, content, suffix, payload.delimiter)
        changes: Changes = {}
        for cell in payload.cells:
            grid = sheets.get(cell.sheet, [])
            if not 1 <= cell.row < len(grid) or not 0 <= cell.column < len(grid[0]):
                raise ValueError(f"No cell at row {cell.row}, column {cell.column} on sheet {cell.sheet!r}")
            changes.setdefault(cell.sheet, {})[cell.row, cell.column] = cell.text

        if payload.format == "original" or suffix == ".csv":
            out_suffix, media_type = FORMATS[suffix]
            if suffix == ".csv":
                # The CSV keeps its encoding, so its media type says which.
                media_type = f"text/csv; charset={_csv_charset(content)}"
            data = await asyncio.to_thread(_write_original, content, suffix, changes, payload.delimiter)
            return TableFile(filename=f"{stem}{out_suffix}", content=data, media_type=media_type)

        for name, cells in changes.items():
            for (r, c), text in cells.items():
                sheets[name][r][c] = text
        sheets = {name: grid for name, grid in sheets.items() if grid}
        if len(sheets) == 1:
            (grid,) = sheets.values()
            return TableFile(filename=f"{stem}.csv", content=_csv_of(grid), media_type="text/csv; charset=utf-8")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, grid in sheets.items():
                # A sheet name comes from the file: it must not lead out of the folder unpacked into.
                safe = re.sub(r"[^\w\- ]", "_", name)
                archive.writestr(f"{stem}.{safe}.csv", _csv_of(grid))
        return TableFile(filename=f"{stem}.zip", content=buffer.getvalue(), media_type="application/zip")

    async def _detect(
        self,
        texts: list[str],
        settings: RedactionSettings,
        on_progress: Callable[[float | None], None] | None,
    ) -> dict[str, RedactOutput]:
        """Scan each text once, in parts, telling the share done after each part."""
        found: dict[str, RedactOutput] = {}
        for start in range(0, len(texts), BATCH_SIZE):
            chunk = texts[start : start + BATCH_SIZE]
            outputs = await self.redact_service.redact_batch(
                RedactBatchInput(
                    texts=chunk,
                    entity_types=settings.entity_types,
                    threshold=settings.threshold,
                    blacklist=settings.blacklist,
                )
            )
            found.update(zip(chunk, outputs, strict=True))
            if on_progress is not None:
                on_progress((start + len(chunk)) / len(texts))
        return found
