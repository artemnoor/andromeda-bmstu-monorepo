"""PostgreSQL adapter for atomic academic release publication."""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from getpass import getuser
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from andromeda_ontology.proposals import (
    ProposalDomainError,
    ProposalPublicationCommand,
    StaleProposalBaseError,
)
from sqlalchemy import Engine, Table, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

import andromeda_db.models.admission_models as _admission_models  # noqa: F401
import andromeda_db.models.catalog_models as _catalog_models  # noqa: F401
import andromeda_db.models.evidence_models as _evidence_models  # noqa: F401
import andromeda_db.models.source_models as _source_models  # noqa: F401
from andromeda_db.connection import verify_server_identity
from andromeda_db.models.base import Base
from andromeda_db.models.models import (
    ActiveDataReleaseModel,
    DataReleaseBundleArtifactModel,
    DataReleaseModel,
    ImportBatchModel,
    ReleaseActivationEventModel,
)
from andromeda_db.revisions import SERVICE_SCHEMA_HEAD, current_schema_revision

logger = logging.getLogger("andromeda_db.release_publication")
BATCH_SIZE = 500
REQUIRED_IMPORT_SCHEMA_REVISION = SERVICE_SCHEMA_HEAD
RELEASE_PUBLICATION_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"andromeda-academic-active-release-v1").digest()[:8],
    byteorder="big",
    signed=True,
)

class ReleaseProjection(Protocol):
    release_id: UUID
    release_key: str
    input_digest: str
    validator_report: dict[str, Any]
    report: dict[str, Any]
    table_rows: dict[str, list[dict[str, Any]]]
    raw_file_hashes: dict[str, str]
    expected_base_release_id: UUID | None
    expected_base_source_bundle_sha256: str | None
    release_context_present: bool
    release_archive_format: str
    release_archive_bytes: bytes
    release_archive_sha256: str


class ReleasePublicationError(RuntimeError):
    """The release projection could not be safely committed."""


class StaleReleaseBaseError(ReleasePublicationError):
    """The active canonical release no longer matches a reviewed candidate."""


@dataclass(frozen=True, slots=True)
class VerifiedClassificationBatch:
    """A complete, already-verified classification set for one candidate release.

    The batch is supplied by the reviewed release assembly step. It is inserted
    inside the same publication transaction as the typed release rows, before
    the active pointer is switched. This keeps publication fail-closed: either
    the release, its complete classification, and the active pointer commit
    together, or none of them do.
    """

    runs: Sequence[Mapping[str, Any]]
    rows: Sequence[Mapping[str, Any]]
    require_complete: bool = True
    allow_unclassified_subject_keys: Sequence[str] = ()

    def is_empty(self) -> bool:
        return not self.runs and not self.rows


