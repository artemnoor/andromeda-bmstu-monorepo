"""PostgreSQL proof for saved career-test results on a disposable database.

Run with ``PROF_TEST_RESULTS_DATABASE_URL`` pointing at a freshly created local
database (never ``academic_data_test`` and never the shared acceptance DB).
"""

from __future__ import annotations

import hashlib
import os

import pytest
from alembic import command
from andromeda_api.application.settings import Settings
from andromeda_api.main import create_app
from andromeda_db.migration_config import build_alembic_config
from andromeda_db.revisions import SERVICE_SCHEMA_HEAD, current_schema_revision
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

pytestmark = pytest.mark.integration

TOKEN = "C" * 43
CONFLICT_TOKEN = "D" * 43


def _settings() -> Settings:
    raw = os.environ.get("PROF_TEST_RESULTS_DATABASE_URL", "").strip()
    if not raw:
        pytest.skip("set PROF_TEST_RESULTS_DATABASE_URL to a disposable local PostgreSQL 16 database")
    url = make_url(raw)
    if url.host not in {"localhost", "127.0.0.1"} or not url.database:
        pytest.fail("only a loopback disposable database is allowed")
    if url.database == "academic_data_test":
        pytest.fail("never write this check into the previous release's academic_data_test")
    if url.database.startswith("academic_prof_qr_acceptance"):
        pytest.fail("the acceptance database belongs to the reviewer")
    return Settings(
        database_url=raw,
        environment="test",
        database_name=url.database,
        database_host=url.host,
        db_pool_size=1,
        db_max_overflow=0,
    )


def _snapshot(release_key: str = "release:prof-qr:2026") -> dict:
    return {
        "schemaVersion": 1,
        "releaseKey": release_key,
        "answers": {
            "interests": ["03"],
            "activity": "lecture_hours",
            "avoid": [],
            "comparisons": [{"left": "03", "right": "04", "value": 1}],
        },
        "preferences": {
            "interests": [{"code": "03", "title": "Математика"}],
            "activity": {"key": "lecture_hours", "title": "Слушать и разбираться"},
            "avoid": [],
        },
        "recommendations": [
            {
                "rank": 1,
                "alternative": False,
                "programKey": "program:1",
                "code": "09.03.01",
                "name": "Программная инженерия",
                "directionName": "Информатика",
                "departments": [{"code": "ИУ9", "name": "ПО ЭВМ"}],
                "score": 91,
                "activityShare": 0.25,
                "reasons": [{"code": "03", "title": "Математика", "share": 0.5}],
                "avoids": [],
                "reviewRows": 2,
            }
        ],
        "otherPrograms": [
            {"programKey": "program:2", "code": "09.03.02", "name": "Системы", "score": 55}
        ],
        "rankedProgramCount": 2,
        "programCount": 2,
    }


@pytest.fixture(scope="module")
def migrated() -> Settings:
    settings = _settings()
    config = build_alembic_config()
    import andromeda_db.settings as database_settings

    original = database_settings.load_database_settings
    database_settings.load_database_settings = lambda: settings  # type: ignore[assignment]
    try:
        command.upgrade(config, "head")
    finally:
        database_settings.load_database_settings = original  # type: ignore[assignment]
    engine = create_engine(settings.database_url)
    try:
        assert current_schema_revision(engine) == SERVICE_SCHEMA_HEAD
    finally:
        engine.dispose()
    return settings


