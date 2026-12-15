"""Document conversion API router.

Accepts an uploaded document (PDF, DOCX, images, ...) and returns its content as
markdown text, ready to be redacted.
"""

import asyncio

from dcc_backend_common.logger import get_logger
from dcc_backend_common.usage_tracking import UsageTrackingService
from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Request, UploadFile

from anony_mate_api.container import Container
from anony_mate_api.models.conversion import ConversionResult
from anony_mate_api.models.tasks import TaskAccepted
from anony_mate_api.routers._submission import client_key, queue_full_error, submit_response, usage_user_id
from anony_mate_api.services.document_conversion_service import DocumentConversionService
from anony_mate_api.services.task_store import QueueFullError, TaskData, TaskStore

logger = get_logger("conversion_router")


@inject
def create_router(
    document_conversion_service: DocumentConversionService = Provide[Container.document_conversion_service],
    task_store: TaskStore = Provide[Container.task_store],
    usage_tracking_service: UsageTrackingService = Provide[Container.usage_tracking_service],
) -> APIRouter:
    logger.info("Creating conversion router")
    router: APIRouter = APIRouter(prefix="/convert", tags=["convert"])

    @router.post("/doc", summary="Convert document to markdown")
    async def convert(request: Request, file: UploadFile) -> ConversionResult:
        """Convert an uploaded document (PDF, DOCX, images, …) to markdown text.

        The conversion runs while the request is open; if the client
        disconnects it is cancelled. For large documents prefer
        `POST /convert/doc/async`."""
        logger.info("Converting document", filename=file.filename, content_type=file.content_type, size=file.size)
        # Logged on receipt, before the queue can refuse it: see usage_user_id.
        usage_tracking_service.log_event(
            "convert.document",
            usage_user_id(request),
            file_size=file.size,
            content_type=file.content_type,
            async_task=False,
        )

        task = asyncio.create_task(document_conversion_service.convert(file))

        while not task.done():
            await asyncio.sleep(0.1)
            if await request.is_disconnected():
                _ = task.cancel()
                logger.info("Conversion cancelled because the client disconnected", filename=file.filename)
                return ConversionResult(text="")

        return task.result()

    @router.post(
        "/doc/async",
        summary="Convert document (async)",
        status_code=202,
        responses=submit_response(
            "the converted document as markdown text ([`ConversionResult`](#/schemas/ConversionResult))"
        ),
    )
    async def convert_async(file: UploadFile, request: Request) -> TaskAccepted:
        """Convert an uploaded document without waiting for the result.

        Returns a `task_id` (202) for a background job; how to poll and
        collect the result is described under "Tasks and resources" in the
        overview. The conversion has no fraction, only started/pending and
        the queue position."""
        logger.info("Queueing document conversion", filename=file.filename, size=file.size)
        usage_tracking_service.log_event(
            "convert.document",
            usage_user_id(request),
            file_size=file.size,
            content_type=file.content_type,
            async_task=True,
        )

        # The upload is consumed here: the request body is gone by the time the
        # background task runs.
        content, filename, content_type = await document_conversion_service.prepare_upload(file)

        async def run(task: TaskData) -> ConversionResult:
            def report(docling_status: str, queue_position: int | None) -> None:
                # One task is one document, so there is no fraction to report;
                # what a caller can use is whether docling has started on it,
                # and how many documents are still ahead of it if it has not.
                task.status = "running" if docling_status == "started" else "pending"
                task.queue_position = queue_position
                task.touch()

            return await document_conversion_service.convert(
                content,
                filename=filename,
                content_type=content_type,
                on_status=report,
            )

        try:
            task = task_store.submit(run, lane="convert", client=client_key(request), held_bytes=len(content))
        except QueueFullError as error:
            raise queue_full_error(error) from error

        return TaskAccepted(task_id=task.id)

    logger.info("Conversion router configured")
    return router
