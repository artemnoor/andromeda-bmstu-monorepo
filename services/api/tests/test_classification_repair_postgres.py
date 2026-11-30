"""Real-PostgreSQL integration test for the classification repair pipeline.

The test is isolated from any working database.  Start a disposable PostgreSQL
16.15 container and run it explicitly:

    docker run --rm -d --name andromeda-repair-it \
      -e POSTGRES_PASSWORD=repair -e POSTGRES_USER=andromeda_test \
      -e POSTGRES_DB=academic_data_test -p 55432:5432 postgres:16.15

    $env:ACADEMIC_DATA_DATABASE_URL="postgresql+psycopg://andromeda_test:repair@127.0.0.1:55432/academic_data_test"
    $env:ACADEMIC_DATA_ENV="test"
    $env:ANDROMEDA_REPAIR_IT="1"
    $env:ANDROMEDA_REPAIR_IT_DATABASE_URL="postgresql+psycopg://andromeda_test:repair@127.0.0.1:55432/academic_data_test"
    uv run pytest services/api/tests/test_classification_repair_postgres.py -q

Without ``ANDROMEDA_REPAIR_IT=1`` the module is skipped.  The suite uses its
own ``ANDROMEDA_REPAIR_IT_DATABASE_URL`` (not the shared service variable) and
refuses the Codex production copy on port 55474, so it can only reset a
dedicated disposable container.  The guard also refuses any host other than
localhost, any database other than ``academic_data_test`` and any server other
than PostgreSQL 16.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from andromeda_api.application.classification import repair
from andromeda_api.application.classification.taxonomy import CATEGORY_NAMES
from andromeda_db.connection import verify_server_identity
from andromeda_db.migration_runner import upgrade_to_head
from andromeda_db.repositories.read_repository import (
    SQLAlchemyAcademicDataReadRepository,
)
from andromeda_db.settings import load_database_settings
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.integration

SOURCE_DIGEST = "a" * 64
RELEASE_KEY = f"it-repair:{SOURCE_DIGEST}:bmstu-2026-bundle-v5"
PRIOR_RUN_KEY = "classification:exact-input-carryover:20261026:it-prior"
PRIOR_RUN_RESULT = "b" * 64
REPAIR_IT_URL_ENV = "ANDROMEDA_REPAIR_IT_DATABASE_URL"
CODEX_COPY_PORT = 55474
FIXTURE_TABLES = (
    "subject_classifications",
    "subject_classification_runs",
    "curriculum_items",
    "study_plans",
    "educational_programs",
    "directions",
    "universities",
    "active_data_release",
    "data_releases",
    "import_batches",
)

# plan_code, chair, [(title, category, confidence, hours, semester), ...]
FIXTURE_PLANS = (
    (
        "01.03.04-03",
        "РК1",
        (
            ("Инженерная и компьютерная графика", "08", 0.55, 72, 1),
            ("Инженерная и компьютерная графика", "12", 0.67, 72, 2),
            ("Проектно-конструкторская практика", "08", 0.48, 144, 8),
            ("Физика", "02", 0.93, 108, 1),
        ),
    ),
    (
        "11.05.01-05",
        "РЛ6",
        (
            ("Испытания радиоэлектронных систем", "11", 0.35, 72, 9),
            ("Испытания радиоэлектронных систем", "16", 0.37, 72, 10),
        ),
    ),
    (
        "15.05.01-01",
        "РК2",
        (
            ("Теория механизмов и машин", "09", 0.42, 144, 4),
            ("Теория механизмов и машин", "08", 0.49, 72, 5),
        ),
    ),
    (
        "01.03.03-02",
        "ФН3",
        (
            ("Механика космического полета", "11", 0.49, 144, 8),
            ("Механика космического полета", "09", 0.45, 72, 9),
        ),
    ),
    (
        "04.04.04-01",
        "СМ5",
        (
            ("Схемотехника", "11", 0.43, 180, 6),
            ("Схемотехника", "08", 0.47, 108, 7),
        ),
    ),
    (
        "04.04.04-02",
        "МТ2",
        (
            ("Методы контроля материалов", "16", 0.9, 72, 8),
            ("Методы контроля материалов", "11", 0.3, 72, 9),
        ),
    ),
)


def _test_engine() -> Engine:
    if os.environ.get("ANDROMEDA_REPAIR_IT") != "1":
        pytest.skip("set ANDROMEDA_REPAIR_IT=1 to run the disposable PostgreSQL test")
    url = os.environ.get(REPAIR_IT_URL_ENV)
    if not url:
        pytest.skip(f"set {REPAIR_IT_URL_ENV} to the disposable PostgreSQL test DB")
    if make_url(url).port == CODEX_COPY_PORT:
        pytest.fail(
            "port 55474 is the Codex production copy; point the repair integration "
            "test at its own disposable container instead"
        )
    # load_database_settings() and alembic read the shared variable; point it at
    # the dedicated container only for this test process.
    os.environ["ACADEMIC_DATA_DATABASE_URL"] = url
    database = load_database_settings()
    engine = create_engine(database.database_url)
    try:
        with engine.connect() as connection:
            identity = verify_server_identity(connection, database)
            user = connection.execute(text("SELECT current_user")).scalar_one()
    except Exception:
        engine.dispose()
        raise
    if (
        database.environment != "test"
        or database.database_name != "academic_data_test"
        or database.database_host not in {"localhost", "127.0.0.1"}
        or identity["server_major"] != 16
        or user != "andromeda_test"
    ):
        engine.dispose()
        pytest.fail(
            "the repair integration test requires localhost academic_data_test, "
            "PostgreSQL 16 and the andromeda_test role"
        )
    return engine


@pytest.fixture(scope="module")
def engine() -> Engine:
    database = _test_engine()
    with database.begin() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS directus_read CASCADE"))
        connection.execute(text("DROP SCHEMA IF EXISTS academic_read CASCADE"))
        connection.execute(text("DROP SCHEMA IF EXISTS directus_meta CASCADE"))
        connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        connection.execute(text("CREATE SCHEMA public AUTHORIZATION andromeda_test"))
        connection.execute(text("GRANT ALL ON SCHEMA public TO andromeda_test"))
    upgrade_to_head()
    yield database
    database.dispose()


@pytest.fixture
def seeded(engine: Engine) -> dict:
    tables = ", ".join(FIXTURE_TABLES)
    with engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {tables} CASCADE"))
    return _seed(engine)


def _classification(category: str, confidence: float) -> dict:
    probabilities = {code: 0.0 for code in CATEGORY_NAMES}
    probabilities[category] = 1.0
    return {
        "taxonomy_key": "bmstu-subject-domain-16",
        "taxonomy_version": "v1",
        "category_code": category,
        "category_name": CATEGORY_NAMES[category],
        "confidence": confidence,
        "probabilities": probabilities,
        "model": "typesafe/jev",
        "run_key": PRIOR_RUN_KEY,
        "review_status": "needs_review",
        "review_reasons": ["jev_confidence_below_0.70"],
    }


def _snapshot(plan_rows: list[dict]) -> dict:
    plans: dict[str, dict] = {}
    items: dict[str, list[dict]] = {}
    for row in plan_rows:
        plan_key = row["plan_key"]
        plans.setdefault(
            plan_key,
            {
                "external_key": plan_key,
                "profile_code": row["plan_code"],
                "program_key": "program:it",
                "item_count": 0,
                "total_academic_hours": 0,
                "status": "parsed",
                "semester_totals": [],
                "study_plan_url": "https://example.invalid/plan.pdf",
                "unavailable_reason": None,
            },
        )
        items.setdefault(plan_key, []).append(
            {
                "external_key": row["external_key"],
                "study_plan_key": plan_key,
                "ordinal": row["ordinal"],
                "discipline_name": row["title"],
                "semester": row["semester"],
                "credits": "2.00",
                "hours": row["hours"],
                "workload_scope": "core",
                "general_education_category": None,
                "chair_name": row["chair"],
                "subject_classification": _classification(
                    row["category"], row["confidence"]
                ),
            }
        )
    for plan_key, plan in plans.items():
        plan["item_count"] = len(items[plan_key])
        plan["total_academic_hours"] = sum(item["hours"] for item in items[plan_key])
    return {
        "release": RELEASE_KEY,
        "programs": [{"external_key": "program:it", "name": "Интеграционная программа"}],
        "plans": sorted(plans.values(), key=lambda plan: plan["external_key"]),
        "items": items,
        "snapshot": {
            "release": {
                "release_key": RELEASE_KEY,
                "source_bundle_sha256": SOURCE_DIGEST,
                "activated_at": "2026-10-26T13:42:59Z",
                "mapper_version": "bmstu-2026-bundle-v5",
            }
        },
    }


def _seed(engine: Engine) -> dict:
    ids = {
        "university": uuid4(),
        "direction": uuid4(),
        "program": uuid4(),
        "batch": uuid4(),
        "release": uuid4(),
        "prior_run": uuid4(),
    }
    plan_rows: list[dict] = []
    item_ids: dict[str, object] = {}
    now = datetime.now(UTC)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO import_batches "
                "(id, source_bundle_sha256, mapper_version, status, started_at) "
                "VALUES (:id, :digest, 'bmstu-2026-bundle-v5', 'committed', :started)"
            ),
            {"id": ids["batch"], "digest": SOURCE_DIGEST, "started": now},
        )
        connection.execute(
            text(
                "INSERT INTO data_releases "
                "(id, release_key, source_bundle_sha256, mapper_version, batch_id, "
                " status, reconciliation_status) "
                "VALUES (:id, :key, :digest, 'bmstu-2026-bundle-v5', :batch, "
                "'committed', 'passed')"
            ),
            {
                "id": ids["release"],
                "key": RELEASE_KEY,
                "digest": SOURCE_DIGEST,
                "batch": ids["batch"],
            },
        )
        connection.execute(
            text(
                "INSERT INTO active_data_release (slot_key, release_id) "
                "VALUES ('active', :release)"
            ),
            {"release": ids["release"]},
        )
        connection.execute(
            text(
                "INSERT INTO universities (id, release_id, external_key, name) "
                "VALUES (:id, :release, 'university:it', 'МГТУ им. Н.Э. Баумана')"
            ),
            {"id": ids["university"], "release": ids["release"]},
        )
        connection.execute(
            text(
                "INSERT INTO directions "
                "(id, release_id, university_id, external_key, code, name) "
                "VALUES (:id, :release, :university, 'direction:it', '01.03.04', "
                "'Информатика и вычислительная техника')"
            ),
            {
                "id": ids["direction"],
                "release": ids["release"],
                "university": ids["university"],
            },
        )
        connection.execute(
            text(
                "INSERT INTO educational_programs "
                "(id, release_id, direction_id, external_key, code, name) "
                "VALUES (:id, :release, :direction, 'program:it', '01.03.04', "
                "'Интеграционная программа')"
            ),
            {
                "id": ids["program"],
                "release": ids["release"],
                "direction": ids["direction"],
            },
        )
        connection.execute(
            text(
                "INSERT INTO subject_classification_runs "
                "(id, release_id, external_key, taxonomy_key, taxonomy_version, "
                " provider, requested_model, resolved_model_version, prompt_version, "
                " prompt_sha256, source_bundle_sha256, source_input_sha256, "
                " result_sha256, status, expected_count, classified_count, "
                " failed_count, cost_rub, usage, started_at, completed_at) "
                "VALUES (:id, :release, :key, 'bmstu-subject-domain-16', 'v1', "
                "'polza.ai', 'typesafe/jev', 'jev-it-v1', 'prompt-v1', :prompt, "
                ":digest, :input, :result, 'complete', :expected, :expected, 0, 0, "
                "'{}', :started, :completed)"
            ),
            {
                "id": ids["prior_run"],
                "release": ids["release"],
                "key": PRIOR_RUN_KEY,
                "prompt": "c" * 64,
                "digest": SOURCE_DIGEST,
                "input": "d" * 64,
                "result": PRIOR_RUN_RESULT,
                "expected": sum(len(rows) for _code, _chair, rows in FIXTURE_PLANS),
                "started": now - timedelta(days=1),
                "completed": now - timedelta(days=1),
            },
        )
        ordinal = 0
        for plan_code, chair, rows in FIXTURE_PLANS:
            plan_key = f"study_plan:it:{plan_code}"
            plan_id = uuid4()
            connection.execute(
                text(
                    "INSERT INTO study_plans "
                    "(id, release_id, program_id, external_key, profile_link_status, "
                    " status, profile_code, total_academic_hours) "
                    "VALUES (:id, :release, :program, :key, 'verified', 'parsed', "
                    ":code, :hours)"
                ),
                {
                    "id": plan_id,
                    "release": ids["release"],
                    "program": ids["program"],
                    "key": plan_key,
                    "code": plan_code,
                    "hours": sum(row[3] for row in rows),
                },
            )
            for title, category, confidence, hours, semester in rows:
                ordinal += 1
                external_key = f"curriculum_item:{plan_key}:row:{ordinal}"
                item_id = uuid4()
                item_ids[external_key] = item_id
                connection.execute(
                    text(
                        "INSERT INTO curriculum_items "
                        "(id, release_id, study_plan_id, external_key, ordinal, "
                        " discipline_name, semester, credits, hours, chair_name) "
                        "VALUES (:id, :release, :plan, :key, :ordinal, :title, "
                        ":semester, 2.00, :hours, :chair)"
                    ),
                    {
                        "id": item_id,
                        "release": ids["release"],
                        "plan": plan_id,
                        "key": external_key,
                        "ordinal": ordinal,
                        "title": title,
                        "semester": semester,
                        "hours": hours,
                        "chair": chair,
                    },
                )
                probabilities = {code: 0.0 for code in CATEGORY_NAMES}
                probabilities[category] = 1.0
                connection.execute(
                    text(
                        "INSERT INTO subject_classifications "
                        "(id, release_id, run_id, curriculum_item_id, taxonomy_key, "
                        " taxonomy_version, category_code, input_sha256, confidence, "
                        " probabilities, jev_answer, review_reasons, review_status) "
                        "VALUES (:id, :release, :run, :item, "
                        "'bmstu-subject-domain-16', 'v1', :category, :input, "
                        ":confidence, CAST(:probabilities AS jsonb), "
                        "CAST(:answer AS jsonb), CAST(:reasons AS jsonb), "
                        "'needs_review')"
                    ),
                    {
                        "id": uuid4(),
                        "release": ids["release"],
                        "run": ids["prior_run"],
                        "item": item_id,
                        "category": category,
                        "input": "e" * 64,
                        "confidence": confidence,
                        "probabilities": json.dumps(probabilities),
                        "answer": json.dumps(
                            {"type": "choice", "choice": category, "confidence": confidence}
                        ),
                        "reasons": json.dumps(["jev_confidence_below_0.70"]),
                    },
                )
                plan_rows.append(
                    {
                        "plan_key": plan_key,
                        "plan_code": plan_code,
                        "external_key": external_key,
                        "chair": chair,
                        "title": title,
                        "category": category,
                        "confidence": confidence,
                        "hours": hours,
                        "semester": semester,
                        "ordinal": ordinal,
                    }
                )
    return {
        "engine": engine,
        "ids": ids,
        "plan_rows": plan_rows,
        "item_ids": item_ids,
        "snapshot": _snapshot(plan_rows),
    }


def _served(seeded: dict, item_ids: list) -> dict:
    with seeded["engine"].connect() as connection:
        repository = SQLAlchemyAcademicDataReadRepository(connection)
        return repository.subject_classifications_for(
            "curriculum_item", item_ids, "bmstu-subject-domain-16", "v1"
        )


def _run_rows(seeded: dict, run_key: str) -> dict:
    with seeded["engine"].connect() as connection:
        rows = connection.execute(
            text(
                "SELECT c.curriculum_item_id, c.category_code, c.review_status, "
                "       c.review_reasons, c.confidence, c.probabilities, "
                "       c.jev_answer, c.input_sha256 "
                "FROM subject_classifications c "
                "JOIN subject_classification_runs r "
                "  ON r.release_id = c.release_id AND r.id = c.run_id "
                "WHERE r.external_key = :key"
            ),
            {"key": run_key},
        ).mappings()
        return {row["curriculum_item_id"]: dict(row) for row in rows}


def _count_runs(seeded: dict) -> int:
    with seeded["engine"].connect() as connection:
        return connection.execute(
            text("SELECT count(*) FROM subject_classification_runs")
        ).scalar_one()


def _apply(seeded: dict, candidate: dict, *, dry_run: bool = False) -> dict:
    return repair.apply_package(
        seeded["engine"], candidate["package"], candidate["journal"], dry_run=dry_run
    )


def test_dry_run_reports_the_audited_base(seeded):
    candidate = repair.build_candidate(seeded["snapshot"])
    verification = candidate["verification"]
    assert verification["passed"] is True
    assert verification["within_plan_conflicts_before"] == 6
    assert verification["within_plan_conflicts_after"] == 0
    assert verification["decision_counts"] == {
        "heuristic": 1,
        "policy": 1,
        "source_confirmed": 5,
    }
    assert verification["review_status_counts"] == {
        "classified": 5,
        "needs_review": 2,
    }
    report = _apply(seeded, candidate, dry_run=True)
    assert report["status"] == "dry_run"
    assert report["planned_repairs"] == 7
    assert report["base"]["matched_count"] == 7
    assert report["base"]["drifted"] == []


def test_apply_publishes_a_mixed_sparse_run(seeded):
    candidate = repair.build_candidate(seeded["snapshot"])
    result = _apply(seeded, candidate)
    assert result["status"] == "imported"
    assert result["prior_result_sha256"] == PRIOR_RUN_RESULT
    run_key = result["run_key"]
    changes = {
        change["subject_external_key"]: change
        for change in candidate["journal"]["changes"]
    }
    item_ids = seeded["item_ids"]
    facts = _served(seeded, list(item_ids.values()))
    for external_key, change in changes.items():
        fact = facts[item_ids[external_key]]
        assert fact["run_key"] == run_key
        assert fact["category_code"] == change["category_after"]
        assert fact["review_status"] == change["review_status_after"]
        assert change["review_reasons_add"][0] in fact["review_reasons"]
    for row in seeded["plan_rows"]:
        if row["external_key"] in changes:
            continue
        fact = facts[item_ids[row["external_key"]]]
        assert fact["run_key"] == PRIOR_RUN_KEY
        assert fact["category_code"] == row["category"]
        assert fact["review_status"] == "needs_review"

    stored = _run_rows(seeded, run_key)
    assert len(stored) == len(changes) == 7
    assert {row["review_status"] for row in stored.values()} == {
        "classified",
        "needs_review",
    }
    assert {row["category_code"] for row in stored.values()} == {"08", "09", "11", "16"}
    with seeded["engine"].connect() as connection:
        metadata = connection.execute(
            text(
                "SELECT provider, requested_model, resolved_model_version, usage "
                "FROM subject_classification_runs WHERE external_key = :key"
            ),
            {"key": run_key},
        ).mappings().one()
    assert metadata["provider"] == "andromeda-category-repair"
    assert metadata["requested_model"] == "none:deterministic-rules-v2"
    assert metadata["resolved_model_version"] == "deterministic-rules-v2"
    usage = metadata["usage"]
    assert usage["decision_counts"] == {
        "heuristic": 1,
        "policy": 1,
        "source_confirmed": 5,
    }
    assert usage["decision_registry_sha256"]
    assert "source_confirmed" in usage and "heuristic" in usage
    prior = _run_rows(seeded, PRIOR_RUN_KEY)
    for external_key in changes:
        item_id = item_ids[external_key]
        assert stored[item_id]["confidence"] == prior[item_id]["confidence"]
        assert stored[item_id]["probabilities"] == prior[item_id]["probabilities"]
        assert stored[item_id]["jev_answer"] == prior[item_id]["jev_answer"]
        assert stored[item_id]["input_sha256"] == prior[item_id]["input_sha256"]


def test_second_apply_is_exactly_idempotent(seeded):
    candidate = repair.build_candidate(seeded["snapshot"])
    first = _apply(seeded, candidate)
    runs_before = _count_runs(seeded)
    second = _apply(seeded, candidate)
    assert second["status"] == "already_imported"
    assert second["state"] == "already_applied"
    assert second["run_key"] == first["run_key"]
    assert second["still_effective_rows"] == 7
    assert second["superseded_rows"] == 0
    assert _count_runs(seeded) == runs_before
    dry = _apply(seeded, candidate, dry_run=True)
    assert dry["status"] == "already_imported"
    assert _count_runs(seeded) == runs_before


def test_append_only_guards_block_mutation(seeded):
    candidate = repair.build_candidate(seeded["snapshot"])
    _apply(seeded, candidate)
    with seeded["engine"].connect() as connection:
        fact_id, run_id = connection.execute(
            text(
                "SELECT c.id, c.run_id FROM subject_classifications c "
                "JOIN subject_classification_runs r ON r.id = c.run_id "
                "WHERE r.external_key LIKE 'classification-repair:%' LIMIT 1"
            )
        ).one()
    for statement in (
        "UPDATE subject_classifications SET category_code='01' WHERE id=:id",
        "DELETE FROM subject_classifications WHERE id=:id",
    ):
        with (
            pytest.raises(DBAPIError, match="append-only"),
            seeded["engine"].begin() as connection,
        ):
            connection.execute(text(statement), {"id": fact_id})
    for statement in (
        "UPDATE subject_classification_runs SET provider='x' WHERE id=:id",
        "DELETE FROM subject_classification_runs WHERE id=:id",
    ):
        with (
            pytest.raises(DBAPIError, match="append-only"),
            seeded["engine"].begin() as connection,
        ):
            connection.execute(text(statement), {"id": run_id})


def test_rollback_restores_and_is_idempotent(seeded):
    candidate = repair.build_candidate(seeded["snapshot"])
    applied = _apply(seeded, candidate)
    rollback = repair.build_rollback_candidate(
        seeded["snapshot"],
        candidate["journal"],
        repair_run_key=applied["run_key"],
    )
    restored = _apply(seeded, rollback)
    assert restored["status"] == "imported"
    changed_keys = {
        change["subject_external_key"] for change in candidate["journal"]["changes"]
    }
    item_ids = list(seeded["item_ids"].values())
    facts = _served(seeded, item_ids)
    for row in seeded["plan_rows"]:
        fact = facts[seeded["item_ids"][row["external_key"]]]
        assert fact["category_code"] == row["category"]
        if row["external_key"] in changed_keys:
            assert fact["run_key"] == restored["run_key"]
            assert "category_rollback:rollback" in fact["review_reasons"]
        else:
            assert fact["run_key"] == PRIOR_RUN_KEY

    runs_before = _count_runs(seeded)
    again = _apply(seeded, rollback)
    assert again["status"] == "already_imported"
    assert again["state"] == "already_applied"
    assert _count_runs(seeded) == runs_before

    stale = _apply(seeded, candidate)
    assert stale["status"] == "already_imported"
    assert stale["state"] == "already_applied_superseded"
    assert stale["superseded_rows"] == 7
    assert _count_runs(seeded) == runs_before
    after = _served(seeded, item_ids)
    for row in seeded["plan_rows"]:
        assert after[seeded["item_ids"][row["external_key"]]]["category_code"] == row["category"]


def test_drifted_package_is_rejected_without_writing(seeded):
    document = json.loads(json.dumps(seeded["snapshot"]))
    for items in document["items"].values():
        for item in items:
            if item["discipline_name"] == "Инженерная и компьютерная графика":
                item["subject_classification"]["category_code"] = "03"
                break
        else:
            continue
        break
    candidate = repair.build_candidate(document)
    assert candidate["package"]["repairs"]
    runs_before = _count_runs(seeded)
    with pytest.raises(repair.RepairError, match="drifted"):
        _apply(seeded, candidate)
    assert _count_runs(seeded) == runs_before