@pytest.fixture(scope="module", autouse=True)
def empty_results(migrated: Settings) -> None:
    """Start from an empty store so the same disposable DB can be re-run."""
    engine = create_engine(migrated.database_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE public.prof_test_saved_results"))
    finally:
        engine.dispose()


def _post(client: TestClient, path: str, body: dict, media_type: str = "application/json"):
    return client.post(path, json=body, headers={"Content-Type": media_type})


def test_real_database_roundtrip_survives_a_service_restart(migrated: Settings) -> None:
    engine = create_engine(migrated.database_url)
    try:
        with TestClient(create_app(settings=migrated, engine=engine)) as client:
            created = _post(client, "/api/v1/prof-test/results", {"token": TOKEN, "snapshot": _snapshot()})
            assert created.status_code == 200, created.text
            assert created.json() == {"status": "created"}
            repeated = _post(client, "/api/v1/prof-test/results", {"token": TOKEN, "snapshot": _snapshot()})
            assert repeated.json() == {"status": "existing"}
            conflict = _post(
                client,
                "/api/v1/prof-test/results",
                {"token": TOKEN, "snapshot": _snapshot("release:other")},
            )
            assert conflict.status_code == 409
    finally:
        engine.dispose()

    # A fresh engine and application instance read the committed row.
    restarted = create_engine(migrated.database_url)
    try:
        with TestClient(create_app(settings=migrated, engine=restarted)) as client:
            resolved = _post(client, "/api/v1/prof-test/results/resolve", {"token": TOKEN})
            assert resolved.status_code == 200, resolved.text
            assert resolved.json()["snapshot"] == _snapshot()
            assert resolved.headers["cache-control"] == "no-store"
            assert "noindex" in resolved.headers["x-robots-tag"]
    finally:
        restarted.dispose()


def _runtime_denied(engine, statement: str) -> None:
    """Every denied statement runs on its own connection with SET ROLE active."""
    with engine.connect() as connection:
        connection.execute(text("SET ROLE andromeda_api_runtime"))
        with pytest.raises(ProgrammingError):
            connection.execute(text(statement))


def test_database_stores_only_the_token_digest_and_least_privilege_role(migrated: Settings) -> None:
    token_sha256 = hashlib.sha256(TOKEN.encode("ascii")).hexdigest()
    engine = create_engine(migrated.database_url)
    try:
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT token_sha256, payload, payload_sha256 "
                    "FROM public.prof_test_saved_results WHERE token_sha256 = :digest"
                ),
                {"digest": token_sha256},
            ).one()
            assert row.token_sha256 == token_sha256
            assert TOKEN not in str(row.payload)
            assert len(row.payload_sha256) == 64
            assert connection.execute(
                text("SELECT count(*) FROM public.prof_test_saved_results")
            ).scalar_one() == 1

        with engine.connect() as connection:
            connection.execute(text("SET ROLE andromeda_api_runtime"))
            assert connection.execute(
                text("SELECT public.prof_test_saved_result_resolve(:digest)"),
                {"digest": token_sha256},
            ).scalar_one()["releaseKey"] == "release:prof-qr:2026"

        _runtime_denied(engine, "SELECT count(*) FROM public.prof_test_saved_results")
        _runtime_denied(
            engine,
            "INSERT INTO public.prof_test_saved_results "
            "(token_sha256, schema_version, release_key, payload, payload_sha256) "
            "VALUES (repeat('e', 64), 1, 'release:x', '{}'::jsonb, repeat('f', 64))",
        )
        _runtime_denied(
            engine, "UPDATE public.prof_test_saved_results SET release_key = 'x'"
        )
        _runtime_denied(engine, "DELETE FROM public.prof_test_saved_results")
    finally:
        engine.dispose()


def test_token_collision_does_not_overwrite_on_the_second_token(migrated: Settings) -> None:
    engine = create_engine(migrated.database_url)
    try:
        with TestClient(create_app(settings=migrated, engine=engine)) as client:
            created = _post(
                client,
                "/api/v1/prof-test/results",
                {"token": CONFLICT_TOKEN, "snapshot": _snapshot("release:first")},
            )
            assert created.json() == {"status": "created"}
            repeated = _post(
                client,
                "/api/v1/prof-test/results",
                {"token": CONFLICT_TOKEN, "snapshot": _snapshot("release:first")},
            )
            assert repeated.json() == {"status": "existing"}
            conflict = _post(
                client,
                "/api/v1/prof-test/results",
                {"token": CONFLICT_TOKEN, "snapshot": _snapshot("release:second")},
            )
            assert conflict.status_code == 409
            resolved = _post(
                client, "/api/v1/prof-test/results/resolve", {"token": CONFLICT_TOKEN}
            )
            assert resolved.json()["snapshot"]["releaseKey"] == "release:first"
    finally:
        engine.dispose()