CLASSIFICATION_SUBJECT_TABLES = {
    "curriculum_item": ("curriculum_items", "curriculum_item_id"),
    "catalog_course": ("catalog_courses", "catalog_course_id"),
}
CLASSIFICATION_REVIEW_STATUSES = frozenset({"classified", "needs_review"})
CLASSIFICATION_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _classification_text(value: Any, field_name: str, *, limit: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ReleasePublicationError(f"verified classification {field_name} is invalid")
    return value


def _validate_verified_classifications(
    connection: Any,
    projection: ReleaseProjection,
    batch: VerifiedClassificationBatch,
) -> tuple[dict[str, UUID], dict[tuple[str, str], UUID], dict[str, UUID]]:
    """Validate the whole classification batch against rows written in this transaction."""

    if not batch.runs and not batch.rows:
        if batch.require_complete:
            raise ReleasePublicationError(
                "verified classification batch is empty; release publication is blocked"
            )
        return {}, {}, {}

    run_keys: dict[str, Mapping[str, Any]] = {}
    for run in batch.runs:
        run_key = _classification_text(run.get("run_key"), "run_key", limit=200)
        if run_key in run_keys:
            raise ReleasePublicationError("verified classification run keys are duplicated")
        for field in (
            "taxonomy_key",
            "taxonomy_version",
            "provider",
            "requested_model",
            "resolved_model_version",
            "prompt_version",
            "source_input_sha256",
            "result_sha256",
        ):
            _classification_text(run.get(field), field, limit=200)
        if run.get("source_bundle_sha256") != projection.input_digest:
            raise ReleasePublicationError(
                "verified classification run does not belong to the candidate bundle"
            )
        if not CLASSIFICATION_SHA256_PATTERN.fullmatch(str(run.get("prompt_sha256") or "")):
            raise ReleasePublicationError("verified classification prompt digest is invalid")
        for field in ("source_input_sha256", "result_sha256"):
            if not CLASSIFICATION_SHA256_PATTERN.fullmatch(str(run.get(field) or "")):
                raise ReleasePublicationError(f"verified classification {field} is invalid")
        for field in ("started_at", "completed_at"):
            if not isinstance(run.get(field), datetime):
                raise ReleasePublicationError(f"verified classification {field} is invalid")
        run_keys[run_key] = run

    subject_rows: dict[tuple[str, str], UUID] = {}
    subject_ids_by_type: dict[str, dict[str, UUID]] = {}
    for subject_type, (table_name, _column) in CLASSIFICATION_SUBJECT_TABLES.items():
        table = Base.metadata.tables[table_name]
        rows = connection.execute(
            select(table.c.external_key, table.c.id).where(
                table.c.release_id == projection.release_id
            )
        ).mappings()
        by_key = {row["external_key"]: row["id"] for row in rows}
        subject_ids_by_type[subject_type] = by_key
        for key, subject_id in by_key.items():
            subject_rows[(subject_type, key)] = subject_id

    seen: dict[tuple[str, str], Mapping[str, Any]] = {}
    run_row_counts: dict[str, int] = {}
    for row in batch.rows:
        subject_type = str(row.get("subject_type") or "")
        if subject_type not in CLASSIFICATION_SUBJECT_TABLES:
            raise ReleasePublicationError("verified classification has an unsupported subject type")
        subject_key = _classification_text(row.get("subject_external_key"), "subject_external_key")
        identity = (subject_type, subject_key)
        if identity not in subject_rows:
            raise ReleasePublicationError(
                "verified classification references a subject outside the candidate release"
            )
        if identity in seen:
            raise ReleasePublicationError("verified classification duplicates a subject row")
        seen[identity] = row
        run_key = _classification_text(row.get("run_key"), "run_key", limit=200)
        if run_key not in run_keys:
            raise ReleasePublicationError("verified classification references an unknown run")
        if not CLASSIFICATION_SHA256_PATTERN.fullmatch(str(row.get("input_sha256") or "")):
            raise ReleasePublicationError("verified classification input digest is invalid")
        category_code = _classification_text(row.get("category_code"), "category_code", limit=8)
        review_status = row.get("review_status")
        if review_status not in CLASSIFICATION_REVIEW_STATUSES:
            raise ReleasePublicationError("verified classification review status is invalid")
        confidence = row.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float, Decimal)):
            raise ReleasePublicationError("verified classification confidence is invalid")
        if Decimal(str(confidence)) < 0 or Decimal(str(confidence)) > 1:
            raise ReleasePublicationError("verified classification confidence is out of range")
        if not isinstance(row.get("probabilities"), Mapping):
            raise ReleasePublicationError("verified classification probabilities are invalid")
        if not isinstance(row.get("jev_answer"), Mapping):
            raise ReleasePublicationError("verified classification answer is invalid")
        if not isinstance(row.get("review_reasons"), Sequence) or isinstance(
            row.get("review_reasons"), (str, bytes)
        ):
            raise ReleasePublicationError("verified classification review reasons are invalid")
        if not isinstance(category_code, str):
            raise ReleasePublicationError("verified classification category is invalid")
        run_row_counts[run_key] = run_row_counts.get(run_key, 0) + 1

    for run_key, count in run_row_counts.items():
        run = run_keys[run_key]
        if run.get("expected_count") not in (None, count) or run.get("classified_count") not in (
            None,
            count,
        ):
            raise ReleasePublicationError(
                "verified classification run counts do not match its rows"
            )
    for run_key, run in run_keys.items():
        expected = run.get("expected_count")
        if expected is not None and expected != run_row_counts.get(run_key, 0):
            raise ReleasePublicationError(
                "verified classification run does not contain every expected subject"
            )

    allowed_unclassified = {
        str(key) for key in batch.allow_unclassified_subject_keys if str(key).strip()
    }
    required_keys = {f"{subject_type}:{key}" for subject_type, key in subject_rows}
    covered_keys = {f"{subject_type}:{key}" for subject_type, key in seen}
    missing = sorted(
        key for key in required_keys - covered_keys if key not in allowed_unclassified
    )
    if batch.require_complete and missing:
        raise ReleasePublicationError(
            "verified classification is incomplete: "
            f"{len(missing)} subjects have no category (first: {missing[0]})"
        )

    taxonomy_rows: dict[tuple[str, str], set[str]] = {}
    taxonomies = Base.metadata.tables["subject_taxonomies"]
    categories = Base.metadata.tables["subject_taxonomy_categories"]
    for taxonomy_key, taxonomy_version in {
        (str(run["taxonomy_key"]), str(run["taxonomy_version"])) for run in run_keys.values()
    }:
        exists = connection.execute(
            select(taxonomies.c.taxonomy_key).where(
                taxonomies.c.taxonomy_key == taxonomy_key,
                taxonomies.c.taxonomy_version == taxonomy_version,
            )
        ).scalar_one_or_none()
        if exists is None:
            raise ReleasePublicationError("verified classification uses an unknown taxonomy")
        taxonomy_rows[(taxonomy_key, taxonomy_version)] = {
            row[0]
            for row in connection.execute(
                select(categories.c.category_code).where(
                    categories.c.taxonomy_key == taxonomy_key,
                    categories.c.taxonomy_version == taxonomy_version,
                )
            )
        }
    for row in batch.rows:
        taxonomy_key = str(run_keys[str(row["run_key"])]["taxonomy_key"])
        taxonomy_version = str(run_keys[str(row["run_key"])]["taxonomy_version"])
        if str(row["category_code"]) not in taxonomy_rows[(taxonomy_key, taxonomy_version)]:
            raise ReleasePublicationError(
                "verified classification uses a category outside its taxonomy"
            )
    return subject_ids_by_type, subject_rows, run_keys


