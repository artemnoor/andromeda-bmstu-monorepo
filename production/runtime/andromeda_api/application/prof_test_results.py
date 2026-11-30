"""Validated, versioned career-test result snapshots and their opaque tokens.

The client owns the bearer token: it never appears in an HTTP URL, referrer,
analytics event or server log. Only its SHA-256 digest reaches PostgreSQL.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from typing import Annotated, Any, Literal, Protocol

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
)

TOKEN_BYTES = 32
TOKEN_LENGTH = 43
TOKEN_PATTERN = r"^[A-Za-z0-9_-]{43}$"
TOKEN_RE = re.compile(TOKEN_PATTERN)

MAX_REQUEST_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 48 * 1024
RESULT_SCHEMA_VERSION = 1

ACTIVITY_CODES = (
    "lecture_hours",
    "practice_hours",
    "lab_hours",
    "self_study_hours",
    "__no_activity_preference__",
    "",
)
ACTIVITY_PATTERN = rf"^({'|'.join(re.escape(code) for code in ACTIVITY_CODES)})$"


def _safe_text(max_length: int, *, allow_empty: bool = False):
    minimum = 0 if allow_empty else 1
    return Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=minimum,
            max_length=max_length,
            pattern=r"^[^<>\x00-\x1f\x7f]*$",
        ),
    ]


def _strict_number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("must be a JSON number")  # noqa: TRY004 - pydantic converts ValueError
    return float(value)


def _strict_integer(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be a JSON integer")  # noqa: TRY004 - pydantic converts ValueError
    return value


CategoryCode = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,64}$", strict=True)
]
SafeShortText = _safe_text(160)
SafeName = _safe_text(300)
ReleaseKey = _safe_text(512)
TokenText = Annotated[
    str,
    StringConstraints(
        pattern=TOKEN_PATTERN,
        min_length=TOKEN_LENGTH,
        max_length=TOKEN_LENGTH,
        strict=True,
    ),
]
ActivityCode = Annotated[
    str, StringConstraints(pattern=ACTIVITY_PATTERN, strict=True)
]
ShareValue = Annotated[float, BeforeValidator(_strict_number), Field(ge=0, le=1)]
ScoreValue = Annotated[int, BeforeValidator(_strict_integer), Field(ge=0, le=100)]


class ProfTestResultTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: TokenText


class ProfTestAnswerPair(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    left: CategoryCode
    right: CategoryCode
    value: StrictInt = Field(ge=-2, le=2)


class ProfTestResultAnswers(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    interests: list[CategoryCode] = Field(max_length=5)
    activity: ActivityCode
    avoid: list[CategoryCode] = Field(max_length=3)
    comparisons: list[ProfTestAnswerPair] = Field(max_length=4)


class ProfTestPreferenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: CategoryCode
    title: SafeShortText


class ProfTestActivityPreference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    key: ActivityCode
    title: SafeShortText


class ProfTestPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    interests: list[ProfTestPreferenceItem] = Field(max_length=5)
    activity: ProfTestActivityPreference | None
    avoid: list[ProfTestPreferenceItem] = Field(max_length=3)


class ProfTestReason(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: CategoryCode
    title: SafeShortText
    share: ShareValue


class ProfTestDepartment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: _safe_text(32, allow_empty=True) | None = None
    name: _safe_text(200, allow_empty=True) | None = None


class ProfTestRecommendation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    rank: StrictInt = Field(ge=1, le=5)
    alternative: bool
    programKey: _safe_text(128)
    code: _safe_text(64)
    name: SafeName
    directionName: SafeName | None = None
    departments: list[ProfTestDepartment] = Field(max_length=4)
    score: ScoreValue
    activityShare: ShareValue | None = None
    reasons: list[ProfTestReason] = Field(max_length=3)
    avoids: list[ProfTestReason] = Field(max_length=3)
    reviewRows: StrictInt = Field(ge=0, le=10_000)


class ProfTestOtherProgram(BaseModel):
    """Compact remaining ranked entry; no duplicated card payload."""

    model_config = ConfigDict(extra="forbid", strict=True)

    programKey: _safe_text(128)
    code: _safe_text(64)
    name: SafeName
    score: ScoreValue


class ProfTestResultSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schemaVersion: Literal[1]
    releaseKey: ReleaseKey
    answers: ProfTestResultAnswers
    preferences: ProfTestPreferences
    recommendations: list[ProfTestRecommendation] = Field(max_length=5)
    otherPrograms: list[ProfTestOtherProgram] = Field(max_length=200)
    rankedProgramCount: StrictInt = Field(ge=0, le=100_000)
    programCount: StrictInt = Field(ge=0, le=100_000)


class ProfTestResultCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    token: TokenText
    snapshot: ProfTestResultSnapshot


class ProfTestResultStore(Protocol):
    def save(
        self,
        *,
        token_sha256: str,
        payload: dict[str, Any],
        payload_sha256: str,
    ) -> str: ...

    def resolve(self, *, token_sha256: str) -> dict[str, Any] | None: ...


class ProfTestResultError(Exception):
    """A safe, client-facing failure with no token or payload details."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class ProfTestResultStoreUnavailable(Exception):
    """The persistence adapter failed; the route maps it to a private 503."""


def token_sha256(token: str) -> str:
    """Validate the exact 256-bit base64url token and return its digest."""
    if not TOKEN_RE.fullmatch(token):
        raise ProfTestResultError(422, "invalid_token", "The result token is invalid.")
    try:
        decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError) as error:
        raise ProfTestResultError(
            422, "invalid_token", "The result token is invalid."
        ) from error
    if len(decoded) != TOKEN_BYTES:
        raise ProfTestResultError(422, "invalid_token", "The result token is invalid.")
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def canonical_payload(snapshot: ProfTestResultSnapshot) -> tuple[dict[str, Any], str]:
    """Return the canonical JSON object and its SHA-256 for idempotency checks."""
    payload = snapshot.model_dump(mode="json")
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    if len(canonical) > MAX_SNAPSHOT_BYTES:
        raise ProfTestResultError(
            413, "snapshot_too_large", "The result snapshot is too large."
        )
    return payload, hashlib.sha256(canonical).hexdigest()


class ProfTestResultService:
    """Application commands for the result snapshot vertical slice."""

    def __init__(self, store: ProfTestResultStore) -> None:
        self._store = store

    def save(self, command: ProfTestResultCreate) -> Literal["created", "existing"]:
        digest = token_sha256(command.token)
        payload, payload_digest = canonical_payload(command.snapshot)
        outcome = self._store.save(
            token_sha256=digest,
            payload=payload,
            payload_sha256=payload_digest,
        )
        if outcome == "conflict":
            raise ProfTestResultError(
                409,
                "result_token_conflict",
                "This result token already belongs to another result.",
            )
        if outcome == "created":
            return "created"
        if outcome == "existing":
            return "existing"
        raise ProfTestResultError(
            503, "result_store_unavailable", "The result could not be saved."
        )

    def resolve(self, token: str) -> ProfTestResultSnapshot:
        digest = token_sha256(token)
        payload = self._store.resolve(token_sha256=digest)
        if payload is None:
            raise ProfTestResultError(
                404, "result_not_found", "The saved result was not found."
            )
        try:
            snapshot = ProfTestResultSnapshot.model_validate(payload)
        except ValueError as error:
            raise ProfTestResultError(
                503, "result_store_unavailable", "The saved result is unavailable."
            ) from error
        return snapshot

