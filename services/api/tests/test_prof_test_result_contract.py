"""Contract tests for the shareable career-test result endpoints."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from andromeda_api.dependencies.prof_test_results import (
    get_prof_test_result_repository,
)
from andromeda_api.main import create_app
from fastapi.testclient import TestClient

TOKEN = "A" * 43
OTHER_TOKEN = "B" * 43


class FakeStore:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, dict[str, Any]]] = {}

    def save(
        self, *, token_sha256: str, payload: dict[str, Any], payload_sha256: str
    ) -> str:
        existing = self.rows.get(token_sha256)
        if existing is None:
            self.rows[token_sha256] = (payload_sha256, payload)
            return "created"
        return "existing" if existing[0] == payload_sha256 else "conflict"

    def resolve(self, *, token_sha256: str) -> dict[str, Any] | None:
        row = self.rows.get(token_sha256)
        return row[1] if row else None


def snapshot() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "releaseKey": "release:prof-qr:2026",
        "answers": {
            "interests": ["03"],
            "activity": "__no_activity_preference__",
            "avoid": ["__none__"],
            "comparisons": [{"left": "03", "right": "04", "value": 2}],
        },
        "preferences": {
            "interests": [{"code": "03", "title": "Математика"}],
            "activity": {"key": "__no_activity_preference__", "title": "Не уверен — пропустить"},
            "avoid": [],
        },
        "recommendations": [
            {
                "rank": 1,
                "alternative": False,
                "programKey": "program:1",
                "code": "09.03.01",
                "name": "Программная инженерия",
                "directionName": "Информатика и вычислительная техника",
                "departments": [{"code": "ИУ9", "name": "Программное обеспечение ЭВМ"}],
                "score": 87,
                "activityShare": 0.33,
                "reasons": [{"code": "03", "title": "Математика", "share": 0.42}],
                "avoids": [],
                "reviewRows": 1,
            }
        ],
        "otherPrograms": [
            {"programKey": "program:2", "code": "09.03.02", "name": "Системы", "score": 61}
        ],
        "rankedProgramCount": 2,
        "programCount": 2,
    }


def command(token: str = TOKEN, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"token": token, "snapshot": copy.deepcopy(body or snapshot())}


@pytest.fixture()
def client() -> TestClient:
    app = create_app()
    store = FakeStore()
    app.dependency_overrides[get_prof_test_result_repository] = lambda: store
    with TestClient(app) as test_client:
        yield test_client


def post(client: TestClient, path: str, payload: dict[str, Any], content_type: str = "application/json"):
    return client.post(path, content=json.dumps(payload), headers={"Content-Type": content_type})


def assert_private(response) -> None:
    assert response.headers["cache-control"] == "no-store"
    assert "noindex" in response.headers["x-robots-tag"]
    assert response.headers["referrer-policy"] == "no-referrer"


def test_save_is_idempotent_and_conflicts_never_overwrite(client: TestClient) -> None:
    first = post(client, "/api/v1/prof-test/results", command())
    assert first.status_code == 200
    assert first.json() == {"status": "created"}
    assert_private(first)
    assert TOKEN not in first.text

    repeated = post(client, "/api/v1/prof-test/results", command())
    assert repeated.status_code == 200
    assert repeated.json() == {"status": "existing"}
    assert_private(repeated)

    changed = snapshot()
    changed["releaseKey"] = "release:other"
    conflict = post(client, "/api/v1/prof-test/results", command(body=changed))
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "result_token_conflict"
    assert_private(conflict)


def test_resolve_returns_the_immutable_snapshot(client: TestClient) -> None:
    post(client, "/api/v1/prof-test/results", command())
    resolved = post(client, "/api/v1/prof-test/results/resolve", {"token": TOKEN})
    assert resolved.status_code == 200
    assert resolved.json()["snapshot"] == snapshot()
    assert_private(resolved)

    missing = post(client, "/api/v1/prof-test/results/resolve", {"token": OTHER_TOKEN})
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "result_not_found"
    assert_private(missing)

    invalid = post(client, "/api/v1/prof-test/results/resolve", {"token": "bad"})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_token"
    assert_private(invalid)


@pytest.mark.parametrize(
    ("mutate", "status", "code"),
    [
        (lambda body: body.update(schemaVersion=2), 422, "invalid_result"),
        (lambda body: body.update(extra="html"), 422, "invalid_result"),
        (lambda body: body["recommendations"][0].update(score=101), 422, "invalid_result"),
        (lambda body: body["recommendations"][0].update(name="<script>alert(1)</script>"), 422, "invalid_result"),
        (lambda body: body["recommendations"][0].update(score=50.5), 422, "invalid_result"),
    ],
)
def test_invalid_snapshots_are_rejected(client: TestClient, mutate, status: int, code: str) -> None:
    body = snapshot()
    mutate(body)
    response = post(client, "/api/v1/prof-test/results", command(body=body))
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert_private(response)


def test_body_limits_and_media_type_are_enforced_before_parsing(client: TestClient) -> None:
    plain = post(client, "/api/v1/prof-test/results", command(), content_type="text/plain")
    assert plain.status_code == 415
    assert plain.json()["error"]["code"] == "unsupported_media_type"
    assert_private(plain)

    large = client.post(
        "/api/v1/prof-test/results",
        content=b"{" + b" " * 70_000 + b"}",
        headers={"Content-Type": "application/json"},
    )
    assert large.status_code == 413
    assert large.json()["error"]["code"] == "request_too_large"
    assert_private(large)

    chunked = client.post(
        "/api/v1/prof-test/results/resolve",
        content=b"{}",
        headers={"Content-Type": "application/json", "Content-Length": "1"},
    )
    assert chunked.status_code in {400, 422}
    assert_private(chunked)


def test_invalid_json_and_unknown_fields_are_safe(client: TestClient) -> None:
    malformed = client.post(
        "/api/v1/prof-test/results",
        content=b'{"token": ',
        headers={"Content-Type": "application/json"},
    )
    assert malformed.status_code == 400
    assert malformed.json()["error"]["code"] == "invalid_json"
    assert_private(malformed)

    extra = post(client, "/api/v1/prof-test/results", {**command(), "html": "<b>x</b>"})
    assert extra.status_code == 422
    assert extra.json()["error"]["code"] == "invalid_result"
    assert_private(extra)


def test_openapi_documents_a_self_contained_request_body() -> None:
    app = create_app()
    document = app.openapi()
    schema = document["paths"]["/api/v1/prof-test/results"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    serialized = json.dumps(schema)
    assert "$ref" not in serialized
    assert "$defs" not in serialized
    assert schema["properties"]["token"]["pattern"] == "^[A-Za-z0-9_-]{43}$"