def _insert_verified_classifications(
    connection: Any,
    projection: ReleaseProjection,
    batch: VerifiedClassificationBatch,
) -> dict[str, Any]:
    """Insert the complete verified classification inside the publication transaction."""

    if batch.is_empty():
        return {"required": batch.require_complete, "runs": 0, "facts": 0}
    subject_ids_by_type, _subject_rows, run_keys = _validate_verified_classifications(
        connection, projection, batch
    )
    runs_table = Base.metadata.tables["subject_classification_runs"]
    facts_table = Base.metadata.tables["subject_classifications"]
    run_ids: dict[str, UUID] = {}
    run_row_counts: dict[str, int] = {}
    for row in batch.rows:
        run_row_counts[str(row["run_key"])] = run_row_counts.get(str(row["run_key"]), 0) + 1
    run_payloads: list[dict[str, Any]] = []
    for run_key, run in run_keys.items():
        count = run_row_counts.get(run_key, 0)
        if count == 0:
            continue
        run_id = uuid4()
        run_ids[run_key] = run_id
        run_payloads.append(
            {
                "id": run_id,
                "release_id": projection.release_id,
                "external_key": run_key,
                "taxonomy_key": run["taxonomy_key"],
                "taxonomy_version": run["taxonomy_version"],
                "provider": run["provider"],
                "requested_model": run["requested_model"],
                "resolved_model_version": run["resolved_model_version"],
                "prompt_version": run["prompt_version"],
                "prompt_sha256": run["prompt_sha256"],
                "source_bundle_sha256": projection.input_digest,
                "source_input_sha256": run["source_input_sha256"],
                "result_sha256": run["result_sha256"],
                "status": "complete",
                "expected_count": count,
                "classified_count": count,
                "failed_count": 0,
                "cost_rub": run.get("cost_rub"),
                "usage": run.get("usage"),
                "started_at": run["started_at"],
                "completed_at": run["completed_at"],
            }
        )
    if run_payloads:
        connection.execute(insert(runs_table), run_payloads)
    fact_payloads: list[dict[str, Any]] = []
    for row in batch.rows:
        subject_type = str(row["subject_type"])
        run = run_keys[str(row["run_key"])]
        subject_id = subject_ids_by_type[subject_type][
            str(row["subject_external_key"])
        ]
        fact_payloads.append(
            {
                "id": uuid4(),
                "release_id": projection.release_id,
                "run_id": run_ids[str(row["run_key"])],
                "catalog_course_id": (
                    subject_id if subject_type == "catalog_course" else None
                ),
                "curriculum_item_id": (
                    subject_id if subject_type == "curriculum_item" else None
                ),
                "taxonomy_key": run["taxonomy_key"],
                "taxonomy_version": run["taxonomy_version"],
                "category_code": str(row["category_code"]),
                "input_sha256": str(row["input_sha256"]),
                "confidence": Decimal(str(row["confidence"])),
                "probabilities": dict(row["probabilities"]),
                "jev_answer": dict(row["jev_answer"]),
                "review_reasons": list(row["review_reasons"]),
                "review_status": str(row["review_status"]),
            }
        )
    for offset in range(0, len(fact_payloads), BATCH_SIZE):
        connection.execute(insert(facts_table), fact_payloads[offset : offset + BATCH_SIZE])

    facts_in_db = int(
        connection.execute(
            select(func.count())
            .select_from(facts_table)
            .where(facts_table.c.release_id == projection.release_id)
        ).scalar_one()
    )
    if facts_in_db != len(fact_payloads):
        raise ReleasePublicationError(
            "verified classification row count did not reconcile inside publication"
        )
    return {
        "required": batch.require_complete,
        "runs": len(run_payloads),
        "facts": len(fact_payloads),
        "run_keys": sorted(run_ids),
        "run_counts": {key: run_row_counts[key] for key in sorted(run_ids)},
    }


