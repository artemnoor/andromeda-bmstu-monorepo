"""Persistence operations for release-scoped subject classifications."""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, and_, func, insert, select

from andromeda_db.models import catalog_models as _catalog_models  # noqa: F401
from andromeda_db.models import models as _lifecycle_models  # noqa: F401
from andromeda_db.models import (
    subject_classification_models as _classification_models,  # noqa: F401
)
from andromeda_db.models.base import Base

REVIEW_STATUSES = frozenset({"classified", "needs_review"})


class ClassificationPersistenceError(RuntimeError):
    """A classification batch no longer matches the active database release."""


def load_active_classification_subjects(engine: Engine) -> dict[str, Any]:
    """Read active release identity and the exact catalog rows eligible for classification."""

    metadata = Base.metadata
    releases = metadata.tables["data_releases"]
    active = metadata.tables["active_data_release"]
    result: dict[str, Any] = {"release": None, "subjects": {}}
    with engine.connect() as connection:
        release = (
            connection.execute(
                select(
                    releases.c.id,
                    releases.c.source_bundle_sha256,
                    releases.c.release_key,
                    active.c.release_id,
                )
                .select_from(active.join(releases, active.c.release_id == releases.c.id))
                .where(active.c.slot_key == "active")
            )
            .mappings()
            .one_or_none()
        )
        if release is None:
            raise ClassificationPersistenceError(
                "the target database has no active data release"
            )
        result["release"] = dict(release)
        release_id = release["release_id"]
        for subject_type, table_name, name_column in (
            ("catalog_course", "catalog_courses", "name"),
            ("curriculum_item", "curriculum_items", "discipline_name"),
        ):
            table = metadata.tables[table_name]
            rows = connection.execute(
                select(
                    table.c.id,
                    table.c.external_key,
                    table.c[name_column].label("subject_name"),
                ).where(table.c.release_id == release_id)
            ).mappings()
            result["subjects"][subject_type] = [dict(row) for row in rows]
    return result


