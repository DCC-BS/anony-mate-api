import asyncio
import gzip
import re
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import httpx
from dcc_backend_common.fastapi_error_handling import ApiErrorException
from dcc_backend_common.logger import get_logger
from fastapi import status

from anony_mate_api.models.error_codes import REDACT_ERROR, REDACT_TIMEOUT
from anony_mate_api.models.gliner_models import GlinerInput, GlinerResponse, GlinerTaskState
from anony_mate_api.models.redact_models import Entity, RedactBatchInput, RedactInput, RedactOutput
from anony_mate_api.services.text_matching import find, is_scrap
from anony_mate_api.utils import AppConfig

logger = get_logger("redact_service")

#: Echoed in Gliner's log, so one call can be traced across both services.
CORRELATION_HEADER = "X-Correlation-Id"


def _create_entities_dict(gliner_response: GlinerResponse) -> dict[str, list[Entity]]:
    entity_dict: dict[str, list[Entity]] = defaultdict(list)
    for label, items in gliner_response.entities.items():
        for i, item in enumerate(items):
            entity_dict[label].append(
                Entity(
                    label=label,
                    id=str(i + 1),
                    text=item.text,
                    start=item.start,
                    end=item.end,
                    confidence=item.confidence,
                )
            )
    return entity_dict


#: Labels whose shape is fixed by law or convention, and the shape they take.
#:
#: The model reads meaning, not format, so it will offer a lone digit as a
#: postal code where the surrounding words fit. Where a label has one true
#: form, checking it is cheaper and surer than describing it away.
LABEL_PATTERNS: dict[str, re.Pattern[str]] = {
    # A Swiss postal code is always four digits, 1000 to 9999.
    "plz": re.compile(r"^[1-9]\d{3}$"),
}


def _filter_malformed(entities: dict[str, list[Entity]]) -> dict[str, list[Entity]]:
    """Drop detections that cannot be what their label says they are."""
    filtered: dict[str, list[Entity]] = {}

    for label, entity_list in entities.items():
        pattern = LABEL_PATTERNS.get(label)
        if pattern is None:
            filtered[label] = entity_list
            continue

        kept = [entity for entity in entity_list if pattern.fullmatch(entity.text.strip())]
        dropped = len(entity_list) - len(kept)
        if dropped:
            logger.debug("Dropped malformed detections", label=label, dropped=dropped)
        filtered[label] = kept

    return filtered


#: Labels whose mentions repeat verbatim through a document.
#:
#: The model reads each mention on its own evidence, so a name it names once
#: it may pass over the next time — a bare surname after "Herr" reads like an
#: ordinary word where the full name did not. What it recognised anywhere it
#: has recognised everywhere.
REPEATING_LABELS = frozenset({"person", "organisation", "adresse", "ort", "e-mail-adresse", "telefonnummer"})

#: A surname worth carrying to its other mentions: letters, at least three of
#: them, hyphens and apostrophes allowed inside.
_SURNAME = re.compile(r"^[^\W\d_][\w'\-]{2,}$")


def _propagate_repeats(
    text: str, entities: dict[str, list[Entity]], everywhere: bool = False
) -> dict[str, list[Entity]]:
    """Give every repeat of a detected mention the label it was given once.

    Both the whole mention and, for a person, its last name: "Andreas Mueller"
    detected once makes every later "Mueller" a person too. Positions already
    covered by a detection are left alone, whatever their label, so this only
    ever adds to what the model found.

    ``everywhere`` carries every label, not only those that repeat as names
    do, and finds a repeat however the text breaks it (see ``text_matching``):
    for a copy nobody reviews, where one mention left standing gives the
    rest away.

    The longest mention is searched for first, so a repeat of "Andreas Mueller"
    is taken whole before "Mueller" could claim its second half and leave the
    first name standing; labels go in a fixed order, so the result is the same
    on every run.
    """
    taken = [(entity.start, entity.end) for entity_list in entities.values() for entity in entity_list]
    grown = {label: list(entity_list) for label, entity_list in entities.items()}
    labels = set(entities) if everywhere else REPEATING_LABELS & entities.keys()

    for label in sorted(labels):
        found = entities[label]
        confidence = min((entity.confidence for entity in found), default=1.0)
        # The numbering resumes above the highest id already present: entities
        # were numbered before the filters dropped some of them, so the list's
        # length is not always the next free number, and a placeholder the
        # same as a surviving entity's would name two mentions.
        next_id = 1 + max((int(entity.id) for entity in grown[label]), default=0)

        for needle in sorted(_repeatable_mentions(label, found), key=lambda mention: (-len(mention), mention)):
            for found_start, found_end in _repeats(needle, text, everywhere):
                if any(found_start < end and start < found_end for start, end in taken):
                    continue

                taken.append((found_start, found_end))
                grown[label].append(
                    Entity(
                        label=label,
                        id=str(next_id),
                        text=text[found_start:found_end],
                        start=found_start,
                        end=found_end,
                        confidence=confidence,
                    )
                )
                next_id += 1

    return grown