def _safe_failure_code(error: Exception) -> str:
    if isinstance(error, StaleReleaseBaseError):
        return "STALE_ACTIVE_RELEASE"
    if isinstance(error, ReleasePublicationError):
        return "BUNDLE_RECONCILIATION_FAILED"
    if isinstance(error, IntegrityError):
        return "DATABASE_CONSTRAINT_FAILED"
    if isinstance(error, OperationalError):
        return "DATABASE_OPERATION_FAILED"
    return "IMPORT_TRANSACTION_FAILED"

TABLE_INSERT_ORDER = (
    "source_artifacts",
    "universities",
    "directions",
    "departments",
    "admission_campaigns",
    "funding_types",
    "quota_types",
    "admission_exams",
    "educational_programs",
    "direction_departments",
    "educational_program_departments",
    "catalog_courses",
    "study_plans",
    "curriculum_items",
    "campaign_calendar_events",
    "program_offerings",
    "competition_pools",
    "competition_pool_offerings",
    "admission_requirement_sets",
    "admission_requirement_nodes",
    "offering_requirement_links",
    "tuition_assertions",
    "historical_admission_statistics",
    "admission_statistics",
    "individual_achievement_policies",
    "admission_documents",
    "admission_document_pages",
    "admission_result_sources",
    "source_relationships",
    "manual_review_items",
    "source_observations",
    "source_evidence",
    "university_evidence",
    "direction_evidence",
    "department_evidence",
    "direction_department_evidence",
    "program_evidence",
    "program_department_evidence",
    "catalog_course_evidence",
    "study_plan_evidence",
    "curriculum_evidence",
    "campaign_evidence",
    "calendar_event_evidence",
    "offering_evidence",
    "competition_pool_evidence",
    "pool_offering_evidence",
    "place_quota_evidence",
    "requirement_set_evidence",
    "requirement_node_evidence",
    "offering_requirement_evidence",
    "tuition_evidence",
    "historical_statistic_evidence",
    "admission_statistic_evidence",
    "achievement_evidence",
    "admission_document_evidence",
    "admission_document_page_evidence",
    "admission_result_source_evidence",
    "source_relationship_evidence",
    "manual_review_evidence",
    "exam_evidence",
    "funding_type_evidence",
    "quota_type_evidence",
)

def _validate_projection(projection: ReleaseProjection) -> None:
    if projection.validator_report.get("valid") is not True:
        raise ReleasePublicationError("only a successfully validated bundle can be imported")
    if (
        projection.release_archive_format not in {"source_zip_v1", "directory_zip_v1"}
        or not projection.release_archive_bytes
        or hashlib.sha256(projection.release_archive_bytes).hexdigest()
        != projection.release_archive_sha256
    ):
        raise ReleasePublicationError("release bundle archive is missing or failed its SHA-256 check")
    expected_observations = projection.report.get("source_observations_expected")
    actual_observations = len(projection.table_rows.get("source_observations", []))
    if expected_observations != actual_observations:
        raise ReleasePublicationError("source observation count does not reconcile with input rows")
    unknown_tables = set(projection.table_rows) - set(Base.metadata.tables)
    if unknown_tables:
        raise ReleasePublicationError("mapping contains a table not present in the service schema")
    missing_order = set(projection.table_rows) - set(TABLE_INSERT_ORDER)
    if missing_order:
        raise ReleasePublicationError(
            "mapping contains a table with no declared foreign-key insert order"
        )
    for table_name, rows in projection.table_rows.items():
        seen_keys: set[str] = set()
        for row in rows:
            if row.get("release_id") != projection.release_id:
                raise ReleasePublicationError(f"{table_name} contains a row for another release")
            key = row.get("external_key")
            if not isinstance(key, str) or not key:
                raise ReleasePublicationError(f"{table_name} contains a row without an external key")
            if key in seen_keys:
                raise ReleasePublicationError(f"{table_name} contains duplicate external keys")
            seen_keys.add(key)

