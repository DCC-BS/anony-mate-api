import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, final

import httpx
from dcc_backend_common.fastapi_error_handling import ApiErrorException
from dcc_backend_common.logger import get_logger
from docling_core.types.doc import DoclingDocument
from docling_core.types.doc.page import SegmentedPdfPage
from fastapi import status
from starlette.datastructures import UploadFile

from anony_mate_api.models.conversion import ConversionResult
from anony_mate_api.models.error_codes import (
    DOCUMENT_CONVERSION_ERROR,
    DOCUMENT_CONVERSION_TIMEOUT,
    FILE_TOO_LARGE,
    INVALID_MIME_TYPE,
)
from anony_mate_api.utils import AppConfig

logger = get_logger("document_conversion_service")

# Marker docling inserts between pages; removed again once offsets are known.
PAGE_BREAK_PLACEHOLDER = "<!-- docling-page -->"


@dataclass(frozen=True)
class ReadLayout:
    """What docling read of a PDF, for marking it."""

    document: DoclingDocument
    #: Every word of a page and where it stands, by 1-based page number, when
    #: the server was asked for them. Empty when it was not.
    pages: dict[int, SegmentedPdfPage]


#: The backend asked for when the words are wanted. pypdfium2 reads a page's
#: text but measures no box for each word, so the answer would carry only the
#: words OCR read and none of the ones the text layer draws.
WORD_CELL_BACKEND = "dlparse_v4"

#: Languages docling's OCR reads.
OCR_LANGUAGES = ["de", "en", "fr", "it"]


def unescape_markdown(markdown: str) -> str:
    r"""Undo the escaping docling puts in its markdown.

    The text is read, never rendered, and an escape splits a word the model
    would otherwise read whole ("GKZ\_Entwurf.doc").

    >>> unescape_markdown(r"GKZ\_Entwurf.doc")
    'GKZ_Entwurf.doc'
    """
    return markdown.replace(r"\_", "_")


def split_pages(markdown: str) -> tuple[str, list[int]]:
    """Split docling's page-break markers out of the markdown.

    Args:
        markdown: Markdown containing ``PAGE_BREAK_PLACEHOLDER`` between pages.

    Returns:
        The markdown without markers, and the character offset each page starts at.

    >>> split_pages("a<!-- docling-page -->b")
    ('ab', [0, 1])
    >>> split_pages("only one page")
    ('only one page', [0])
    """
    pages = markdown.split(PAGE_BREAK_PLACEHOLDER)

    text = ""
    offsets: list[int] = []
    for page in pages:
        offsets.append(len(text))
        text += page

    return text, offsets


def get_mimetype(path_source: Path) -> str:
    """Get MIME type based on file extension."""

    extension = path_source.suffix.lower()
    mimetypes = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".html": "text/html",
        ".adoc": "text/asciidoc",
        ".md": "text/markdown",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".csv": "text/csv",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".tiff": "image/tiff",
        ".bmp": "image/bmp",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".txt": "text/plain",
    }

    logger.debug(
        "Determined MIME type",
        mime_type=mimetypes.get(extension, "invalid"),
        extension=extension,
        path=str(path_source),
    )
    return mimetypes.get(extension, "invalid")


def validate_mimetype(mimetype: str, logger_context: Mapping[str, Any]) -> None:
    if len(mimetype) == 0:
        logger.error("MIME type is empty", **logger_context)
        raise ApiErrorException({
            "errorId": INVALID_MIME_TYPE,
            "status": status.HTTP_400_BAD_REQUEST,
            "debugMessage": "MIME type is empty",
        })

    if mimetype not in [
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "text/html",
        "text/asciidoc",
        "text/markdown",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "text/csv",
        "text/plain",
        "image/png",
        "image/jpeg",
        "image/tiff",
        "image/bmp",
        "image/gif",
        "image/webp",
    ]:
        logger.error("Invalid MIME type", **logger_context)
        raise ApiErrorException({
            "errorId": INVALID_MIME_TYPE,
            "status": status.HTTP_400_BAD_REQUEST,
            "debugMessage": f"Invalid MIME type: {mimetype}",
        })


