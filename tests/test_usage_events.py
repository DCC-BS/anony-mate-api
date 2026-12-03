"""Each user-facing operation emits one ``app_event`` before its work starts.

The routers are built with mocked services, so these tests check only the
usage event: its action, whose id it carries and that its extra fields are
counts and flags, never the text or document itself.
"""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from dcc_backend_common.usage_tracking import UsageTrackingService
from fastapi import FastAPI
from fastapi.testclient import TestClient

from anony_mate_api.container import Container
from anony_mate_api.models.conversion import ConversionResult
from anony_mate_api.models.redact_models import RedactOutput
from anony_mate_api.routers import conversion_router, redact_router, table_router
from anony_mate_api.routers._submission import CLIENT_HEADER

ACTION_PATTERN = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
PERSONAL_TEXT = "Max Mustermann wohnt in Basel"
HEADERS = {CLIENT_HEADER: "browser-1"}
PDF = {"file": ("brief.pdf", b"%PDF-1.7 fake", "application/pdf")}


@pytest.fixture
def usage() -> MagicMock:
    return MagicMock(spec=UsageTrackingService)


@pytest.fixture
def conversion_service() -> MagicMock:
    service = MagicMock()
    service.prepare_upload = AsyncMock(return_value=(b"%PDF", "brief.pdf", "application/pdf"))
    service.read_upload = AsyncMock(return_value=(b"Name\nMax Mustermann\n", "kunden.csv"))
    service.convert = AsyncMock(return_value=ConversionResult(text=PERSONAL_TEXT))
    return service


@pytest.fixture
def client(usage: MagicMock, conversion_service: MagicMock) -> TestClient:
    redact_service = MagicMock()
    redact_service.redact = AsyncMock(return_value=RedactOutput(text="[person:1]", entities={}))
    redact_service.redact_batch = AsyncMock(return_value=[RedactOutput(text="[person:1]", entities={})])

    task_store = MagicMock()
    task_store.submit.return_value = SimpleNamespace(id="task-1")

    app = FastAPI()
    app.include_router(
        redact_router.create_router(
            redact_service=redact_service,
            document_conversion_service=conversion_service,
            pdf_marking_service=MagicMock(),
            task_store=task_store,
            usage_tracking_service=usage,
        )
    )
    app.include_router(
        conversion_router.create_router(
            document_conversion_service=conversion_service,
            task_store=task_store,
            usage_tracking_service=usage,
        )
    )
    app.include_router(
        table_router.create_router(
            document_conversion_service=conversion_service,
            table_service=MagicMock(),
            task_store=task_store,
            usage_tracking_service=usage,
        )
    )
    return TestClient(app)


def _only_event(usage: MagicMock) -> tuple[str, str | None, dict]:
    assert usage.log_event.call_count == 1
    (action, user_id), fields = usage.log_event.call_args
    assert ACTION_PATTERN.match(action)
    for value in fields.values():
        assert value is None or isinstance(value, (str, int, float, bool))
        assert PERSONAL_TEXT not in str(value)
    return action, user_id, fields


def test_anonymize_text(client: TestClient, usage: MagicMock) -> None:
    body = {"text": PERSONAL_TEXT, "entity_types": ["person", "location"], "blacklist": ["Basel"]}
    response = client.post("/anonymize/", json=body, headers=HEADERS)

    assert response.status_code == 200
    action, user_id, fields = _only_event(usage)
    assert action == "anonymize.text"
    assert user_id == "browser-1"
    assert fields == {
        "text_length": len(PERSONAL_TEXT),
        "async_task": False,
        "entity_type_count": 2,
        "blacklist_count": 1,
        "threshold": 0.8,
    }


def test_anonymize_text_async(client: TestClient, usage: MagicMock) -> None:
    response = client.post("/anonymize/async", json={"text": PERSONAL_TEXT}, headers=HEADERS)

    assert response.status_code == 202
    action, _, fields = _only_event(usage)
    assert action == "anonymize.text"
    assert fields["async_task"] is True


def test_anonymize_text_batch(client: TestClient, usage: MagicMock) -> None:
    response = client.post("/anonymize/batch", json={"texts": [PERSONAL_TEXT, "kurz"]}, headers=HEADERS)

    assert response.status_code == 200
    action, _, fields = _only_event(usage)
    assert action == "anonymize.text_batch"
    assert fields["text_count"] == 2
    assert fields["text_length"] == len(PERSONAL_TEXT) + 4