def persist_classification_batch(
    engine: Engine,
    *,
    expected_release_id: UUID,
    expected_source_digest: str,
    run_key: str,
    run_row: dict[str, Any],
    classification_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Atomically insert one complete run, provided its release is still active."""

    metadata = Base.metadata
    releases = metadata.tables["data_releases"]
    active = metadata.tables["active_data_release"]
    runs = metadata.tables["subject_classification_runs"]
    classifications = metadata.tables["subject_classifications"]
    with engine.begin() as connection:
        release = (
            connection.execute(
                select(
                    releases.c.id,
                    releases.c.source_bundle_sha256,
                    releases.c.release_key,
                )
                .select_from(active.join(releases, active.c.release_id == releases.c.id))
                .where(active.c.slot_key == "active")
                .with_for_update(of=active)
            )
            .mappings()
            .one_or_none()
        )
        if release is None:
            raise ClassificationPersistenceError(
                "the target database has no active data release"
            )
        if (
            release["id"] != expected_release_id
            or release["source_bundle_sha256"] != expected_source_digest
        ):
            raise ClassificationPersistenceError(
                "active release changed while the classification package was being imported"
            )

        existing = (
            connection.execute(
                select(runs.c.result_sha256, runs.c.classified_count).where(
                    runs.c.release_id == expected_release_id,
                    runs.c.external_key == run_key,
                )
            )
            .mappings()
            .one_or_none()
        )
        if existing is not None:
            if existing["result_sha256"] != run_row["result_sha256"]:
                raise ClassificationPersistenceError(
                    "classification run key conflicts with stored facts"
                )
            return {
                "status": "already_imported",
                "release_key": release["release_key"],
                "run_key": run_key,
                "classified_count": existing["classified_count"],
                "result_sha256": existing["result_sha256"],
            }

        connection.execute(insert(runs).values(run_row))
        for offset in range(0, len(classification_rows), 500):
            connection.execute(
                insert(classifications), classification_rows[offset : offset + 500]
            )
    return {
        "status": "imported",
        "release_key": release["release_key"],
        "run_key": run_key,
        "classified_count": len(classification_rows),
        "result_sha256": run_row["result_sha256"],
    }


def _valid_digest(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _latest_classification_facts(
    connection: Any,
    *,
    release_id: UUID,
    taxonomy_key: str,
    taxonomy_version: str,
    subject_type: str,
    subject_ids: list[UUID],
) -> dict[UUID, dict[str, Any]]:
    """Return the fact the public reader would serve for each typed subject row."""

    if subject_type == "catalog_course":
        target_column_name = "catalog_course_id"
    elif subject_type == "curriculum_item":
        target_column_name = "curriculum_item_id"
    else:
        raise ClassificationPersistenceError(f"unsupported subject type {subject_type!r}")
    if not subject_ids:
        return {}
    metadata = Base.metadata
    classifications = metadata.tables["subject_classifications"]
    runs = metadata.tables["subject_classification_runs"]
    target_column = classifications.c[target_column_name]
    ranked = (
        select(
            target_column.label("subject_id"),
            classifications.c.category_code,
            classifications.c.input_sha256,
            classifications.c.confidence,
            classifications.c.probabilities,
            classifications.c.jev_answer,
            classifications.c.review_reasons,
            classifications.c.review_status,
            runs.c.external_key.label("run_key"),
            func.row_number()
            .over(
                partition_by=target_column,
                order_by=(runs.c.completed_at.desc(), runs.c.id.desc()),
            )
            .label("result_rank"),
        )
        .select_from(
            classifications.join(
                runs,
                and_(
                    classifications.c.release_id == runs.c.release_id,
                    classifications.c.run_id == runs.c.id,
                ),
            )
        )
        .where(
            classifications.c.release_id == release_id,
            classifications.c.taxonomy_key == taxonomy_key,
            classifications.c.taxonomy_version == taxonomy_version,
            target_column.in_(subject_ids),
        )
        .subquery()
    )
    rows = connection.execute(select(ranked).where(ranked.c.result_rank == 1)).mappings()
    return {row["subject_id"]: dict(row) for row in rows}


def _compare_repair_base(
    connection: Any,
    *,
    release_id: UUID,
    taxonomy_key: str,
    taxonomy_version: str,
    prior_run_key: str,
    repairs: list[dict[str, Any]],
) -> tuple[dict[tuple[str, UUID], dict[str, Any]], list[dict[str, Any]]]:
    """Load current facts and report every target that no longer matches the journal."""

    targets: dict[str, list[UUID]] = defaultdict(list)
    for repair in repairs:
        targets[repair["subject_type"]].append(repair["subject_id"])
    latest: dict[tuple[str, UUID], dict[str, Any]] = {}
    for subject_type, subject_ids in targets.items():
        facts = _latest_classification_facts(
            connection,
            release_id=release_id,
            taxonomy_key=taxonomy_key,
            taxonomy_version=taxonomy_version,
            subject_type=subject_type,
            subject_ids=subject_ids,
        )
        for subject_id, fact in facts.items():
            latest[(subject_type, subject_id)] = fact
    drifted: list[dict[str, Any]] = []
    for repair in repairs:
        identity = (repair["subject_type"], repair["subject_id"])
        fact = latest.get(identity)
        if fact is None:
            drifted.append(
                {
                    "subject_external_key": repair.get("subject_external_key"),
                    "reason": "current_classification_missing",
                }
            )
            continue
        if fact["run_key"] != prior_run_key:
            drifted.append(
                {
                    "subject_external_key": repair.get("subject_external_key"),
                    "reason": "prior_run_superseded",
                    "expected": prior_run_key,
                    "actual": fact["run_key"],
                }
            )
            continue
        if fact["category_code"] != repair["category_before"]:
            drifted.append(
                {
                    "subject_external_key": repair.get("subject_external_key"),
                    "reason": "category_changed_since_audit",
                    "expected": repair["category_before"],
                    "actual": fact["category_code"],
                }
            )
    return latest, drifted


def inspect_classification_repair_base(
    engine: Engine,
    *,
    release_id: UUID,
    taxonomy_key: str,
    taxonomy_version: str,
    prior_run_key: str,
    repairs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Read-only drift check used by a repair dry run."""

    with engine.connect() as connection:
        latest, drifted = _compare_repair_base(
            connection,
            release_id=release_id,
            taxonomy_key=taxonomy_key,
            taxonomy_version=taxonomy_version,
            prior_run_key=prior_run_key,
            repairs=repairs,
        )
    return {
        "checked_count": len(repairs),
        "matched_count": len(repairs) - len(drifted),
        "drifted": drifted,
        "prior_run_keys": sorted({fact["run_key"] for fact in latest.values()}),
    }


def load_classification_repair_run(
    engine: Engine, *, release_id: UUID, run_key: str
) -> dict[str, Any] | None:
    """Return a stored classification run by key, or ``None`` when absent."""

    runs = Base.metadata.tables["subject_classification_runs"]
    with engine.connect() as connection:
        row = (
            connection.execute(
                select(
                    runs.c.result_sha256,
                    runs.c.classified_count,
                    runs.c.created_at,
                ).where(
                    runs.c.release_id == release_id,
                    runs.c.external_key == run_key,
                )
            )
            .mappings()
            .one_or_none()
        )
    return dict(row) if row is not None else None


def persist_classification_repair(
    engine: Engine,
    *,
    expected_release_id: UUID,
    expected_source_digest: str,
    prior_run_key: str,
    run_key: str,
    result_sha256: str,
    run_template: dict[str, Any],
    repairs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Append one sparse, reviewed repair run on the still-active release.

    Only the reviewed rows are stored.  Their Jev provenance (confidence,
    probabilities, raw answer and input digest) is copied unchanged from the
    fact that is currently served; the corrected category is recorded as a
    manual decision and every row is marked ``needs_review``.
    """

    if not repairs:
        raise ClassificationPersistenceError("a repair run must contain at least one row")
    if not _valid_digest(result_sha256):
        raise ClassificationPersistenceError("repair result digest must be a lowercase SHA-256")
    if not _valid_digest(expected_source_digest):
        raise ClassificationPersistenceError("release digest must be a lowercase SHA-256")
    if not _valid_digest(run_template.get("prompt_sha256")):
        raise ClassificationPersistenceError("repair prompt digest must be a lowercase SHA-256")
    for key in (
        "taxonomy_key",
        "taxonomy_version",
        "provider",
        "requested_model",
        "resolved_model_version",
        "prompt_version",
    ):
        if not isinstance(run_template.get(key), str) or not run_template[key]:
            raise ClassificationPersistenceError(f"repair run template has no {key}")

    metadata = Base.metadata
    releases = metadata.tables["data_releases"]
    active = metadata.tables["active_data_release"]
    runs = metadata.tables["subject_classification_runs"]
    classifications = metadata.tables["subject_classifications"]
    taxonomy_key = run_template["taxonomy_key"]
    taxonomy_version = run_template["taxonomy_version"]
    with engine.begin() as connection:
        release = (
            connection.execute(
                select(releases.c.id, releases.c.source_bundle_sha256, releases.c.release_key)
                .select_from(active.join(releases, active.c.release_id == releases.c.id))
                .where(active.c.slot_key == "active")
                .with_for_update(of=active)
            )
            .mappings()
            .one_or_none()
        )
        if release is None:
            raise ClassificationPersistenceError("the target database has no active data release")
        if (
            release["id"] != expected_release_id
            or release["source_bundle_sha256"] != expected_source_digest
        ):
            raise ClassificationPersistenceError(
                "active release changed while the repair package was being audited"
            )

        existing = (
            connection.execute(
                select(runs.c.result_sha256, runs.c.classified_count).where(
                    runs.c.release_id == expected_release_id,
                    runs.c.external_key == run_key,
                )
            )
            .mappings()
            .one_or_none()
        )
        if existing is not None:
            if existing["result_sha256"] != result_sha256:
                raise ClassificationPersistenceError(
                    "repair run key conflicts with stored facts"
                )
            return {
                "status": "already_imported",
                "release_key": release["release_key"],
                "run_key": run_key,
                "classified_count": existing["classified_count"],
                "result_sha256": result_sha256,
            }

        prior = (
            connection.execute(
                select(runs.c.id, runs.c.result_sha256).where(
                    runs.c.release_id == expected_release_id,
                    runs.c.external_key == prior_run_key,
                )
            )
            .mappings()
            .one_or_none()
        )
        if prior is None:
            raise ClassificationPersistenceError(
                "the audited classification run is not stored on the active release"
            )

        latest, drifted = _compare_repair_base(
            connection,
            release_id=expected_release_id,
            taxonomy_key=taxonomy_key,
            taxonomy_version=taxonomy_version,
            prior_run_key=prior_run_key,
            repairs=repairs,
        )
        if drifted:
            raise ClassificationPersistenceError(
                "classification repair base drifted: "
                + ", ".join(
                    f"{item.get('subject_external_key')}:{item['reason']}" for item in drifted[:5]
                )
            )

        carried_inputs = sorted(
            latest[(repair["subject_type"], repair["subject_id"])]["input_sha256"]
            for repair in repairs
        )
        source_input_digest = hashlib.sha256(
            "\n".join(carried_inputs).encode("utf-8")
        ).hexdigest()
        run_id = uuid4()
        now = datetime.now(UTC)
        run_row = {
            "id": run_id,
            "release_id": expected_release_id,
            "external_key": run_key,
            "taxonomy_key": taxonomy_key,
            "taxonomy_version": taxonomy_version,
            "provider": run_template["provider"],
            "requested_model": run_template["requested_model"],
            "resolved_model_version": run_template["resolved_model_version"],
            "prompt_version": run_template["prompt_version"],
            "prompt_sha256": run_template["prompt_sha256"],
            "source_bundle_sha256": expected_source_digest,
            "source_input_sha256": source_input_digest,
            "result_sha256": result_sha256,
            "status": "complete",
            "expected_count": len(repairs),
            "classified_count": len(repairs),
            "failed_count": 0,
            "cost_rub": Decimal(0),
            "usage": run_template.get("usage") or {},
            "started_at": now,
            "completed_at": now,
        }
        output_rows: list[dict[str, Any]] = []
        reason_counts: Counter[str] = Counter()
        for repair in repairs:
            status = repair.get("review_status", "needs_review")
            if status not in REVIEW_STATUSES:
                raise ClassificationPersistenceError("unsupported repair review status")
            fact = latest[(repair["subject_type"], repair["subject_id"])]
            reasons = list(fact.get("review_reasons") or [])
            reasons.extend(repair.get("review_reasons_add") or [])
            reason_counts[repair.get("reason_code", "unspecified")] += 1
            is_catalog_course = repair["subject_type"] == "catalog_course"
            output_rows.append(
                {
                    "id": uuid4(),
                    "release_id": expected_release_id,
                    "run_id": run_id,
                    "catalog_course_id": repair["subject_id"] if is_catalog_course else None,
                    "curriculum_item_id": None if is_catalog_course else repair["subject_id"],
                    "taxonomy_key": taxonomy_key,
                    "taxonomy_version": taxonomy_version,
                    "category_code": repair["category_after"],
                    "input_sha256": fact["input_sha256"],
                    "confidence": fact["confidence"],
                    "probabilities": fact["probabilities"],
                    "jev_answer": fact["jev_answer"],
                    "review_reasons": sorted(set(reasons)),
                    "review_status": status,
                }
            )
        connection.execute(insert(runs).values(run_row))
        for offset in range(0, len(output_rows), 500):
            connection.execute(insert(classifications), output_rows[offset : offset + 500])
    return {
        "status": "imported",
        "release_key": release["release_key"],
        "run_key": run_key,
        "prior_run_key": prior_run_key,
        "prior_result_sha256": prior["result_sha256"],
        "classified_count": len(output_rows),
        "result_sha256": result_sha256,
        "reason_counts": dict(sorted(reason_counts.items())),
    }