@final
class DocumentConversionService:
    def __init__(self, config: AppConfig, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config
        self.client = httpx.AsyncClient(timeout=config.docling_http_timeout_seconds, transport=transport)

    async def close(self) -> None:
        await self.client.aclose()

    async def prepare_upload(self, file: UploadFile) -> tuple[bytes, str, str]:
        """Read and validate an upload while the request is still open.

        The body is gone once the handler returns, so a backgrounded conversion
        has to be handed the bytes rather than the ``UploadFile``.

        Raises:
            ApiErrorException: If the upload is larger than the configured
                limit. A queued document is held in memory until a worker
                converts it, so an unbounded upload is an unbounded queue.
        """
        self._reject_oversized(file.size, file.filename)
        content, filename, content_type = await self._prepare_file_data(file)
        # Starlette only knows the size when the client sent Content-Length,
        # so the real length is checked again once the body is in hand.
        self._reject_oversized(len(content), filename)
        return content, filename, content_type

    async def read_upload(self, file: UploadFile) -> tuple[bytes, str]:
        """Read an upload within the size limit, for a route that checks the file type itself.

        Raises:
            ApiErrorException: If the upload is larger than the configured limit.
        """
        self._reject_oversized(file.size, file.filename)
        content = await file.read()
        self._reject_oversized(len(content), file.filename)
        return content, file.filename or "uploaded_document"

    def _reject_oversized(self, size: int | None, filename: str | None) -> None:
        limit = self.config.max_upload_bytes
        if size is None or size <= limit:
            return

        logger.warning("Rejecting oversized upload", filename=filename, size=size, limit=limit)
        raise ApiErrorException({
            "errorId": FILE_TOO_LARGE,
            "status": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            "debugMessage": f"Upload is {size} bytes, limit is {limit}",
        })

    async def _prepare_file_data(
        self,
        file: UploadFile | BytesIO | bytes,
        filename: str | None = None,
        content_type: str | None = None,
    ) -> tuple[bytes, str, str]:
        """Extract common file handling logic for document conversion.

        Args:
            file: UploadFile or BytesIO object containing the document.
            filename: Optional filename override.
            content_type: Optional content type override.

        Returns:
            Tuple of (content_bytes, filename, content_type).
        """
        if isinstance(file, bytes):
            # Already read by the caller, so a backgrounded conversion can run
            # after the request that carried the upload has ended.
            content = file
            resolved_filename = filename or "uploaded_document"
        elif isinstance(file, UploadFile):
            await file.seek(0)
            content = await file.read()
            resolved_filename = filename or file.filename or "uploaded_document"
        else:
            file_obj = file
            _ = file_obj.seek(0)
            content = file_obj.read()
            resolved_filename = filename or "uploaded_document"

        if content_type is None:
            content_type = get_mimetype(Path(resolved_filename))

        validate_mimetype(content_type, logger_context={"content_type": content_type})

        return content, resolved_filename, content_type

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self.config.docling_url.rstrip('/')}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.config.docling_api_key}", **kwargs.pop("headers", {})}
        try:
            response = await self.client.request(method, url, headers=headers, **kwargs)
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            logger.exception(
                "Docling API HTTP error", url=url, status_code=e.response.status_code, body=e.response.text
            )
            raise ApiErrorException({
                "errorId": DOCUMENT_CONVERSION_ERROR,
                "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                "debugMessage": f"Docling request failed with status {e.response.status_code}",
            }) from e
        except httpx.TimeoutException:
            raise
        except httpx.RequestError as e:
            logger.exception("Docling connection error", url=url, error=str(e))
            raise ApiErrorException({
                "errorId": DOCUMENT_CONVERSION_ERROR,
                "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                "debugMessage": f"Docling connection error: {e!s}",
            }) from e
        else:
            return response

    async def submit_async_task(
        self,
        files: Mapping[str, tuple[str, bytes, str]],
        options: dict[str, Any],
    ) -> str:
        logger.debug("Submitting docling async file convert task")
        response = await self._request("POST", "/convert/file/async", files=files, data=options)
        task_id = response.json().get("task_id")
        if not task_id:
            logger.error("Docling response missing task_id")
            raise ApiErrorException({
                "errorId": DOCUMENT_CONVERSION_ERROR,
                "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                "debugMessage": "Docling response missing task_id",
            })
        return str(task_id)

    async def poll_task_status(
        self,
        task_id: str,
        on_status: Callable[[str, int | None], None] | None = None,
    ) -> None:
        logger.debug("Starting docling task polling", task_id=task_id)
        start_time = time.monotonic()
        retry_backoff = self.config.docling_poll_interval_seconds
        max_backoff = max(self.config.docling_poll_interval_seconds, 10.0)

        while True:
            elapsed = time.monotonic() - start_time
            remaining = self.config.docling_conversion_timeout_seconds - elapsed
            if remaining <= 0:
                logger.error("Docling task conversion timed out", task_id=task_id, elapsed=elapsed)
                raise ApiErrorException({
                    "errorId": DOCUMENT_CONVERSION_TIMEOUT,
                    "status": status.HTTP_504_GATEWAY_TIMEOUT,
                    "debugMessage": f"Docling conversion timed out after {elapsed:.1f}s",
                })

            try:
                response = await self._request("GET", f"/status/poll/{task_id}", timeout=remaining)
            except httpx.TimeoutException as e:
                elapsed = time.monotonic() - start_time
                logger.exception("Docling task conversion timed out", task_id=task_id, elapsed=elapsed)
                raise ApiErrorException({
                    "errorId": DOCUMENT_CONVERSION_TIMEOUT,
                    "status": status.HTTP_504_GATEWAY_TIMEOUT,
                    "debugMessage": f"Docling conversion timed out after {elapsed:.1f}s",
                }) from e
            except ApiErrorException as e:
                if e.error_response.get("errorId") != DOCUMENT_CONVERSION_ERROR:
                    raise
                logger.warning(
                    "Docling polling request encountered transient error, retrying",
                    task_id=task_id,
                    error=e.error_response.get("debugMessage"),
                )
                sleep_duration = min(
                    retry_backoff,
                    max(0.0, self.config.docling_conversion_timeout_seconds - (time.monotonic() - start_time)),
                )
                await asyncio.sleep(sleep_duration)
                retry_backoff = min(retry_backoff * 2, max_backoff)
                continue

            retry_backoff = self.config.docling_poll_interval_seconds
            poll_data = response.json()
            task_status = poll_data.get("task_status")
            logger.debug("Polled docling task status", task_id=task_id, task_status=task_status)

            if on_status and task_status:
                # Docling reports the place in its queue while a task is still
                # pending, and nothing once a worker picks it up. Passing it on
                # is what lets a caller say "3rd in line" instead of spinning.
                on_status(task_status, poll_data.get("task_position"))

            if task_status in ("success", "partial_success"):
                return
            if task_status in ("failure", "skipped"):
                error_msg = poll_data.get("error_message") or "Conversion task failed"
                logger.error("Docling task failed", task_id=task_id, task_status=task_status, error=error_msg)
                raise ApiErrorException({
                    "errorId": DOCUMENT_CONVERSION_ERROR,
                    "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "debugMessage": f"Docling task failed: {error_msg}",
                })

            await asyncio.sleep(self.config.docling_poll_interval_seconds)

    async def fetch_task_result(self, task_id: str) -> ConversionResult:
        logger.debug("Fetching docling task result", task_id=task_id)
        response = await self._request("GET", f"/result/{task_id}")
        json_response = response.json()
        markdown = (json_response.get("document") or {}).get("md_content", "") or ""
        text, page_offsets = split_pages(unescape_markdown(markdown))
        return ConversionResult(text=text, page_offsets=page_offsets)

    async def convert(
        self,
        file: UploadFile | BytesIO | bytes,
        filename: str | None = None,
        content_type: str | None = None,
        on_status: Callable[[str, int | None], None] | None = None,
    ) -> ConversionResult:
        logger.debug("Received file for conversion", file_type=type(file).__name__)

        content, filename, content_type = await self._prepare_file_data(
            file,
            filename,
            content_type,
        )
        logger.debug("Resolved filename", filename=filename)

        files = {"files": (filename, content, content_type)}
        options: dict[str, Any] = {
            "to_formats": ["md"],
            "image_export_mode": "placeholder",
            "do_ocr": True,
            "ocr_preset": self.config.docling_text_ocr_preset,
            "ocr_lang": OCR_LANGUAGES,
            "table_mode": self.config.docling_table_mode,
            "pdf_backend": self.config.docling_pdf_backend,
            "md_page_break_placeholder": PAGE_BREAK_PLACEHOLDER,
            "md_compact_tables": True,
        }

        task_id = await self.submit_async_task(files, options)
        await self.poll_task_status(task_id, on_status)
        return await self.fetch_task_result(task_id)

    async def read_layout(
        self,
        pdf: bytes,
        filename: str,
        on_status: Callable[[str, int | None], None] | None = None,
    ) -> ReadLayout:
        """Docling's reading of a PDF: its regions and pictures, and every word with its box.

        Docling's own text is not used, only its layout: the words come from
        ``word_boxes``, where the text layer and OCR have each put what they
        read (see ``pdf_marks.words``).
        """
        files = {"files": (filename, pdf, "application/pdf")}
        options: dict[str, Any] = {
            "to_formats": ["json"],
            "image_export_mode": "placeholder",
            # Page and picture images would swell a scanned PDF's JSON by megabytes.
            "include_images": False,
            "do_ocr": True,
            "ocr_preset": self.config.docling_ocr_preset,
            "ocr_lang": OCR_LANGUAGES,
            "do_table_structure": True,
            "table_mode": self.config.docling_table_mode,
            "do_picture_classification": True,
            "pdf_backend": self.config.docling_pdf_backend,
            # Every word of every page, with the box it stands in. Only a
            # docling-serve carrying the patch answers this.
            "include_word_boxes": True,
        }
        if self.config.docling_layout_preset:
            options["layout_preset"] = self.config.docling_layout_preset
        if options["pdf_backend"] != WORD_CELL_BACKEND:
            logger.info(
                "Reading with the backend that measures each word",
                configured=options["pdf_backend"],
                used=WORD_CELL_BACKEND,
            )
            options["pdf_backend"] = WORD_CELL_BACKEND

        task_id = await self.submit_async_task(files, options)
        await self.poll_task_status(task_id, on_status)
        response = await self._request("GET", f"/result/{task_id}")
        document = (response.json().get("document") or {}).get("json_content")
        pages = (response.json().get("document") or {}).get("word_boxes") or {}
        return ReadLayout(
            document=DoclingDocument.model_validate(document),
            pages={int(number): SegmentedPdfPage.model_validate(page) for number, page in pages.items()},
        )