def test_anonymize_document(client: TestClient, usage: MagicMock) -> None:
    options = json.dumps({"entity_types": ["person"], "blacklist": ["Basel"]})
    response = client.post("/anonymize/file/async", files=PDF, data={"options": options}, headers=HEADERS)

    assert response.status_code == 202
    action, _, fields = _only_event(usage)
    assert action == "anonymize.document"
    assert fields["content_type"] == "application/pdf"
    assert fields["file_size"] == len(PDF["file"][1])
    assert "brief.pdf" not in fields.values()


def test_anonymize_pdf(client: TestClient, usage: MagicMock) -> None:
    options = json.dumps({"marked_pdf": True})
    response = client.post("/anonymize/pdf/async", files=PDF, data={"options": options}, headers=HEADERS)

    assert response.status_code == 202
    action, _, fields = _only_event(usage)
    assert action == "anonymize.pdf"
    assert fields["marked_pdf"] is True


def test_anonymize_pdf_annotate(client: TestClient, usage: MagicMock) -> None:
    mark = {
        "id": "mark-1",
        "label": "person",
        "text": PERSONAL_TEXT,
        "confidence": 1.0,
        "boxes": [{"page": 1, "left": 72, "top": 100, "right": 200, "bottom": 116}],
    }
    options = json.dumps({"annotations": [mark]})
    response = client.post("/anonymize/pdf/annotate/async", files=PDF, data={"options": options}, headers=HEADERS)

    assert response.status_code == 202
    action, _, fields = _only_event(usage)
    assert action == "anonymize.pdf_annotate"
    assert fields == {"file_size": len(PDF["file"][1]), "mark_count": 1}


@pytest.mark.parametrize(
    ("path", "status", "async_task"), [("/convert/doc", 200, False), ("/convert/doc/async", 202, True)]
)
def test_convert_document(client: TestClient, usage: MagicMock, path: str, status: int, async_task: bool) -> None:
    response = client.post(path, files=PDF, headers=HEADERS)

    assert response.status_code == status
    action, _, fields = _only_event(usage)
    assert action == "convert.document"
    assert fields["async_task"] is async_task


def test_missing_client_id_is_not_replaced_by_the_peer_address(client: TestClient, usage: MagicMock) -> None:
    _ = client.post("/anonymize/", json={"text": PERSONAL_TEXT})

    _, user_id, _ = _only_event(usage)
    assert user_id is None


@pytest.mark.parametrize("path", ["/convert/doc/async", "/anonymize/file/async"])
def test_event_is_logged_before_the_work_starts(
    client: TestClient, usage: MagicMock, conversion_service: MagicMock, path: str
) -> None:
    usage.log_event.side_effect = RuntimeError("stop before the work")

    with pytest.raises(RuntimeError, match="stop before the work"):
        _ = client.post(path, files=PDF, data={"options": "{}"}, headers=HEADERS)

    conversion_service.prepare_upload.assert_not_awaited()


def test_container_builds_the_usage_tracking_service() -> None:
    service = Container().usage_tracking_service()

    assert isinstance(service, UsageTrackingService)


CSV = {"file": ("kunden.csv", b"Name\nMax Mustermann\n", "text/csv")}


def test_anonymize_table_layout(client: TestClient, usage: MagicMock) -> None:
    response = client.post("/anonymize/table/layout/async", files=CSV, data={"options": "{}"}, headers=HEADERS)

    assert response.status_code == 202
    action, user_id, fields = _only_event(usage)
    assert (action, user_id, fields["file_type"]) == ("anonymize.table_layout", "browser-1", "csv")
    assert "kunden.csv" not in fields.values()


def test_anonymize_table(client: TestClient, usage: MagicMock) -> None:
    options = json.dumps({
        "entity_types": ["person"],
        "blacklist": ["Basel"],
        "columns": [{"sheet": "CSV", "index": 0, "entity": "person"}, {"sheet": "CSV", "index": 1}],
    })
    response = client.post("/anonymize/table/async", files=CSV, data={"options": options}, headers=HEADERS)

    assert response.status_code == 202
    action, _, fields = _only_event(usage)
    assert action == "anonymize.table"
    assert (fields["column_count"], fields["entity_column_count"], fields["blacklist_count"]) == (2, 1, 1)


def test_anonymize_table_write(client: TestClient, usage: MagicMock) -> None:
    options = json.dumps({"format": "csv", "cells": [{"sheet": "CSV", "row": 1, "column": 0, "text": "Person-1"}]})
    response = client.post("/anonymize/table/write/async", files=CSV, data={"options": options}, headers=HEADERS)

    assert response.status_code == 202
    action, _, fields = _only_event(usage)
    assert (action, fields["output_format"], fields["cell_count"]) == ("anonymize.table_write", "csv", 1)