def _repeats(needle: str, text: str, everywhere: bool) -> list[tuple[int, int]]:
    if everywhere:
        return find(needle, text)
    # Not \b: a hyphen is a word boundary to it, so "Basel" would be taken
    # out of "Basel-Stadt". A repeat only counts where the mention stands on
    # its own.
    return [(match.start(), match.end()) for match in re.finditer(rf"(?<![\w'\-]){re.escape(needle)}(?![\w'\-])", text)]


def _filter_scraps(entities: dict[str, list[Entity]]) -> dict[str, list[Entity]]:
    """Drop detections that are scraps no label can be ("für", "[dB]")."""
    return {
        label: [entity for entity in entity_list if not is_scrap(entity.text)]
        for label, entity_list in entities.items()
    }


def _repeatable_mentions(label: str, entities: list[Entity]) -> set[str]:
    """The strings a label's detections make worth searching for again."""
    mentions = {entity.text.strip() for entity in entities if len(entity.text.strip()) > 2}

    if label == "person":
        for entity in entities:
            surname = entity.text.strip().split()[-1:]
            if surname and _SURNAME.fullmatch(surname[0]):
                mentions.add(surname[0])

    return mentions


def _filter_blacklisted(entities: dict[str, list[Entity]], blacklist: list[str]) -> dict[str, list[Entity]]:
    if not blacklist:
        return entities
    lowered_blacklist = [entry.lower() for entry in blacklist]
    return {
        label: [
            entity for entity in entity_list if not any(entry in entity.text.lower() for entry in lowered_blacklist)
        ]
        for label, entity_list in entities.items()
    }


def _redact_text(text: str, entities: dict[str, list[Entity]], replacement_fn: Callable[[Entity], str]) -> str:
    """Replace every detection in the text with its placeholder.

    Detections of different labels may overlap; the widest one at a position
    stands for all of them, so no part of a covered mention is written out.
    """

    sorted_entities = sorted(
        (entity for entities_list in entities.values() for entity in entities_list),
        key=lambda e: (e.start, -e.end),
    )
    redacted_text = ""
    cursor = 0
    for entity in sorted_entities:
        if entity.start < cursor:
            continue
        redacted_text += text[cursor : entity.start]
        redacted_text += f"[{replacement_fn(entity)}]"
        cursor = entity.end
    redacted_text += text[cursor:]
    return redacted_text


