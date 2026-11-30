"""HTTP endpoints for opaque, shareable career-test results.

Both routes are deliberately outside the read-only academic query path: the
token travels only in a bounded JSON body, and every response is private and
non-indexable.
"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.concurrency import run_in_threadpool

from andromeda_api.application.prof_test_results import (
    MAX_REQUEST_BYTES,
    ProfTestResultCreate,
    ProfTestResultError,
    ProfTestResultService,
    ProfTestResultSnapshot,
    ProfTestResultStoreUnavailable,
    ProfTestResultTokenRequest,
)
from andromeda_api.dependencies.prof_test_results import (
    get_prof_test_result_repository,
)

logger = logging.getLogger("andromeda.api.prof_test_results")

router = APIRouter(prefix="/api/v1/prof-test", tags=["prof-test results"])
_REPOSITORY_DEPENDENCY = Depends(get_prof_test_result_repository)

RESULT_PRIVATE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
}


def _inline_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Emit a self-contained request schema without dangling ``#/$defs`` refs."""
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            reference = node.get("$ref")
            if isinstance(reference, str) and reference.startswith("#/$defs/"):
                target = definitions.get(reference.rsplit("/", 1)[-1])
                if target is None:
                    raise RuntimeError("Unresolved request schema reference")
                return resolve(copy.deepcopy(target))
            return {key: resolve(value) for key, value in node.items()}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    return resolve(schema)


_CREATE_BODY_SCHEMA = _inline_schema(ProfTestResultCreate)
_TOKEN_BODY_SCHEMA = _inline_schema(ProfTestResultTokenRequest)


class SaveResultResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["created", "existing"]


class ResolveResultResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot: ProfTestResultSnapshot


class _BodyTooLarge(Exception):
    pass


def _json(status_code: int, body: dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=body, headers=RESULT_PRIVATE_HEADERS)


def _error(
    request: Request, status_code: int, code: str, message: str
) -> JSONResponse:
    return _json(
        status_code,
        {
            "error": {
                "code": code,
                "message": message,
                "request_id": _request_id(request),
            }
        },
    )


def _request_id(request: Request) -> str:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) else str(uuid.uuid4())


def _require_json_content_type(request: Request) -> None:
    """Reject text/plain-style simple requests before reading their bodies."""
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise ProfTestResultError(
            415,
            "unsupported_media_type",
            "The request body must use application/json.",
        )


async def _read_json_body(request: Request) -> Any:
    """Enforce the media type and byte budget before JSON deserialization."""
    _require_json_content_type(request)
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
        except ValueError as error:
            raise ProfTestResultError(
                400, "invalid_content_length", "The request length is invalid."
            ) from error
        if length < 0:
            raise ProfTestResultError(
                400, "invalid_content_length", "The request length is invalid."
            )
        if length > MAX_REQUEST_BYTES:
            raise _BodyTooLarge

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            raise _BodyTooLarge
        chunks.append(chunk)
    if total == 0:
        raise ProfTestResultError(400, "empty_body", "A JSON body is required.")

    try:
        return json.loads(b"".join(chunks))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProfTestResultError(
            400, "invalid_json", "The request body is not valid JSON."
        ) from error


def _run_save(
    repository: Any, command: ProfTestResultCreate
) -> Literal["created", "existing"]:
    return ProfTestResultService(repository).save(command)


def _run_resolve(repository: Any, token: str) -> ProfTestResultSnapshot:
    return ProfTestResultService(repository).resolve(token)


@router.post(
    "/results",
    response_model=SaveResultResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _CREATE_BODY_SCHEMA}},
        }
    },
)
async def save_prof_test_result(
    request: Request,
    repository=_REPOSITORY_DEPENDENCY,
) -> JSONResponse:
    try:
        raw = await _read_json_body(request)
        try:
            command = ProfTestResultCreate.model_validate(raw)
        except ValidationError as error:
            raise ProfTestResultError(
                422, "invalid_result", "The result snapshot is invalid."
            ) from error
        # SQLAlchemy is synchronous; keep the event loop free under load.
        outcome = await run_in_threadpool(_run_save, repository, command)
        return _json(200, {"status": outcome})
    except _BodyTooLarge:
        return _error(
            request, 413, "request_too_large", "The request body is too large."
        )
    except ProfTestResultError as error:
        return _error(request, error.status_code, error.code, error.message)
    except ProfTestResultStoreUnavailable:
        logger.warning(
            "prof_test_result_save_failed request_id=%s", _request_id(request)
        )
        return _error(
            request, 503, "result_store_unavailable", "The result could not be saved."
        )
    except Exception:  # noqa: BLE001 - every result response must stay no-store
        logger.error(
            "prof_test_result_save_error request_id=%s", _request_id(request)
        )
        return _error(
            request, 500, "internal_error", "The request could not be completed."
        )


@router.post(
    "/results/resolve",
    response_model=ResolveResultResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _TOKEN_BODY_SCHEMA}},
        }
    },
)
async def resolve_prof_test_result(
    request: Request,
    repository=_REPOSITORY_DEPENDENCY,
) -> JSONResponse:
    try:
        raw = await _read_json_body(request)
        try:
            command = ProfTestResultTokenRequest.model_validate(raw)
        except ValidationError as error:
            raise ProfTestResultError(
                422, "invalid_token", "The result token is invalid."
            ) from error
        snapshot = await run_in_threadpool(_run_resolve, repository, command.token)
        return _json(200, {"snapshot": snapshot.model_dump(mode="json")})
    except _BodyTooLarge:
        return _error(
            request, 413, "request_too_large", "The request body is too large."
        )
    except ProfTestResultError as error:
        return _error(request, error.status_code, error.code, error.message)
    except ProfTestResultStoreUnavailable:
        logger.warning(
            "prof_test_result_resolve_failed request_id=%s", _request_id(request)
        )
        return _error(
            request,
            503,
            "result_store_unavailable",
            "The saved result is temporarily unavailable.",
        )
    except Exception:  # noqa: BLE001 - every result response must stay no-store
        logger.error(
            "prof_test_result_resolve_error request_id=%s", _request_id(request)
        )
        return _error(
            request, 500, "internal_error", "The request could not be completed."
        )
