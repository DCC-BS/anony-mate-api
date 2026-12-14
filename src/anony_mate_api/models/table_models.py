"""The models of the table endpoints: what a table file holds, what to redact in it, what comes back.

A table file is read as plain sheets: the first row names the columns, every
row below it is a record. Rows are counted from the header, which is row 0, so
the first record is row 1. Columns are counted from 0.
"""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from anony_mate_api.models.redact_models import Entity, RedactionSettings


class TableReadOptions(BaseModel):
    """How to read a table file."""

    delimiter: str | None = Field(
        default=None,
        description="Separator of a CSV file; detected from the file when not given",
        min_length=1,
        max_length=1,
    )


class TableColumn(BaseModel):
    """One column of a sheet, as the user picks it."""

    index: int = Field(description="Position of the column, from 0")
    header: str = Field(description="Text of the column's header cell; empty when it has none")
    samples: list[str] = Field(description="The first few values of the column that are not empty")


class TableSheet(BaseModel):
    """One sheet of a table file."""

    name: str = Field(description="Name of the sheet; a CSV or Parquet file has one, named after its format")
    rows: int = Field(description="Number of records below the header row")
    columns: list[TableColumn]


class TableLayout(BaseModel):
    """What a table file holds, for the user to pick the columns to redact."""

    delimiter: str | None = Field(description="Separator the CSV was read with; null for other formats")
    sheets: list[TableSheet] = Field(description="The sheets that hold anything, in file order")


class TableColumnChoice(BaseModel):
    """A column to redact, and how."""

    sheet: str = Field(description="Name of the sheet the column stands on")
    index: int = Field(description="Position of the column, from 0", ge=0)
    entity: str | None = Field(
        default=None,
        description=(
            "Label every value of the column is, replaced as a whole (e.g. `person`);"
            " null to detect the entity types inside each value as free text"
        ),
    )


class TableRedactOptions(RedactionSettings):
    """The settings of a table redaction: the columns, and the detection settings for the free-text ones."""

    delimiter: str | None = Field(default=None, description="Separator of a CSV file, as the layout reported it")
    columns: list[TableColumnChoice] = Field(description="The columns to redact", min_length=1)


class TableEntity(Entity):
    """A detection in one cell; `start` and `end` count within the cell's text."""

    sheet: str = Field(description="Name of the sheet the cell stands on")
    row: int = Field(description="Row of the cell, the header being row 0")
    column: int = Field(description="Column of the cell, from 0")


class TableColumnOutput(BaseModel):
    """One redacted column with every value it holds, for the review."""

    sheet: str
    index: int
    header: str
    entity: str | None = Field(description="Label the column was replaced as a whole as; null for free text")
    values: list[str] = Field(description="The column's values from row 1 on; empty where a cell is empty")


class TableRedactOutput(BaseModel):
    """The redacted columns and every detection in them."""

    columns: list[TableColumnOutput]
    entities: list[TableEntity]


class TableCellText(BaseModel):
    """The new text of one cell."""

    sheet: str
    row: int = Field(ge=1, description="Row of the cell; the header row 0 is never written")
    column: int = Field(ge=0)
    text: str


class TableWriteInput(BaseModel):
    """The reviewed cells, to write into the table file."""

    delimiter: str | None = Field(default=None, description="Separator of a CSV file, as the layout reported it")
    format: Literal["original", "csv"] = Field(
        default="original",
        description=(
            "`original` writes the file's own format (a legacy .xls as .xlsx);"
            " `csv` writes CSV, one file per sheet in a ZIP when there are several"
        ),
    )
    cells: list[TableCellText] = Field(description="The cells to change; every other cell stays as it is")


@dataclass(frozen=True)
class TableFile:
    """A written table file; served as the file itself, not as JSON."""

    filename: str
    content: bytes
    media_type: str
