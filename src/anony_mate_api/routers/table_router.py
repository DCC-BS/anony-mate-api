"""Endpoints that read a table file, redact the columns picked in it, and write the reviewed cells back.

A table goes through three tasks, each collected through the task endpoints:
its layout, for the user to pick the columns; the detections in those columns,
for a review; and the file with the reviewed cells written into it.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated

from dcc_backend_common.fastapi_error_handling import ApiErrorException
from dcc_backend_common.logger import get_logger
from dcc_backend_common.usage_tracking import UsageTrackingService
from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Request, UploadFile, status

from anony_mate_api.container import Container
from anony_mate_api.models.error_codes import INVALID_MIME_TYPE
from anony_mate_api.models.table_models import TableReadOptions, TableRedactOptions, TableRedactOutput, TableWriteInput
from anony_mate_api.models.tasks import TaskAccepted
from anony_mate_api.routers._submission import client_key, submit_response, usage_user_id
from anony_mate_api.routers.redact_router import _submit, json_form, json_form_openapi
from anony_mate_api.services.document_conversion_service import DocumentConversionService
from anony_mate_api.services.table_service import TABLE_SUFFIXES, TableService, table_suffix
from anony_mate_api.services.task_store import DEFAULT_LANE, TaskData, TaskStore

logger = get_logger("table_router")


async def _read_table(document_conversion_service: DocumentConversionService, file: UploadFile) -> tuple[bytes, str]:
    """Read an upload within the size limit, refusing a file that is not read as a table.

    Raises:
        ApiErrorException: If the upload is too large or has no table suffix.
    """
    content, filename = await document_conversion_service.read_upload(file)
    if table_suffix(filename) is None:
        raise ApiErrorException({
            "errorId": INVALID_MIME_TYPE,
            "status": status.HTTP_400_BAD_REQUEST,
            "debugMessage": f"Only {', '.join(sorted(TABLE_SUFFIXES))} files are read as tables, not {filename}",
        })
    return content, filename


def _file_type(file: UploadFile) -> str:
    """The upload's suffix without the dot, for usage events: its name is the user's."""
    return Path(file.filename or "").suffix.lower().lstrip(".")


def _running[T](work: Callable[[], Awaitable[T]]) -> Callable[[TaskData], Awaitable[T]]:
    """A job that says it is running, then does work that reports nothing more."""

    async def run(task: TaskData) -> T:
        task.status = "running"
        task.touch()
        return await work()

    return run


@inject
def create_router(
    document_conversion_service: DocumentConversionService = Provide[Container.document_conversion_service],
    table_service: TableService = Provide[Container.table_service],
    task_store: TaskStore = Provide[Container.task_store],
    usage_tracking_service: UsageTrackingService = Provide[Container.usage_tracking_service],
) -> APIRouter:
    logger.info("Creating table router")
    router: APIRouter = APIRouter(prefix="/anonymize/table", tags=["anonymize"])

    @router.post(
        "/layout/async",
        summary="Read table file (async)",
        status_code=202,
        openapi_extra=json_form_openapi(
            TableReadOptions,
            "How to read the file, JSON encoded — see [`TableReadOptions`](#/schemas/TableReadOptions)",
            "{}",
        ),
        responses=submit_response("the file's sheets and columns ([`TableLayout`](#/schemas/TableLayout))"),
    )
    async def table_layout_async(
        file: UploadFile,
        options: Annotated[
            TableReadOptions,
            json_form(
                TableReadOptions,
                "How to read the file, JSON encoded — see [`TableReadOptions`](#/schemas/TableReadOptions)",
            ),
        ],
        request: Request,
    ) -> TaskAccepted:
        """Read a table file (.csv, .xlsx, .xlsm, .xls, .parquet) for the columns to redact.

        Every sheet is read as it stands: the first row is the header, every row
        below it a record. The answer lists each sheet's columns with a few of
        their values, and the separator a CSV was read with — send another as
        `delimiter` to read it again. Pick the columns from it and send them to
        `POST /anonymize/table/async`."""
        # Logged on receipt, before the queue can refuse it: see usage_user_id.
        usage_tracking_service.log_event(
            "anonymize.table_layout",
            usage_user_id(request),
            file_size=file.size,
            file_type=_file_type(file),
        )
        content, filename = await _read_table(document_conversion_service, file)
        return _submit(
            task_store,
            _running(lambda: table_service.layout(content, filename, options.delimiter)),
            DEFAULT_LANE,
            client_key(request),
            len(content),
        )

    @router.post(
        "/async",
        summary="Anonymize table columns (async)",
        status_code=202,
        openapi_extra=json_form_openapi(
            TableRedactOptions,
            "The columns and settings, JSON encoded — see [`TableRedactOptions`](#/schemas/TableRedactOptions)",
            '{"entity_types": ["person", "ort"], "columns": [{"sheet": "CSV", "index": 0, "entity": "person"},'
            ' {"sheet": "CSV", "index": 3}]}',
        ),
        responses=submit_response(
            "the picked columns with their values and every detection in them"
            " ([`TableRedactOutput`](#/schemas/TableRedactOutput))"
        ),
    )
    async def redact_table_async(
        file: UploadFile,
        options: Annotated[
            TableRedactOptions,
            json_form(
                TableRedactOptions,
                "The columns and settings, JSON encoded — see [`TableRedactOptions`](#/schemas/TableRedactOptions)",
            ),
        ],
        request: Request,
    ) -> TaskAccepted:
        """Detect what is to be redacted in the picked columns of a table file.

        A column sent with an `entity` is that entity in every cell and is
        replaced as a whole; a column without is free text, scanned cell by cell
        for the entity types as `POST /anonymize/` scans a text. The answer
        carries the picked columns' values and every detection with its cell,
        for a review; `POST /anonymize/table/write/async` writes the reviewed
        cells into the file."""
        logger.info("Queueing table redaction", filename=file.filename, columns=len(options.columns))
        usage_tracking_service.log_event(
            "anonymize.table",
            usage_user_id(request),
            file_size=file.size,
            file_type=_file_type(file),
            column_count=len(options.columns),
            entity_column_count=sum(column.entity is not None for column in options.columns),
            entity_type_count=len(options.entity_types),
            # Words from the user's documents: only their number is logged.
            blacklist_count=len(options.blacklist),
            threshold=options.threshold,
        )
        content, filename = await _read_table(document_conversion_service, file)

        async def run(task: TaskData) -> TableRedactOutput:
            def report(progress: float | None) -> None:
                task.progress = progress
                task.touch()

            task.status = "running"
            task.touch()
            return await table_service.redact(content, filename, options, report)

        return _submit(task_store, run, "redact", client_key(request), len(content))

    @router.post(
        "/write/async",
        summary="Write reviewed table cells (async)",
        status_code=202,
        openapi_extra=json_form_openapi(
            TableWriteInput,
            "The cells to write, JSON encoded — see [`TableWriteInput`](#/schemas/TableWriteInput)",
            '{"format": "original", "cells": [{"sheet": "CSV", "row": 1, "column": 0, "text": "Person-1"}]}',
        ),
        responses=submit_response(
            "the table file itself, named `<name>.anonymisiert.<suffix>` — in its own format (a legacy .xls as"
            " .xlsx), or as CSV (several sheets as a ZIP of CSVs)"
        ),
    )
    async def write_table_async(
        file: UploadFile,
        options: Annotated[
            TableWriteInput,
            json_form(
                TableWriteInput,
                "The cells to write, JSON encoded — see [`TableWriteInput`](#/schemas/TableWriteInput)",
            ),
        ],
        request: Request,
    ) -> TaskAccepted:
        """Write reviewed cells into a table file.

        Only the cells sent change; everything else in the file stays as it is."""
        usage_tracking_service.log_event(
            "anonymize.table_write",
            usage_user_id(request),
            file_size=file.size,
            file_type=_file_type(file),
            output_format=options.format,
            cell_count=len(options.cells),
        )
        content, filename = await _read_table(document_conversion_service, file)
        return _submit(
            task_store,
            _running(lambda: table_service.write(content, filename, options)),
            DEFAULT_LANE,
            client_key(request),
            len(content),
        )

    logger.info("table router configured")
    return router