def _insert_projection_rows(connection: Any, projection: ReleaseProjection) -> dict[str, int]:
    inserted: dict[str, int] = {}
    for table_name in TABLE_INSERT_ORDER:
        rows = projection.table_rows.get(table_name, [])
        if not rows:
            continue
        table = Base.metadata.tables[table_name]
        chunk_count = (len(rows) + BATCH_SIZE - 1) // BATCH_SIZE
        for ordinal, offset in enumerate(range(0, len(rows), BATCH_SIZE), start=1):
            chunk = rows[offset : offset + BATCH_SIZE]
            try:
                connection.execute(insert(table), chunk)
            except SQLAlchemyError as error:
                original_error = getattr(error, "orig", None)
                diagnostic = getattr(original_error, "diag", None)
                logger.error(
                    "bundle import table chunk rejected",
                    extra={
                        "event": "bundle.import.chunk_rejected",
                        "phase": "database_write",
                        "input_digest": projection.input_digest,
                        "release_key": projection.release_key,
                        "table": table_name,
                        "chunk_ordinal": ordinal,
                        "chunk_count": chunk_count,
                        "chunk_size": len(chunk),
                        "source_key": (
                            str(chunk[0].get("external_key", ""))[:160] if chunk else None
                        ),
                        "sqlstate": getattr(original_error, "sqlstate", None),
                        "constraint_name": getattr(diagnostic, "constraint_name", None),
                        "database_table": getattr(diagnostic, "table_name", None),
                        "database_column": getattr(diagnostic, "column_name", None),
                        "database_exception_type": (
                            type(original_error).__name__ if original_error is not None else None
                        ),
                        "outcome": "rejected",
                    },
                )
                raise
            logger.info(
                "bundle import chunk written",
                extra={
                    "event": "bundle.import.chunk_written",
                    "phase": "database_write",
                    "input_digest": projection.input_digest,
                    "release_key": projection.release_key,
                    "table": table_name,
                    "chunk_ordinal": ordinal,
                    "chunk_count": chunk_count,
                    "chunk_size": len(chunk),
                    "outcome": "inserted",
                },
            )
        inserted[table_name] = len(rows)
    return inserted

def _reconcile_database(connection: Any, projection: ReleaseProjection) -> dict[str, Any]:
    actual_table_counts: dict[str, int] = {}
    for table_name, expected_count in sorted(
        (name, len(rows)) for name, rows in projection.table_rows.items()
    ):
        table = Base.metadata.tables[table_name]
        actual_count = connection.execute(
            select(func.count())
            .select_from(table)
            .where(table.c.release_id == projection.release_id)
        ).scalar_one()
        actual_table_counts[table_name] = int(actual_count)
        if int(actual_count) != expected_count:
            raise ReleasePublicationError(f"row count did not reconcile for {table_name}")

    observed_dataset_counts = {
        str(dataset_name): int(count)
        for dataset_name, count in connection.execute(
            select(
                Base.metadata.tables["source_observations"].c.dataset_name,
                func.count(),
            )
            .where(
                Base.metadata.tables["source_observations"].c.release_id == projection.release_id
            )
            .group_by(Base.metadata.tables["source_observations"].c.dataset_name)
        ).all()
    }
    expected_dataset_counts = {
        name.removesuffix(".jsonl"): count
        for name, count in projection.report["source_dataset_counts"].items()
    }
    expected_dataset_counts.update(
        {
            "source_artifacts": projection.report["source_manifest_count"],
            "manual_review.csv": projection.report["manual_review_count"],
            "user_confirmed_study_plan_links": projection.report[
                "confirmed_study_plan_link_observations"
            ],
            "user_confirmed_study_plan_links_manifest": projection.report.get(
                "confirmed_study_plan_link_manifest_observations", 0
            ),
        }
    )
    expected_dataset_counts = {
        name: count for name, count in expected_dataset_counts.items() if count > 0
    }
    if observed_dataset_counts != expected_dataset_counts:
        raise ReleasePublicationError("source observation datasets do not reconcile with input files")

    operator_counts = {
        str(operator): int(count)
        for operator, count in connection.execute(
            select(
                Base.metadata.tables["admission_requirement_nodes"].c.operator,
                func.count(),
            )
            .where(
                Base.metadata.tables["admission_requirement_nodes"].c.release_id
                == projection.release_id,
                Base.metadata.tables["admission_requirement_nodes"].c.node_kind == "operator",
            )
            .group_by(Base.metadata.tables["admission_requirement_nodes"].c.operator)
        ).all()
        if operator is not None
    }
    if operator_counts != projection.report["requirement_operator_counts"]:
        raise ReleasePublicationError("AND/OR/AT_LEAST operator counts changed during import")
    if projection.report["excluded_olympiad_rows"] != 0:
        raise ReleasePublicationError("forbidden olympiad rows are present in the mapping")
    if projection.report["excluded_personal_applicant_rows"] != 0:
        raise ReleasePublicationError("forbidden personal applicant rows are present in the mapping")
    return {
        "table_counts": actual_table_counts,
        "source_observation_counts": observed_dataset_counts,
        "requirement_operator_counts": operator_counts,
        "explicit_relationship_count": actual_table_counts.get("source_relationships", 0),
        "manual_review_count": actual_table_counts.get("manual_review_items", 0),
        "reconciled": True,
    }