class RedactService:
    def __init__(self, config: AppConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.client = httpx.AsyncClient(
            base_url=config.gliner_api_base_url,
            timeout=config.gliner_http_timeout_seconds,
            transport=transport,
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def _request(
        self,
        url: str,
        body: dict[str, Any] | None = None,
        method: str = "POST",
        files: dict[str, tuple[str, bytes, str]] | None = None,
        data: dict[str, str] | None = None,
    ) -> httpx.Response:
        # Sent along so the same call can be found in Gliner's log. If it never
        # appears there, something between the two rejected the request.
        correlation_id = uuid4().hex[:12]
        headers = {
            "Authorization": f"Bearer {self.config.gliner_api_key}",
            CORRELATION_HEADER: correlation_id,
        }
        if files is not None:
            request = self.client.build_request(method, url, headers=headers, files=files, data=data or {})
            # Each file part goes by a name and weighs something of the whole.
            files_log: dict[str, Any] = {"files": {name: len(content) for name, content, _ in files.values()}}
        else:
            request = self.client.build_request(method, url, headers=headers, json=body)
            files_log = {}

        # The size is read off the built request, not assembled by hand: a
        # file upload travels as multipart, and the framing around the file
        # parts and the form fields beside them ride along with it. Reading
        # the request also settles it into memory, so it can be sent as read.
        body_bytes = await request.aread()
        logger.debug(
            "Calling Gliner",
            base_url=str(self.client.base_url),
            path=url,
            method=method,
            request_bytes=len(body_bytes),
            correlation_id=correlation_id,
            **files_log,
        )
        try:
            response = await self.client.send(request)
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            content_type = e.response.headers.get("content-type", "")
            logger.exception(
                "Gliner API HTTP error",
                url=str(e.request.url),
                status_code=e.response.status_code,
                # A gateway answers with its own HTML page; Gliner answers JSON.
                # That tells you which of the two rejected the call.
                responded_by="gateway" if "html" in content_type else "gliner",
                content_type=content_type,
                request_bytes=len(body_bytes),
                correlation_id=correlation_id,
                # FastAPI's 422 body echoes the request input, i.e. the text to redact.
                body=e.response.text[:2000] if e.response.status_code != 422 else None,
                **files_log,
            )
            raise ApiErrorException({
                "errorId": REDACT_ERROR,
                "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                "debugMessage": f"Gliner request failed with status {e.response.status_code}",
            }) from e
        except httpx.TimeoutException as e:
            logger.exception(
                "Gliner API timed out",
                url=str(e.request.url),
                timeout=self.config.gliner_http_timeout_seconds,
                request_bytes=len(body_bytes),
                correlation_id=correlation_id,
                **files_log,
            )
            raise ApiErrorException({
                "errorId": REDACT_TIMEOUT,
                "status": status.HTTP_504_GATEWAY_TIMEOUT,
                "debugMessage": (f"Gliner request timed out after {self.config.gliner_http_timeout_seconds:.0f}s"),
            }) from e
        except httpx.RequestError as e:
            logger.exception(
                "Gliner api connection error",
                url=f"{self.client.base_url}{url.lstrip(chr(47))}",
                error=str(e),
                request_bytes=len(body_bytes),
                correlation_id=correlation_id,
                **files_log,
            )
            raise ApiErrorException({
                "errorId": REDACT_ERROR,
                "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                "debugMessage": f"Gliner connection error: {e!s}",
            }) from e
        else:
            return response

    async def _get(self, url: str) -> httpx.Response:
        return await self._request(url, body=None, method="GET")

    async def _submit_extraction(self, payload: GlinerInput) -> str:
        """Hand the request to Gliner and return the task id it answers with.

        The whole request travels as one gzipped file part. The firewall
        between the two services reads JSON bodies and form fields and refuses
        them once they grow: a schema of two dozen labels, each with a
        paragraph describing it, is already too much, whether it rides in the
        body or beside the upload. A file part is not read that way. The JSON
        endpoint is still there, and the flag switches back to it.
        """
        if not self.config.gliner_use_binary_upload:
            accepted = await self._request("/extract_entities/async", payload.model_dump())
            return accepted.json()["task_id"]

        body = payload.model_dump_json().encode()
        files = {"file": ("request.json.gz", gzip.compress(body), "application/gzip")}
        # The JSON path logs its plain size; the upload logs what it leaves
        # with and what rides in the file part, so the two paths can be
        # compared and Gliner's log can be matched after it unzips.
        logger.debug(
            "Gzipping the extraction request for the file part",
            json_bytes=len(body),
            gzipped_bytes=len(files["file"][1]),
        )
        accepted = await self._request(
            "/extract_entities/async/upload",
            files=files,
            data={"charset": "utf-8"},
        )
        return accepted.json()["task_id"]

    async def _extract_entities(
        self,
        payload: GlinerInput,
        on_progress: Callable[[float | None], None] | None = None,
    ) -> GlinerResponse:
        """Run an extraction through Gliner's task API and collect the result.

        Submitting and polling keeps every individual request short, so a long
        scan cannot be cut off by a proxy the way one held-open request is.
        """
        logger.info("Submitting extraction to Gliner", text_chars=len(payload.text))

        if not self.config.gliner_use_async_tasks:
            # One request, held open for the whole scan. A proxy that does not
            # route Gliner's task endpoints leaves this as the only way in; a
            # long document can outlive the connection, which is what the task
            # API exists to avoid.
            response = await self._request("/extract_entities", payload.model_dump())
            return GlinerResponse.model_validate(response.json())

        task_id = await self._submit_extraction(payload)
        logger.debug("Gliner accepted extraction", gliner_task_id=task_id)

        # The scan itself may take minutes; each poll is its own short request,
        # so this budget is about the whole job, not one HTTP call.
        deadline = time.monotonic() + self.config.gliner_task_timeout_seconds
        while True:
            state = GlinerTaskState.model_validate((await self._get(f"/task/{task_id}")).json())
            status_value = state.status

            if on_progress:
                on_progress(state.progress)

            if status_value == "finished":
                break
            if status_value == "failed":
                raise ApiErrorException({
                    "errorId": REDACT_ERROR,
                    "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "debugMessage": f"Gliner task failed: {state.error}",
                })
            if time.monotonic() > deadline:
                raise ApiErrorException({
                    "errorId": REDACT_TIMEOUT,
                    "status": status.HTTP_504_GATEWAY_TIMEOUT,
                    "debugMessage": (
                        f"Gliner task did not finish within {self.config.gliner_task_timeout_seconds:.0f}s"
                    ),
                })

            await asyncio.sleep(self.config.gliner_poll_interval_seconds)

        result = await self._get(f"/resource/{state.resource_id}")
        return GlinerResponse.model_validate(result.json())

    async def _extract_entities_batch(
        self, texts: list[str], entity_types: Any, threshold: float
    ) -> list[GlinerResponse]:
        body = {
            "entity_types": entity_types,
            "include_confidence": True,
            "include_spans": True,
            "texts": texts,
            "threshold": threshold,
        }
        response = await self._request("/batch_extract_entities", body)
        # Gliner streams JSON Lines: one result per text, in the order sent.
        return [GlinerResponse.model_validate_json(line) for line in response.text.splitlines() if line.strip()]

    def _redact_single(
        self,
        text: str,
        entity_dict: dict[str, list[Entity]],
        blacklist: list[str],
        repeat_everywhere: bool = False,
        drop_scraps: bool = False,
    ) -> RedactOutput:
        entity_dict = _filter_malformed(entity_dict)
        if drop_scraps:
            entity_dict = _filter_scraps(entity_dict)
        entity_dict = _propagate_repeats(text, entity_dict, everywhere=repeat_everywhere)
        entity_dict = _filter_blacklisted(entity_dict, blacklist)
        redacted_text = _redact_text(
            text,
            entity_dict,
            replacement_fn=lambda e: f"{e.label}:{e.id}",
        )
        return RedactOutput(text=redacted_text, entities=entity_dict)

    async def redact(
        self,
        payload: RedactInput,
        on_progress: Callable[[float | None], None] | None = None,
    ) -> RedactOutput:
        gliner_input = GlinerInput(
            entity_types=payload.entity_types,
            include_confidence=True,
            include_spans=True,
            text=payload.text,
            threshold=payload.threshold,
        )

        response = await self._extract_entities(gliner_input, on_progress)
        entity_dict = _create_entities_dict(response)

        return self._redact_single(
            payload.text, entity_dict, payload.blacklist, payload.repeat_everywhere, payload.drop_scraps
        )

    async def redact_batch(self, payload: RedactBatchInput) -> list[RedactOutput]:
        responses = await self._extract_entities_batch(payload.texts, payload.entity_types, payload.threshold)
        return [
            self._redact_single(
                text, _create_entities_dict(response), payload.blacklist, payload.repeat_everywhere, payload.drop_scraps
            )
            for text, response in zip(payload.texts, responses, strict=True)
        ]
