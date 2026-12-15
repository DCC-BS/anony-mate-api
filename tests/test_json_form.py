import gzip
import json
from typing import Annotated

import pytest
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient
from pydantic import BaseModel

from anony_mate_api.routers import redact_router
from anony_mate_api.routers.redact_router import json_form


class Options(BaseModel):
    cells: list[str]


def _client() -> TestClient:
    app = FastAPI()

    @app.post("/upload")
    async def upload(file: UploadFile, options: Annotated[Options, json_form(Options, "Options")]) -> int:
        return len(options.cells)

    return TestClient(app)


FILE = {"file": ("kunden.csv", b"Name\n", "text/csv")}


def test_options_arrive_as_a_form_field() -> None:
    response = _client().post("/upload", files=FILE, data={"options": json.dumps({"cells": ["a"]})})

    assert response.json() == 1


def test_options_past_the_form_field_limit_arrive_as_a_file() -> None:
    options = json.dumps({"cells": ["Person-1"] * 200_000}).encode()
    assert len(options) > 1024 * 1024

    response = _client().post("/upload", files={**FILE, "options": ("options.json", options, "application/json")})

    assert response.json() == 200_000


def test_gzipped_options_are_unzipped() -> None:
    options = gzip.compress(json.dumps({"cells": ["Person-1"] * 200_000}).encode())

    response = _client().post("/upload", files={**FILE, "options": ("options.json.gz", options, "application/gzip")})

    assert response.json() == 200_000


def test_options_that_are_no_gzip_are_refused() -> None:
    response = _client().post("/upload", files={**FILE, "options": ("options.json.gz", b"{}", "application/gzip")})

    assert response.status_code == 422


def test_options_past_the_limit_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redact_router, "OPTIONS_MAX_BYTES", 1024)
    options = json.dumps({"cells": ["Person-1"] * 1000}).encode()

    response = _client().post("/upload", files={**FILE, "options": ("options.json", options, "application/json")})

    assert response.status_code == 413


def test_gzipped_options_that_inflate_past_the_limit_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redact_router, "OPTIONS_MAX_BYTES", 1024)
    options = gzip.compress(json.dumps({"cells": ["Person-1"] * 1000}).encode())
    assert len(options) < 1024

    response = _client().post("/upload", files={**FILE, "options": ("options.json.gz", options, "application/gzip")})

    assert response.status_code == 413


def test_invalid_options_are_refused() -> None:
    response = _client().post("/upload", files=FILE, data={"options": "{"})

    assert response.status_code == 422