def _record_failed_batch(
    engine: Engine,
    projection: ReleaseProjection,
    failure_code: str,
) -> None:
    try:
        with engine.begin() as connection:
            connection.execute(
                insert(ImportBatchModel).values(
                    id=uuid4(),
                    source_bundle_sha256=projection.input_digest,
                    mapper_version=projection.report["mapper_version"],
                    status="failed",
                    finished_at=datetime.now(UTC),
                    validation_report=projection.validator_report,
                    row_counts=projection.report,
                    failure_code=failure_code,
                )
            )
    except SQLAlchemyError:
        logger.exception(
            "failed import batch metadata could not be recorded",
            extra={
                "event": "bundle.import.failure_audit_failed",
                "input_digest": projection.input_digest,
                "outcome": failure_code,
            },
        )

def publish_projection(
    engine: Engine,
    settings: Any,
    projection: ReleaseProjection,
    *,
    actor: str | None = None,
    before_activation: Callable[[], None] | None = None,
    verified_classifications: VerifiedClassificationBatch | None = None,
    proposals: Sequence[ProposalPublicationCommand] = (),
    idempotency_key: str | None = None,
    request_hash: str | None = None,
) -> dict[str, Any]:
    """Write one release transactionally and update the active pointer last.

    ``verified_classifications`` is optional for backwards compatibility. When
    supplied, every fact is inserted and reconciled in the same database
    transaction as the release rows, before the active pointer changes. The
    legacy zero-argument ``before_activation`` hook keeps its original place and
    contract for existing tests and callers.
    """

    _validate_projection(projection)
    if bool(idempotency_key) != bool(request_hash):
        raise ReleasePublicationError(
            "publication idempotency key and request hash must be provided together"
        )
    if idempotency_key is not None and (
        not idempotency_key.strip()
        or idempotency_key != idempotency_key.strip()
        or len(idempotency_key) > 256
        or len(request_hash or "") != 64
        or any(character not in "0123456789abcdef" for character in request_hash or "")
    ):
        raise ReleasePublicationError("publication idempotency identity is invalid")
    if proposals and idempotency_key is None:
        raise ReleasePublicationError(
            "proposal publication requires a stable idempotency key and request hash"
        )
    with engine.connect() as connection:
        identity = verify_server_identity(connection, settings)
    revision = current_schema_revision(engine)
    if revision != REQUIRED_IMPORT_SCHEMA_REVISION:
        raise ReleasePublicationError(
            f"service schema must be at {REQUIRED_IMPORT_SCHEMA_REVISION} before import"
        )

    actor_name = (actor or getuser()).strip()
    if not actor_name or len(actor_name) > 256:
        raise ReleasePublicationError("operator identity must contain 1 to 256 characters")
    batch_id = uuid4()
    now = datetime.now(UTC)
    active_table = cast(Table, ActiveDataReleaseModel.__table__)
    release_table = cast(Table, DataReleaseModel.__table__)
    archive_table = cast(Table, DataReleaseBundleArtifactModel.__table__)
    activation_table = cast(Table, ReleaseActivationEventModel.__table__)
    batch_table = cast(Table, ImportBatchModel.__table__)

    try:
        with engine.begin() as connection:
            connection.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": RELEASE_PUBLICATION_LOCK_KEY},
            )
            active_release_id = connection.execute(
                select(active_table.c.release_id)
                .where(active_table.c.slot_key == "active")
                .with_for_update()
            ).scalar_one_or_none()
            if idempotency_key is not None:
                prior_command = connection.execute(
                    select(
                        batch_table.c.id.label("batch_id"),
                        batch_table.c.status.label("batch_status"),
                        batch_table.c.source_bundle_sha256,
                        batch_table.c.mapper_version,
                        batch_table.c.publication_request_hash,
                        release_table.c.id.label("release_id"),
                        release_table.c.release_key,
                        release_table.c.status.label("release_status"),
                    )
                    .select_from(
                        batch_table.join(release_table, release_table.c.batch_id == batch_table.c.id)
                    )
                    .where(batch_table.c.publication_idempotency_key == idempotency_key)
                ).one_or_none()
                if prior_command is not None:
                    if prior_command.publication_request_hash != request_hash:
                        raise ReleasePublicationError(
                            "publication idempotency key was already used with a different request"
                        )
                    if (
                        prior_command.batch_status != "committed"
                        or prior_command.release_status != "committed"
                        or prior_command.source_bundle_sha256 != projection.input_digest
                        or prior_command.mapper_version != projection.report["mapper_version"]
                    ):
                        raise ReleasePublicationError(
                            "publication idempotency record does not match the committed request"
                        )
                    prior_activation = connection.execute(
                        select(
                            activation_table.c.previous_release_id,
                            activation_table.c.actor,
                        )
                        .where(
                            activation_table.c.operation == "publish",
                            activation_table.c.active_release_id == prior_command.release_id,
                        )
                        .order_by(activation_table.c.occurred_at.desc())
                        .limit(1)
                    ).one_or_none()
                    replay_result = {
                        "outcome": "idempotent_replay",
                        "reason": "publication_command_already_committed",
                        "actor": prior_activation.actor if prior_activation else actor_name,
                        "input_digest": projection.input_digest,
                        "release_id": str(prior_command.release_id),
                        "release_key": prior_command.release_key,
                        "batch_id": str(prior_command.batch_id),
                        "previous_active_release_id": (
                            str(prior_activation.previous_release_id)
                            if prior_activation and prior_activation.previous_release_id
                            else None
                        ),
                        "active_release_id": (
                            str(active_release_id) if active_release_id else None
                        ),
                        "database_name": identity["database_name"],
                        "schema_revision": revision,
                        "mapping": projection.report,
                    }
                    if proposals:
                        replay_result["published_proposal_ids"] = [
                            str(command.proposal_id)
                            for command in sorted(proposals, key=lambda item: str(item.proposal_id))
                        ]
                    return replay_result
            existing = connection.execute(
                select(
                    release_table.c.id,
                    release_table.c.status,
                    release_table.c.source_bundle_sha256,
                ).where(
                    release_table.c.source_bundle_sha256 == projection.input_digest,
                    release_table.c.mapper_version == projection.report["mapper_version"],
                )
            ).one_or_none()
            if existing is not None and existing.status == "committed":
                if active_release_id == existing.id:
                    if proposals:
                        raise ReleasePublicationError(
                            "reviewed proposal bundle is already active under a different command key"
                        )
                    return {
                        "outcome": "no_op",
                        "reason": "bundle_digest_and_mapper_version_already_active",
                        "input_digest": projection.input_digest,
                        "release_id": str(existing.id),
                        "release_key": projection.release_key,
                        "active_release_id": str(active_release_id),
                        "database_name": identity["database_name"],
                        "schema_revision": revision,
                        "mapping": projection.report,
                    }
                raise ReleasePublicationError(
                    "bundle was already committed as an inactive release; use explicit rollback"
                )

            expected_active_id = (
                projection.expected_base_release_id
                if projection.release_context_present
                else None
            )
            if active_release_id != expected_active_id:
                raise StaleReleaseBaseError(
                    "candidate base is stale: active release changed; export, diff, and review again"
                )
            if expected_active_id is not None:
                active_digest = connection.execute(
                    select(release_table.c.source_bundle_sha256).where(
                        release_table.c.id == expected_active_id
                    )
                ).scalar_one_or_none()
                if active_digest != projection.expected_base_source_bundle_sha256:
                    raise StaleReleaseBaseError(
                        "candidate base digest does not match the locked active release"
                    )

            connection.execute(
                insert(batch_table).values(
                    id=batch_id,
                    source_bundle_sha256=projection.input_digest,
                    mapper_version=projection.report["mapper_version"],
                    status="staging",
                    started_at=now,
                    validation_report=projection.validator_report,
                    row_counts=projection.report,
                    publication_idempotency_key=idempotency_key,
                    publication_request_hash=request_hash,
                )
            )
            connection.execute(
                insert(release_table).values(
                    id=projection.release_id,
                    release_key=projection.release_key,
                    source_bundle_sha256=projection.input_digest,
                    mapper_version=projection.report["mapper_version"],
                    batch_id=batch_id,
                    status="staging",
                    schema_revision=revision,
                    reconciliation_status=None,
                    reconciliation_summary=None,
                    created_at=now,
                    committed_at=None,
                )
            )
            connection.execute(
                insert(archive_table).values(
                    release_id=projection.release_id,
                    archive_format=projection.release_archive_format,
                    archive_bytes=projection.release_archive_bytes,
                    archive_sha256=projection.release_archive_sha256,
                    created_at=now,
                )
            )
            inserted_counts = _insert_projection_rows(connection, projection)
            reconciliation = _reconcile_database(connection, projection)
            classification_summary = _insert_verified_classifications(
                connection, projection, verified_classifications
            ) if verified_classifications is not None else {
                "required": False,
                "runs": 0,
                "facts": 0,
            }
            report_payload = {
                **projection.report,
                "source_file_sha256": projection.raw_file_hashes,
                "release_bundle_archive": {
                    "format": projection.release_archive_format,
                    "sha256": projection.release_archive_sha256,
                    "byte_size": len(projection.release_archive_bytes),
                },
                "database_reconciliation": reconciliation,
                "verified_classification": classification_summary,
                "database_name": identity["database_name"],
                "schema_revision": revision,
                "committed_at": now.isoformat(),
            }
            if before_activation is not None:
                before_activation()

            previous_active = active_release_id
            connection.execute(
                update(release_table)
                .where(release_table.c.id == projection.release_id)
                .values(
                    status="committed",
                    reconciliation_status=(
                        "passed_with_gaps"
                        if projection.report["warnings"]
                        or projection.report["unresolved_exact_references"]
                        or projection.validator_report.get("warnings")
                        else "passed"
                    ),
                    reconciliation_summary=report_payload,
                    committed_at=now,
                )
            )
            connection.execute(
                update(batch_table)
                .where(batch_table.c.id == batch_id)
                .values(status="committed", finished_at=now, row_counts=report_payload)
            )
            published_proposal_ids: tuple[UUID, ...] = ()
            if proposals:
                from andromeda_db.repositories.proposals import (
                    publish_proposals_in_transaction,
                )

                try:
                    published_proposal_ids = publish_proposals_in_transaction(
                        connection,
                        proposals,
                        release_id=projection.release_id,
                        occurred_at=now,
                    )
                except StaleProposalBaseError as error:
                    raise StaleReleaseBaseError(
                        "candidate base is stale: proposal base does not match the locked active release"
                    ) from error
            connection.execute(
                pg_insert(active_table)
                .values(slot_key="active", release_id=projection.release_id, changed_at=now)
                .on_conflict_do_update(
                    index_elements=[active_table.c.slot_key],
                    set_={"release_id": projection.release_id, "changed_at": now},
                )
            )
            connection.execute(
                insert(activation_table).values(
                    id=uuid4(),
                    operation="publish",
                    previous_release_id=previous_active,
                    active_release_id=projection.release_id,
                    expected_active_release_id=expected_active_id,
                    source_bundle_sha256=projection.input_digest,
                    actor=actor_name,
                    reason=None,
                    occurred_at=now,
                )
            )
        result = {
            "outcome": "committed",
            "actor": actor_name,
            "input_digest": projection.input_digest,
            "release_id": str(projection.release_id),
            "release_key": projection.release_key,
            "batch_id": str(batch_id),
            "previous_active_release_id": str(previous_active) if previous_active else None,
            "active_release_id": str(projection.release_id),
            "database_name": identity["database_name"],
            "schema_revision": revision,
            "inserted_counts": inserted_counts,
            "reconciliation": reconciliation,
            "verified_classification": classification_summary,
            "mapping": projection.report,
        }
        if published_proposal_ids:
            result["published_proposal_ids"] = [
                str(proposal_id) for proposal_id in published_proposal_ids
            ]
        logger.info(
            "bundle release committed and activated",
            extra={
                "event": "bundle.import.activated",
                "phase": "activation",
                "input_digest": projection.input_digest,
                "release_key": projection.release_key,
                "batch_id": str(batch_id),
                "database_name": identity["database_name"],
                "outcome": "committed",
            },
        )
        return result
    except (
        SQLAlchemyError,
        ProposalDomainError,
        ReleasePublicationError,
        RuntimeError,
        ValueError,
        TypeError,
        OSError,
    ) as error:
        # Normalize database, domain, and callback failures only after the
        # transaction context has rolled back.
        failure_code = _safe_failure_code(error)
        _record_failed_batch(engine, projection, failure_code)
        original_error = getattr(error, "orig", None)
        diagnostic = getattr(original_error, "diag", None)
        logger.error(
            "bundle import transaction rolled back",
            extra={
                "event": "bundle.import.rolled_back",
                "phase": "database_write",
                "input_digest": projection.input_digest,
                "release_key": projection.release_key,
                "batch_id": str(batch_id),
                "failure_code": failure_code,
                "failure_reason": (
                    str(error)[:200] if isinstance(error, ReleasePublicationError) else None
                ),
                "exception_type": type(error).__name__,
                "sqlstate": getattr(original_error, "sqlstate", None),
                "constraint_name": getattr(diagnostic, "constraint_name", None),
                "database_table": getattr(diagnostic, "table_name", None),
                "database_column": getattr(diagnostic, "column_name", None),
                "outcome": "rolled_back",
            },
        )
        safe_detail = str(error) if isinstance(error, ReleasePublicationError) else failure_code
        error_type = StaleReleaseBaseError if isinstance(error, StaleReleaseBaseError) else ReleasePublicationError
        raise error_type(
            f"bundle import rolled back: {failure_code}: {safe_detail}"
        ) from None


def reconcile_release_projection(engine: Engine, projection: ReleaseProjection) -> dict[str, Any]:
    """Reconcile an exported projection against persisted rows without mutation."""

    with engine.connect() as connection:
        return _reconcile_database(connection, projection)
