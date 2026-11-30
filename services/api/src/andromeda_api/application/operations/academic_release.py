"""Assemble and verify one reproducible BMSTU academic repair release.

The module is deliberately offline: it reads the exact active bundle through
``BundleReader``, replaces only the three reviewed study plans, carries the
verified classification facts by typed key and original input digest, and
emits machine-checkable reports. It never opens a production database and never
publishes a release by itself.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from andromeda_api.application.classification.jev import _canonical_json, _load_subjects
from andromeda_api.application.importer.bundle import BundleReader, validate_bundle
from andromeda_api.application.importer.mapping import (
    MAPPER_VERSION,
    project_bundle,
    stable_uuid,
)

BUILD_VERSION = "academic-repair-release-v1"
CLASSIFICATION_TAXONOMY_KEY = "bmstu-subject-domain-16"
CLASSIFICATION_TAXONOMY_VERSION = "v1"
CLASSIFICATION_RUN_DATE = "20261129"
FIXED_OBSERVED_AT = "2026-11-29T00:00:00+00:00"
FIXED_PROCESSED_AT = datetime(2026, 11, 29, tzinfo=UTC)
PROMPT_POLICY = (
    "academic-repair-release-v1: transfer verified facts only for identical typed inputs; "
    "new or changed rows use deterministic taxonomy decisions with needs_review; "
    "confirmed source corrections keep their published provenance."
)
CORRECTION_PROMPT_POLICY = (
    "academic-repair-release-v1: narrow source-confirmed corrections for exact title and chair."
)
TAXONOMY_PROMPT_POLICY = (
    "academic-repair-release-v1: deterministic title/chair taxonomy; provisional categories are "
    "always needs_review and never presented as model or manual confirmation."
)

TARGET_PLANS: dict[str, dict[str, Any]] = {
    "09.03.03/01": {
        "file": "candidate-090303-01.json",
        "action": "replace_false_binding",
        "core_hours": 8640,
        "core_credits": 240,
    },
    "09.03.01-62": {
        "file": "candidate-090301-62.json",
        "action": "activate_unavailable_plan",
        "core_hours": 12960,
        "core_credits": 360,
    },
    "15.03.04-61": {
        "file": "candidate-150304-61.json",
        "action": "activate_unavailable_plan",
        "core_hours": 12960,
        "core_credits": 360,
    },
}

# Narrow, source-backed corrections accepted after AND-CLASS-01R. They are
# applied as a separate run and do not rewrite the review-2 package.
CONFIRMED_CORRECTIONS: tuple[dict[str, Any], ...] = (
    {
        "title": "детали машин. курсовой проект",
        "chair": "РК3",
        "category_code": "08",
        "review_status": "classified",
        "reason": "category_source_confirmed:details-machines-course-project-rk3-08",
        "sources": ["https://press.bmstu.ru/catalog/item/8229/"],
    },
    {
        "title": "начертательная геометрия",
        "chair": "РК1",
        "category_code": "08",
        "review_status": "needs_review",
        "reason": "category_source_provisional:engineering-graphics-rk1-08",
        "sources": ["https://press.bmstu.ru/catalog/item/6607/"],
    },
    {
        "title": "методы поддержки принятия решений",
        "chair": "ИУ5",
        "category_code": "04",
        "review_status": "classified",
        "reason": "category_source_confirmed:decision-support-iu5-04",
        "sources": ["https://iu5.bmstu.ru/mod/page/view.php?id=582"],
    },
)

TARGET_DATASETS = frozenset({"data/study_plans.jsonl", "data/curriculum_items.jsonl"})
METADATA_FILES = frozenset(
    {"source_artifacts.jsonl", "user_confirmed_study_plan_links.json", "release_context.json"}
)


class AcademicReleaseError(ValueError):
    """The repair release candidate failed a fail-closed assembly check."""


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_json(value: Any) -> str:
    return _sha256_bytes(_canonical_json(value).encode("utf-8"))


def _jsonl_bytes(rows: Iterable[Mapping[str, Any]]) -> bytes:
    lines = [
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for row in rows
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as error:
                raise AcademicReleaseError(
                    f"{path.name} is not valid JSONL at line {line_number}"
                ) from error
            if not isinstance(value, dict):
                raise AcademicReleaseError(f"{path.name} contains a non-object row")
            rows.append(value)
    return rows


def _normalize_title(value: Any) -> str:
    text = str(value or "").casefold().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return " ".join(text.split())


def _normalize_chair(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def _program_key(plan_key: str) -> str:
    prefix = "study_plan:"
    if not plan_key.startswith(prefix):
        raise AcademicReleaseError(f"unsupported plan key: {plan_key}")
    return plan_key[len(prefix) :]


def _candidate_plan_url(candidate: Mapping[str, Any]) -> str:
    source = candidate.get("source") or {}
    url = (
        source.get("plan_share_url")
        or source.get("dam_share_url")
        or source.get("document_url")
    )
    if not isinstance(url, str) or not url.startswith("https://"):
        raise AcademicReleaseError("candidate plan has no exact HTTPS document URL")
    return url


def _candidate_document_sha256(candidate: Mapping[str, Any]) -> str:
    value = (candidate.get("source") or {}).get("sha256")
    if not isinstance(value, str) or len(value) != 64:
        raise AcademicReleaseError("candidate plan has no exact document SHA-256")
    return value


def _artifact_key_for(document_sha256: str) -> str:
    return f"source_artifact:curriculum-pdf-audit:{document_sha256}"


def _program_card_artifact_key(
    confirmed_links: Sequence[Mapping[str, Any]],
    artifacts: Sequence[Mapping[str, Any]],
    program: Mapping[str, Any] | None,
    program_key: str,
    catalog_url: str | None = None,
) -> str:
    for link in confirmed_links:
        if link.get("program_external_key") == program_key:
            key = link.get("catalog_card_artifact_key")
            if isinstance(key, str) and key:
                return key
    resolved_url = catalog_url or (program or {}).get("catalog_page_url")
    if isinstance(resolved_url, str) and resolved_url:
        matches = [
            str(artifact.get("source_key"))
            for artifact in artifacts
            if artifact.get("requested_url") == resolved_url
            and artifact.get("source_type") == "bmstu_program_card_api"
            and artifact.get("source_key")
        ]
        if matches:
            return matches[-1]
    raise AcademicReleaseError(
        f"no catalog-card artifact exists for {program_key}"
    )


def _stable_item_key(
    *,
    plan_key: str,
    document_sha256: str,
    row: Mapping[str, Any],
) -> str:
    """Use a document/semester coordinate key for rows without a unique old key."""

    title_hash = _sha256_bytes(_normalize_title(row.get("discipline")).encode("utf-8"))[:8]
    return (
        f"curriculum_item:{plan_key}:src:{document_sha256[:12]}:sem:{row.get('semester')}"
        f":page:{row.get('source_page')}:row:{row.get('printed_row_no')}"
        f":pos:{row.get('parsed_position')}:title:{title_hash}"
    )


def _plan_record(
    candidate: Mapping[str, Any],
    *,
    artifact_key: str,
    program_card_artifact_key: str,
) -> dict[str, Any]:
    plan_key = candidate["plan_key"]
    program_key = _program_key(plan_key)
    source = candidate.get("source") or {}
    plan_url = _candidate_plan_url(candidate)
    document_sha256 = _candidate_document_sha256(candidate)
    summary = candidate["summary"]
    return {
        "external_key": plan_key,
        "program_key": program_key,
        "status": "parsed_and_profile_identity_verified",
        "profile_code": candidate["profile_code"],
        "header_profile_code": source.get("header_profile_code") or candidate["profile_code"],
        "profile_name_in_plan": candidate.get("profile_name_in_plan"),
        "study_form": candidate.get("study_form"),
        "duration": candidate.get("duration"),
        "semester_count": candidate.get("semester_count"),
        "education_year": candidate.get("education_year"),
        "start_year": candidate.get("education_year"),
        "source_version": str(candidate.get("education_year") or ""),
        "overall_academic": summary["overall_academic"],
        "overall_astronomical": summary["overall_astronomical"],
        "semester_totals": candidate["semester_totals"],
        "document_url": plan_url,
        "download_url": plan_url,
        "study_plan_url": plan_url,
        "source_artifact_key": artifact_key,
        "source_artifact_keys": [artifact_key, program_card_artifact_key],
        "error": None,
        "profile_link_association": {
            "basis": "exact_official_document_and_program_card",
            "catalog_card_url": source.get("official_card_url"),
            "document_sha256": document_sha256,
            "confirmed_on": "2026-11-29",
        },
        "items": [],
    }


def _item_record(
    *,
    plan_key: str,
    plan_url: str,
    document_sha256: str,
    candidate_row: Mapping[str, Any],
    candidate: Mapping[str, Any],
    external_key: str,
) -> dict[str, Any]:
    source_row = {
        "identity_status": candidate_row.get("identity_status"),
        "review_reason": candidate_row.get("review_reason"),
        "source_identity_sha256": candidate_row.get("source_identity_sha256"),
        "workload_scope": candidate_row.get("workload_scope"),
        "is_choice_group": bool(candidate_row.get("is_choice_group")),
        "course_block": candidate_row.get("course_block"),
        "source_part": candidate_row.get("source_part"),
        "source_page": candidate_row.get("source_page"),
        "printed_row_no": candidate_row.get("printed_row_no"),
        "parsed_position": candidate_row.get("parsed_position"),
        "total_values_status": candidate_row.get("total_values_status"),
        "semester_sum_hours": candidate_row.get("semester_sum_hours"),
        "semester_sum_credits": candidate_row.get("semester_sum_credits"),
        "source_document_sha256": document_sha256,
    }
    return {
        "external_key": external_key,
        "curriculum_key": plan_key,
        "discipline": candidate_row.get("discipline"),
        "semester": candidate_row.get("semester"),
        "hours": candidate_row.get("hours"),
        "credits": candidate_row.get("credits"),
        "total_hours": candidate_row.get("total_hours"),
        "total_credits": candidate_row.get("total_credits"),
        "chair": candidate_row.get("chair"),
        "assessment_type": candidate_row.get("assessment_type"),
        "form": candidate.get("study_form"),
        "duration": candidate.get("duration"),
        "qualification": candidate_row.get("qualification"),
        "program_code": candidate.get("direction_code"),
        "program_profile_code": candidate.get("profile_code"),
        "program_profile": candidate.get("profile_name_in_plan"),
        "is_data_row": True,
        "record_type": "CurriculumItem",
        "source_document_url": plan_url,
        "study_plan_url": plan_url,
        "download_url": plan_url,
        "observed_at": FIXED_OBSERVED_AT,
        "source_row": source_row,
    }


def _audit_candidate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    rows = list(candidate.get("rows") or [])
    core = [row for row in rows if row.get("workload_scope") == "core"]
    core_hours = sum(int(row.get("hours") or 0) for row in core)
    core_credits = sum(int(row.get("credits") or 0) for row in core)
    semester_hours: Counter[int] = Counter()
    for row in core:
        semester = row.get("semester")
        if not isinstance(semester, int):
            raise AcademicReleaseError(
                f"{candidate['profile_code']} has a core row without a semester"
            )
        semester_hours[semester] += int(row.get("hours") or 0)
    declared = {
        int(item["semester"]): int(item["hours"])
        for item in candidate.get("semester_totals") or []
    }
    expected = TARGET_PLANS[candidate["profile_code"]]
    if core_hours != expected["core_hours"] or core_credits != expected["core_credits"]:
        raise AcademicReleaseError(
            f"{candidate['profile_code']} core totals are {core_hours}/{core_credits}, "
            f"expected {expected['core_hours']}/{expected['core_credits']}"
        )
    if sum(declared.values()) != core_hours:
        raise AcademicReleaseError(
            f"{candidate['profile_code']} semester totals do not sum to core hours"
        )
    if dict(semester_hours) != declared:
        raise AcademicReleaseError(
            f"{candidate['profile_code']} semester totals disagree with core rows"
        )
    keys = [row.get("external_key") for row in rows]
    if len(keys) != len(set(keys)):
        raise AcademicReleaseError(f"{candidate['profile_code']} has duplicate row keys")
    return {
        "profile_code": candidate["profile_code"],
        "action": expected["action"],
        "rows": len(rows),
        "core_rows": len(core),
        "core_hours": core_hours,
        "core_credits": core_credits,
        "semester_totals": {str(key): value for key, value in sorted(declared.items())},
        "row_total_gaps": (candidate.get("validation") or {}).get("row_total_gaps") or [],
    }


def build_candidate_bundle(
    *,
    baseline_bundle: str | Path,
    candidates_dir: str | Path,
    output_dir: str | Path,
    base_release_id: UUID | str,
    base_source_bundle_sha256: str,
) -> dict[str, Any]:
    """Write the exact overlay bundle and return its machine-verifiable report."""

    baseline_path = Path(baseline_bundle).expanduser()
    candidates_path = Path(candidates_dir).expanduser()
    target_path = Path(output_dir).expanduser()
    if target_path.exists():
        raise AcademicReleaseError("candidate output directory must not already exist")
    if len(str(base_source_bundle_sha256)) != 64:
        raise AcademicReleaseError("base bundle digest is invalid")

    candidates: dict[str, dict[str, Any]] = {}
    for profile_code, spec in TARGET_PLANS.items():
        candidate = json.loads(
            (candidates_path / spec["file"]).read_text(encoding="utf-8")
        )
        if candidate.get("profile_code") != profile_code:
            raise AcademicReleaseError(
                f"candidate file {spec['file']} does not declare {profile_code}"
            )
        candidates[profile_code] = candidate
    audits = {code: _audit_candidate(candidate) for code, candidate in candidates.items()}

    with BundleReader(baseline_path) as reader:
        study_plans = _read_jsonl_bytes(reader.read_bytes("data/study_plans.jsonl"))
        curriculum_items = _read_jsonl_bytes(reader.read_bytes("data/curriculum_items.jsonl"))
        programs = _read_jsonl_bytes(reader.read_bytes("data/educational_programs.jsonl"))
        artifacts = _read_jsonl_bytes(reader.read_bytes("source_artifacts.jsonl"))
        confirmed_document = json.loads(
            reader.read_bytes("user_confirmed_study_plan_links.json").decode("utf-8")
        )
        baseline_hashes = {item.relative_path: item.sha256 for item in reader.files}
        baseline_bytes = {name: reader.read_bytes(name) for name in reader.file_names()}
    programs_by_key = {str(row.get("external_key")): row for row in programs}

    target_plan_keys = {candidate["plan_key"] for candidate in candidates.values()}
    target_items_keys = set(target_plan_keys)
    new_plans = [plan for plan in study_plans if plan.get("external_key") not in target_plan_keys]
    new_items = [
        item for item in curriculum_items if item.get("curriculum_key") not in target_items_keys
    ]
    retained_confirmed_links = list(confirmed_document.get("links") or [])
    artifact_by_key = {row.get("source_key"): row for row in artifacts}

    added_artifacts: list[dict[str, Any]] = []
    added_plans: list[dict[str, Any]] = []
    added_items: list[dict[str, Any]] = []
    key_collisions: list[str] = []
    retained_keys = {row.get("external_key") for row in new_items}
    for profile_code in TARGET_PLANS:
        candidate = candidates[profile_code]
        plan_key = candidate["plan_key"]
        plan_url = _candidate_plan_url(candidate)
        document_sha256 = _candidate_document_sha256(candidate)
        artifact_key = _artifact_key_for(document_sha256)
        program_key = _program_key(plan_key)
        card_key = _program_card_artifact_key(
            retained_confirmed_links,
            artifacts,
            programs_by_key.get(program_key),
            program_key,
            catalog_url=(candidate.get("source") or {}).get("official_card_url"),
        )
        if artifact_key not in artifact_by_key:
            artifact = {
                "source_key": artifact_key,
                "source_type": "bmstu_profile_specific_study_plan_file",
                "requested_url": plan_url,
                "final_url": plan_url,
                "retrieved_at": FIXED_OBSERVED_AT,
                "sha256": document_sha256,
                "content_type": "application/pdf",
                "status_code": 200,
                "storage_status": "omitted_by_user_request",
                "raw_path": None,
                "byte_size": None,
            }
            added_artifacts.append(artifact)
            artifact_by_key[artifact_key] = artifact
        added_plans.append(
            _plan_record(
                candidate,
                artifact_key=artifact_key,
                program_card_artifact_key=card_key,
            )
        )
        for candidate_row in candidate["rows"]:
            ambiguous = candidate_row.get("identity_status") == "ambiguous" or str(
                candidate_row.get("external_key") or ""
            ).startswith("curriculum_observation:")
            external_key = (
                _stable_item_key(
                    plan_key=plan_key,
                    document_sha256=document_sha256,
                    row=candidate_row,
                )
                if ambiguous
                else str(candidate_row["external_key"])
            )
            if external_key in retained_keys:
                key_collisions.append(external_key)
                continue
            retained_keys.add(external_key)
            added_items.append(
                _item_record(
                    plan_key=plan_key,
                    plan_url=plan_url,
                    document_sha256=document_sha256,
                    candidate_row=candidate_row,
                    candidate=candidate,
                    external_key=external_key,
                )
            )

    links_by_program = {
        link.get("program_external_key"): dict(link) for link in retained_confirmed_links
    }
    for profile_code in TARGET_PLANS:
        candidate = candidates[profile_code]
        program_key = _program_key(candidate["plan_key"])
        plan_url = _candidate_plan_url(candidate)
        source = candidate.get("source") or {}
        link = links_by_program.get(program_key) or {
            "program_external_key": program_key,
            "profile_code": candidate["profile_code"],
            "profile_name": candidate.get("profile_name_in_plan"),
            "catalog_card_url": source.get("official_card_url"),
            "catalog_card_artifact_key": _program_card_artifact_key(
                retained_confirmed_links,
                artifacts,
                programs_by_key.get(program_key),
                program_key,
                catalog_url=source.get("official_card_url"),
            ),
            "study_plan_url": plan_url,
        }
        link.update(
            {
                "profile_code": candidate["profile_code"],
                "profile_name": candidate.get("profile_name_in_plan"),
                "catalog_card_url": source.get("official_card_url") or link.get("catalog_card_url"),
                "study_plan_url": plan_url,
            }
        )
        links_by_program[program_key] = link
    confirmed_document = {
        **confirmed_document,
        "links": list(links_by_program.values()),
    }

    release_context = {
        "schema_version": 1,
        "base_release_id": str(base_release_id),
        "base_source_bundle_sha256": base_source_bundle_sha256,
    }
    repair_manifest = {
        "schema_version": 1,
        "kind": "academic-repair-release-candidate",
        "build_version": BUILD_VERSION,
        "base_release_id": str(base_release_id),
        "base_source_bundle_sha256": base_source_bundle_sha256,
        "target_plans": {
            code: {
                "action": TARGET_PLANS[code]["action"],
                "candidate_file": TARGET_PLANS[code]["file"],
                "candidate_sha256": _sha256_bytes(
                    (candidates_path / TARGET_PLANS[code]["file"]).read_bytes()
                ),
                "core_hours": TARGET_PLANS[code]["core_hours"],
                "core_credits": TARGET_PLANS[code]["core_credits"],
            }
            for code in sorted(TARGET_PLANS)
        },
        "classification": {
            "taxonomy_key": CLASSIFICATION_TAXONOMY_KEY,
            "taxonomy_version": CLASSIFICATION_TAXONOMY_VERSION,
            "carryover": "exact typed key and identical input digest only",
            "review2": "applied once as a separate repair run; package is not rewritten",
            "new_rows": "deterministic taxonomy decisions with needs_review",
            "confirmed_corrections": [dict(item) for item in CONFIRMED_CORRECTIONS],
        },
        "protected_datasets": sorted(
            name
            for name in baseline_hashes
            if name.startswith("data/") and name not in TARGET_DATASETS
        ),
    }

    output = target_path
    output.mkdir(parents=True)
    replaced: dict[str, bytes] = {
        "data/study_plans.jsonl": _jsonl_bytes([*new_plans, *added_plans]),
        "data/curriculum_items.jsonl": _jsonl_bytes([*new_items, *added_items]),
        "source_artifacts.jsonl": _jsonl_bytes([*artifacts, *added_artifacts]),
        "user_confirmed_study_plan_links.json": (
            json.dumps(confirmed_document, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        ).encode("utf-8"),
        "release_context.json": (
            json.dumps(release_context, ensure_ascii=False, sort_keys=True) + "\n"
        ).encode("utf-8"),
        "academic_repair_manifest.json": (
            json.dumps(repair_manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        ).encode("utf-8"),
    }
    try:
        for relative_path, body in baseline_bytes.items():
            if relative_path in replaced:
                continue
            destination = output / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(body)
        for relative_path, body in replaced.items():
            destination = output / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(body)
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise

    output_hashes: dict[str, str] = {}
    for path in sorted(output.rglob("*")):
        if path.is_file():
            relative = path.relative_to(output).as_posix()
            output_hashes[relative] = _sha256_bytes(path.read_bytes())

    unchanged = {
        name: digest
        for name, digest in baseline_hashes.items()
        if name not in replaced and output_hashes.get(name) == digest
    }
    changed_datasets = {
        name: {
            "before": baseline_hashes.get(name),
            "after": output_hashes.get(name),
        }
        for name in replaced
    }
    protected = {
        name: digest
        for name, digest in baseline_hashes.items()
        if name.startswith("data/")
        and name not in TARGET_DATASETS
        and output_hashes.get(name) == digest
    }
    if len(protected) != len(
        [name for name in baseline_hashes if name.startswith("data/") and name not in TARGET_DATASETS]
    ):
        raise AcademicReleaseError("a non-target dataset changed during assembly")
    if key_collisions:
        raise AcademicReleaseError("candidate row keys collide with retained rows")

    report = {
        "schema_version": 1,
        "kind": "academic-repair-release-build",
        "build_version": BUILD_VERSION,
        "generated_at": FIXED_PROCESSED_AT.isoformat(),
        "baseline": {
            "path": str(baseline_path.resolve()),
            "file_count": len(baseline_hashes),
            "channel_manifest_sha256": _sha256_bytes(
                "\n".join(
                    f"{name}\0{digest}" for name, digest in sorted(baseline_hashes.items())
                ).encode("utf-8")
            ),
        },
        "output": {
            "path": str(output.resolve()),
            "file_count": len(output_hashes),
            "channel_manifest_sha256": _sha256_bytes(
                "\n".join(
                    f"{name}\0{digest}" for name, digest in sorted(output_hashes.items())
                ).encode("utf-8")
            ),
        },
        "plans": audits,
        "added": {
            "plans": len(added_plans),
            "curriculum_items": len(added_items),
            "source_artifacts": len(added_artifacts),
            "confirmed_links": len(confirmed_document["links"]),
        },
        "counts": {
            "study_plans": len(new_plans) + len(added_plans),
            "curriculum_items": len(new_items) + len(added_items),
        },
        "changed_files": changed_datasets,
        "unchanged_file_count": len(unchanged),
        "protected_dataset_count": len(protected),
        "protected_datasets": sorted(protected),
        "protected_datasets_unchanged": True,
    }
    return report


def _read_jsonl_bytes(value: bytes) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(value.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            raise AcademicReleaseError(f"JSONL line {line_number} is not an object")
        rows.append(record)
    return rows


@dataclass(frozen=True, slots=True)
class _Subject:
    subject_type: str
    external_key: str
    subject_name: str
    input_sha256: str
    plan_key: str | None
    title: str
    chair: str
    general: bool = False


def _bundle_subjects(bundle_dir: Path) -> tuple[list[_Subject], str]:
    subjects, digest = _load_subjects(bundle_dir)
    item_by_key = {
        row["external_key"]: row
        for row in _read_jsonl(bundle_dir / "data" / "curriculum_items.jsonl")
    }
    output: list[_Subject] = []
    for subject in subjects:
        subject_type = subject["subject_type"]
        key = subject["subject_external_key"]
        item = item_by_key.get(key) if subject_type == "curriculum_item" else None
        plan_key = item.get("curriculum_key") if item else None
        context = subject.get("context") or {}
        chair = (
            item.get("chair")
            if item is not None
            else context.get("department_code")
        )
        title = _normalize_title(subject["subject_name"])
        source_row = (item or {}).get("source_row") or {}
        general = bool(
            source_row.get("is_choice_group")
            or (item or {}).get("is_choice_group")
            or ("физическ" in title and "культур" in title)
        )
        output.append(
            _Subject(
                subject_type=subject_type,
                external_key=key,
                subject_name=str(subject["subject_name"] or ""),
                input_sha256=str(subject["input_sha256"]),
                plan_key=plan_key,
                title=title,
                chair=_normalize_chair(chair),
                general=general,
            )
        )
    return output, digest


def _load_source_facts(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    facts: dict[tuple[str, str], dict[str, Any]] = {}
    for row in _read_jsonl(path):
        identity = (str(row.get("subject_type")), str(row.get("subject_external_key")))
        if identity in facts:
            raise AcademicReleaseError("source classification facts contain duplicate subjects")
        facts[identity] = row
    return facts


def _validate_review2_package(
    package_path: Path, facts: Mapping[tuple[str, str], Mapping[str, Any]]
) -> dict[str, Any]:
    package = json.loads(package_path.read_text(encoding="utf-8"))
    repairs = package.get("repairs")
    if not isinstance(repairs, list) or not repairs:
        raise AcademicReleaseError("review-2 package has no repairs")
    for repair in repairs:
        identity = (str(repair.get("subject_type")), str(repair.get("subject_external_key")))
        fact = facts.get(identity)
        if fact is None:
            raise AcademicReleaseError(
                "review-2 repair target is missing from the source facts: "
                f"{identity[1][:120]}"
            )
        if (
            fact.get("category_code") != repair.get("category_after")
            or fact.get("review_status") != repair.get("review_status_after")
        ):
            raise AcademicReleaseError(
                "source facts do not contain the repaired review-2 result for "
                f"{identity[1][:120]}"
            )
    return {
        "schema_version": package.get("schema_version"),
        "rules_version": package.get("rules_version"),
        "taxonomy": package.get("taxonomy"),
        "repairs": len(repairs),
        "expected_count": package.get("expected_count"),
        "journal_sha256": package.get("journal_sha256"),
        "result_sha256": package.get("result_sha256"),
        "package_sha256": _sha256_bytes(package_path.read_bytes()),
        "repair_items": repairs,
    }


def _taxonomy_consensus(
    facts: Mapping[tuple[str, str], Mapping[str, Any]],
) -> tuple[dict[tuple[str, str], str], dict[str, str], dict[str, str]]:
    by_title_chair: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    by_title: dict[str, Counter[str]] = defaultdict(Counter)
    for fact in facts.values():
        category = str(fact.get("category_code") or "")
        if not category:
            continue
        title = _normalize_title(fact.get("subject_name"))
        chair = _normalize_chair(fact.get("chair"))
        if title:
            by_title[title][category] += 1
            by_title_chair[(title, chair)][category] += 1
    title_chair: dict[tuple[str, str], str] = {}
    for key, counts in by_title_chair.items():
        ranked = counts.most_common()
        if len(ranked) == 1:
            title_chair[key] = ranked[0][0]
    title: dict[str, str] = {}
    for key, counts in by_title.items():
        ranked = counts.most_common()
        if len(ranked) == 1 or ranked[0][1] >= max(2, sum(counts.values()) * 0.6) and ranked[0][1] > ranked[1][1]:
            title[key] = ranked[0][0]
    return title_chair, title, {key: counts.most_common(1)[0][0] for key, counts in by_title.items() if counts}


_RULES: tuple[tuple[str, str], ...] = (
    ("physical_culture", r"физическ.*культур|элективн.*физическ"),
    ("final_or_practice", r"практик|научно исследовательск|(^| )нир( |$)|вкр|выпускн|итогов|государственн|гэк|диплом|преддиплом|эксплуатационн|ознакомительн|учебно технологическ"),
    ("law_or_safety", r"правов|юрид|антикоррупц|безопасност|охрана труда|норматив|стандарт|метролог"),
    ("economics", r"экономик|финанс|менеджмент|управление проектами|организационно экономическ|логистик|предпринимат"),
    ("language_humanities", r"иностранн|язык|история|философ|психолог|педагог|социолог|коммуникац|конфликтолог|культуролог|государственност"),
    ("ai_data", r"машинн.*обучен|нейросет|искусственн.*интеллект|интеллектуальн|анализ данных|имитацион|распознаван|когнитивн|поддержки принятия решений|нечетк"),
    ("security", r"информационн.*безопасност|защита информации|криптограф"),
    ("mechanics", r"теоретическ.*механик|сопротивление материалов|детали машин|теория механизмов|прикладная механика|прочност|инженерн.*расчет"),
    ("cad_design", r"начертательн|инженерная и компьютерная графика|сапр|автоматизированного проектирования|конструирован|чертеж| cad|cae"),
    ("automation", r"автоматизац|автоматическ.*управлен|робот|мехатроник|плк|управлен.*техническ|систем.*управлен|контроль и диагностик|управляющ.*комплекс"),
    ("materials", r"материаловед|конструкционн.*материал|технолог.*производств|цифров.*производств|оборудован.*производств"),
    ("industry", r"авиац|ракет|космическ|нефте|энергет|электротехник|электроник|схемотехник|радиотех"),
    ("it_systems", r"базы данных|(^| )бд( |$)|операционн|телекоммуникац|корпоративн.*сет|хранилищ.*данных|информационн.*систем|архитектура предприятия|сетев.*программн|теория систем|вычислительн.*средств"),
    ("informatics", r"программирован|информатик|алгоритм|системн.*программ|веб разработ|мобильн.*разработ|разработк.*систем|объектно ориентированн"),
    ("math", r"математическ|алгебр|геометр|интеграл|дифференциальн|теория вероятностей|дискретн|функций комплексн|исследование операций|оптимизац"),
    ("physics", r"физик|хими|эколог"),
    ("humanities_fallback", r"основы российской государственности|социальная психология|социальн.*практик"),
)
_RULE_CATEGORIES = {
    "physical_culture": "14",
    "final_or_practice": "16",
    "law_or_safety": "15",
    "economics": "13",
    "language_humanities": "14",
    "ai_data": "04",
    "security": "06",
    "mechanics": "09",
    "cad_design": "08",
    "automation": "07",
    "materials": "10",
    "industry": "11",
    "it_systems": "05",
    "informatics": "03",
    "math": "01",
    "physics": "02",
    "humanities_fallback": "14",
}
_CHAIR_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("фн4", "02"),
    ("фн5", "02"),
    ("фн7", "11"),
    ("фн3", "09"),
    ("фн1", "01"),
    ("фн12", "01"),
    ("фн11", "01"),
    ("рк1", "08"),
    ("рк2", "09"),
    ("рк3", "09"),
    ("рк5", "09"),
    ("рк4", "07"),
    ("рк9", "07"),
    ("рк6", "03"),
    ("иу5", "03"),
    ("иу6", "03"),
    ("иу7", "03"),
    ("иу8", "03"),
    ("сгн", "14"),
    ("юр", "15"),
    ("ибм", "13"),
    ("мт", "10"),
    ("э9", "15"),
    ("фв", "14"),
    ("кри", "14"),
    ("л1", "14"),
    ("л2", "14"),
    ("л4", "14"),
)


def _rule_category(title: str, chair: str) -> tuple[str | None, str | None]:
    for rule_id, pattern in _RULES:
        if re.search(pattern, title):
            return _RULE_CATEGORIES[rule_id], rule_id
    for prefix, category in _CHAIR_CATEGORIES:
        if chair.startswith(prefix):
            return category, f"chair:{prefix}"
    return None, None


def _correction_for(subject: _Subject) -> Mapping[str, Any] | None:
    for correction in CONFIRMED_CORRECTIONS:
        if (
            subject.title == _normalize_title(correction["title"])
            and subject.chair == _normalize_chair(correction["chair"])
        ):
            return correction
    return None


def _run_metadata(
    *,
    run_key: str,
    provider: str,
    requested_model: str,
    resolved_model_version: str,
    prompt_version: str,
    prompt_policy: str,
    source_bundle_sha256: str,
    source_input_sha256: str,
    result_sha256: str,
    usage: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "run_key": run_key,
        "taxonomy_key": CLASSIFICATION_TAXONOMY_KEY,
        "taxonomy_version": CLASSIFICATION_TAXONOMY_VERSION,
        "provider": provider,
        "requested_model": requested_model,
        "resolved_model_version": resolved_model_version,
        "prompt_version": prompt_version,
        "prompt_sha256": _sha256_bytes(prompt_policy.encode("utf-8")),
        "source_bundle_sha256": source_bundle_sha256,
        "source_input_sha256": source_input_sha256,
        "result_sha256": result_sha256,
        "started_at": FIXED_PROCESSED_AT.isoformat(),
        "completed_at": FIXED_PROCESSED_AT.isoformat(),
        "usage": dict(usage),
    }


def _tag_review2_fact(
    fact: dict[str, Any], repair: Mapping[str, Any], package: Mapping[str, Any]
) -> None:
    reasons = list(fact.get("review_reasons") or [])
    reasons = [
        reason for reason in reasons if reason not in (repair.get("review_reasons_before") or [])
    ]
    for reason in repair.get("review_reasons_add") or []:
        if reason not in reasons:
            reasons.append(reason)
    fact.update(
        {
            "category_code": repair.get("category_after"),
            "review_status": repair.get("review_status_after"),
            "review_reasons": reasons,
            "provenance_run": "review2_repair",
            "repair_run_key": (
                "classification-repair:"
                f"{CLASSIFICATION_TAXONOMY_KEY}:{CLASSIFICATION_TAXONOMY_VERSION}:"
                f"{package.get('result_sha256')}"
            ),
            "repair_result_sha256": package.get("result_sha256"),
            "repair_journal_sha256": package.get("journal_sha256"),
            "repair_rules_version": package.get("rules_version"),
            "repair_decision_id": repair.get("decision_id"),
        }
    )


def build_source_facts(
    *,
    baseline_bundle: str | Path,
    baseline_facts_csv: str | Path,
    review2_package_path: str | Path,
    output_path: str | Path,
) -> dict[str, Any]:
    """Rebuild the exact pre-candidate facts CSV as keyed JSONL, then apply review-2.

    The CSV is a read-only export of the exact active release in the local
    replica. IDs are recomputed with ``stable_uuid`` and fail closed when they do
    not match the export. The review-2 package is applied on top without
    changing the package file.
    """

    baseline_path = Path(baseline_bundle).expanduser()
    csv_path = Path(baseline_facts_csv).expanduser()
    package_path = Path(review2_package_path).expanduser()
    with BundleReader(baseline_path) as reader:
        items = _read_jsonl_bytes(reader.read_bytes("data/curriculum_items.jsonl"))
        courses = _read_jsonl_bytes(reader.read_bytes("data/courses.jsonl"))
        digest = reader.input_digest
    release_key = f"bmstu-2026:{digest}:{MAPPER_VERSION}"
    release_id = uuid5(NAMESPACE_URL, f"andromeda-academic-release:{release_key}")

    item_by_key = {str(row["external_key"]): row for row in items}
    course_by_key = {str(row["external_key"]): row for row in courses}
    ids: dict[str, tuple[str, str]] = {}
    for key in item_by_key:
        ids[str(stable_uuid(release_id, "curriculum_items", key))] = ("curriculum_item", key)
    for key in course_by_key:
        ids[str(stable_uuid(release_id, "catalog_courses", key))] = ("catalog_course", key)

    facts: dict[tuple[str, str], dict[str, Any]] = {}
    with csv_path.open("r", encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            if row.get("release_id") != str(release_id):
                raise AcademicReleaseError(
                    "baseline classification export belongs to another release"
                )
            identity_id = row.get("curriculum_item_id") or row.get("catalog_course_id")
            if not identity_id or identity_id not in ids:
                raise AcademicReleaseError(
                    "baseline classification export references an unknown subject ID"
                )
            subject_type, external_key = ids[identity_id]
            if subject_type == "curriculum_item":
                item = item_by_key[external_key]
                subject_name = item.get("discipline")
                plan_key = item.get("curriculum_key")
                chair = item.get("chair")
            else:
                course = course_by_key[external_key]
                subject_name = course.get("name")
                plan_key = None
                chair = course.get("department_code")
            probabilities = json.loads(row.get("probabilities") or "{}")
            jev_answer = json.loads(row.get("jev_answer") or "{}")
            review_reasons = json.loads(row.get("review_reasons") or "[]")
            facts[(subject_type, external_key)] = {
                "subject_type": subject_type,
                "subject_external_key": external_key,
                "subject_name": subject_name,
                "plan_key": plan_key,
                "chair": chair,
                "category_code": row.get("category_code"),
                "input_sha256": row.get("input_sha256"),
                "confidence": float(row.get("confidence") or 0),
                "probabilities": probabilities,
                "jev_answer": jev_answer,
                "review_reasons": review_reasons,
                "review_status": row.get("review_status"),
            }

    package = json.loads(package_path.read_text(encoding="utf-8"))
    repairs = package.get("repairs")
    if not isinstance(repairs, list) or not repairs:
        raise AcademicReleaseError("review-2 package has no repairs")
    for repair in repairs:
        identity = (str(repair.get("subject_type")), str(repair.get("subject_external_key")))
        fact = facts.get(identity)
        if fact is None:
            raise AcademicReleaseError(
                "review-2 target is absent from the baseline classification export"
            )
        _tag_review2_fact(fact, repair, package)

    output_rows = [facts[key] for key in sorted(facts)]
    output = Path(output_path).expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(_jsonl_bytes(output_rows))
    report = {
        "schema_version": 1,
        "kind": "academic-repair-release-source-facts",
        "release_id": str(release_id),
        "release_key": release_key,
        "baseline_facts_csv_sha256": _sha256_bytes(csv_path.read_bytes()),
        "review2_package_sha256": _sha256_bytes(package_path.read_bytes()),
        "facts": len(output_rows),
        "curriculum_items": sum(1 for key in facts if key[0] == "curriculum_item"),
        "catalog_courses": sum(1 for key in facts if key[0] == "catalog_course"),
        "review2_repairs_applied": len(repairs),
        "output_path": str(output.resolve()),
        "output_sha256": _sha256_bytes(output.read_bytes()),
    }
    return report


def build_classification_batch(
    *,
    bundle_dir: str | Path,
    source_facts_path: str | Path,
    review2_package_path: str | Path,
    output_path: str | Path,
) -> dict[str, Any]:
    """Derive a complete verified classification batch for the candidate bundle."""

    bundle_path = Path(bundle_dir).expanduser()
    facts = _load_source_facts(Path(source_facts_path))
    review2 = _validate_review2_package(Path(review2_package_path), facts)
    for repair in review2.pop("repair_items"):
        identity = (str(repair.get("subject_type")), str(repair.get("subject_external_key")))
        fact = facts.get(identity)
        if fact is not None and not fact.get("provenance_run"):
            _tag_review2_fact(fact, repair, review2)
    subjects, subject_input_digest = _bundle_subjects(bundle_path)
    with BundleReader(bundle_path) as reader:
        bundle_input_digest = reader.input_digest
    if not subjects:
        raise AcademicReleaseError("candidate bundle has no classification subjects")
    subject_by_key = {(s.subject_type, s.external_key): s for s in subjects}
    if len(subject_by_key) != len(subjects):
        raise AcademicReleaseError("candidate bundle has duplicate classification subjects")

    transfers: dict[tuple[str, str], dict[str, Any]] = {}
    for identity, subject in subject_by_key.items():
        fact = facts.get(identity)
        if (
            fact is not None
            and fact.get("input_sha256") == subject.input_sha256
            and fact.get("subject_name") == subject.subject_name
        ):
            transfers[identity] = fact

    local_title: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    for identity, fact in transfers.items():
        subject = subject_by_key[identity]
        if subject.plan_key:
            local_title[(subject.plan_key, subject.title, subject.chair)][
                str(fact["category_code"])
            ] += 1
    local_title_category: dict[tuple[str, str, str], str] = {}
    for key, counts in local_title.items():
        ranked = counts.most_common()
        if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
            local_title_category[key] = ranked[0][0]

    title_chair, title, _title_dominant = _taxonomy_consensus(facts)
    provisional: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    allowed_unclassified: list[str] = []
    for identity, subject in subject_by_key.items():
        if identity in transfers:
            continue
        category = None
        rule = None
        local_key = (
            (subject.plan_key, subject.title, subject.chair) if subject.plan_key else None
        )
        if local_key is not None and local_key in local_title_category:
            category = local_title_category[local_key]
            rule = "plan_title_chair_consensus"
        elif (subject.title, subject.chair) in title_chair:
            category = title_chair[(subject.title, subject.chair)]
            rule = "exact_title_chair_consensus"
        elif subject.title in title:
            category = title[subject.title]
            rule = "exact_title_dominant"
        else:
            category, rule = _rule_category(subject.title, subject.chair)
        if category is None:
            if subject.general:
                allowed_unclassified.append(
                    f"{subject.subject_type}:{subject.external_key}"
                )
                continue
            blockers.append(
                {
                    "subject_type": subject.subject_type,
                    "subject_external_key": subject.external_key,
                    "subject_name": subject.subject_name,
                    "plan_key": subject.plan_key,
                    "chair": subject.chair,
                    "reason": "no_exact_transfer_and_no_taxonomy_decision",
                }
            )
            continue
        provisional.append(
            {
                "subject_type": subject.subject_type,
                "subject_external_key": subject.external_key,
                "category_code": category,
                "rule": rule,
                "reason": f"taxonomy_rule:{rule};requires_review",
            }
        )

    corrections_applied: list[dict[str, Any]] = []
    correction_identities: set[tuple[str, str]] = set()
    for identity, subject in subject_by_key.items():
        correction = _correction_for(subject)
        if correction is None:
            continue
        correction_identities.add(identity)
        corrections_applied.append(
            {
                "subject_type": subject.subject_type,
                "subject_external_key": subject.external_key,
                "subject_name": subject.subject_name,
                "plan_key": subject.plan_key,
                "chair": subject.chair,
                "category_code": correction["category_code"],
                "review_status": correction["review_status"],
                "reason": correction["reason"],
                "sources": list(correction["sources"]),
            }
        )

    provisional_by_key = {
        (row["subject_type"], row["subject_external_key"]): row for row in provisional
    }
    corrections_by_key = {
        (row["subject_type"], row["subject_external_key"]): row for row in corrections_applied
    }
    chosen_category: dict[tuple[str, str], str] = {}
    chosen_kind: dict[tuple[str, str], str] = {}
    for identity, fact in transfers.items():
        chosen_category[identity] = str(fact["category_code"])
        chosen_kind[identity] = "transfer"
    for identity, correction in corrections_by_key.items():
        chosen_category[identity] = str(correction["category_code"])
        chosen_kind[identity] = "correction"
    for identity, decision in provisional_by_key.items():
        chosen_category[identity] = str(decision["category_code"])
        chosen_kind[identity] = "provisional"

    groups: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for identity, subject in subject_by_key.items():
        if subject.general:
            continue
        if subject.subject_type != "curriculum_item" or not subject.plan_key:
            continue
        category = chosen_category.get(identity)
        if category:
            groups[(subject.plan_key, subject.title)].append((identity, category))
    normalized_conflicts: list[dict[str, Any]] = []
    unresolved_conflicts: list[dict[str, Any]] = []
    for (plan_key, title), members in groups.items():
        categories = [category for _identity, category in members]
        if len(set(categories)) <= 1:
            continue
        transfer_categories = [
            chosen_category[identity]
            for identity, _category in members
            if chosen_kind.get(identity) == "transfer"
        ]
        correction_categories = [
            chosen_category[identity]
            for identity, _category in members
            if chosen_kind.get(identity) == "correction"
        ]
        pool = transfer_categories or correction_categories or categories
        target = Counter(pool).most_common(1)[0][0]
        for identity, category in members:
            if category == target:
                continue
            if chosen_kind.get(identity) == "provisional":
                decision = provisional_by_key[identity]
                decision["category_code"] = target
                decision["reason"] = (
                    f"{decision['reason']};within_plan_title_conflict_normalized:{target}"
                )
                normalized_conflicts.append(
                    {
                        "plan_key": plan_key,
                        "title": title,
                        "subject_external_key": decision["subject_external_key"],
                        "before": category,
                        "after": target,
                    }
                )
            else:
                unresolved_conflicts.append(
                    {
                        "plan_key": plan_key,
                        "title": title,
                        "subject_external_key": identity[1],
                        "kind": chosen_kind.get(identity),
                        "category": category,
                        "target": target,
                    }
                )
    if unresolved_conflicts:
        raise AcademicReleaseError(
            "verified transfer/correction rows still conflict within a plan: "
            f"{len(unresolved_conflicts)} rows: {unresolved_conflicts[:3]}"
        )

    carryover_rows: list[dict[str, Any]] = []
    repair_rows: list[dict[str, Any]] = []
    correction_rows: list[dict[str, Any]] = []
    taxonomy_rows: list[dict[str, Any]] = []
    repair_package_keys = {
        str(fact.get("repair_run_key"))
        for fact in transfers.values()
        if fact.get("provenance_run") == "review2_repair"
    }
    if len(repair_package_keys) > 1:
        raise AcademicReleaseError("review-2 repairs carry more than one package run key")
    for identity, subject in subject_by_key.items():
        if identity in correction_identities:
            correction = corrections_by_key[identity]
            prior = transfers.get(identity) or facts.get(identity)
            reasons = []
            if prior is not None:
                reasons.extend(str(reason) for reason in prior.get("review_reasons") or [])
            if correction["reason"] not in reasons:
                reasons.append(correction["reason"])
            correction_rows.append(
                {
                    "subject_type": subject.subject_type,
                    "subject_external_key": subject.external_key,
                    "category_code": correction["category_code"],
                    "input_sha256": subject.input_sha256,
                    "confidence": prior.get("confidence") if prior else 0,
                    "probabilities": prior.get("probabilities") if prior else {},
                    "jev_answer": prior.get("jev_answer") if prior else {},
                    "review_reasons": reasons,
                    "review_status": correction["review_status"],
                }
            )
            continue
        if identity in transfers:
            fact = transfers[identity]
            payload = {
                "subject_type": subject.subject_type,
                "subject_external_key": subject.external_key,
                "category_code": fact["category_code"],
                "input_sha256": subject.input_sha256,
                "confidence": fact["confidence"],
                "probabilities": fact["probabilities"],
                "jev_answer": fact["jev_answer"],
                "review_reasons": list(fact.get("review_reasons") or []),
                "review_status": fact["review_status"],
            }
            if fact.get("provenance_run") == "review2_repair":
                repair_rows.append(payload)
            else:
                carryover_rows.append(payload)
            continue
        decision = provisional_by_key.get(identity)
        if decision is None:
            continue
        taxonomy_rows.append(
            {
                "subject_type": subject.subject_type,
                "subject_external_key": subject.external_key,
                "category_code": decision["category_code"],
                "input_sha256": subject.input_sha256,
                "confidence": 0,
                "probabilities": {},
                "jev_answer": {
                    "choice": decision["category_code"],
                    "decision": decision["rule"],
                    "provenance": "deterministic-taxonomy-v1",
                },
                "review_reasons": [decision["reason"]],
                "review_status": "needs_review",
            }
        )

    def _result_digest(rows: Sequence[Mapping[str, Any]]) -> str:
        ordered = sorted(
            rows, key=lambda row: (row["subject_type"], row["subject_external_key"])
        )
        return _sha256_bytes(_jsonl_bytes(ordered))

    source_input_sha256 = _sha256_bytes(
        "\n".join(
            f"{subject.subject_type}\0{subject.external_key}\0{subject.input_sha256}"
            for subject in sorted(
                subjects, key=lambda item: (item.subject_type, item.external_key)
            )
        ).encode("utf-8")
    )
    runs: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []

    def _add_run(
        rows: Sequence[Mapping[str, Any]],
        *,
        provider: str,
        requested: str,
        resolved: str,
        prompt_version: str,
        policy: str,
        run_key: str | None = None,
        result_sha256: str | None = None,
        extra_usage: Mapping[str, Any] | None = None,
    ) -> None:
        if not rows:
            return
        digest = result_sha256 or _result_digest(rows)
        resolved_key = run_key or f"{provider}:{digest}"
        usage = {
            "model_calls": 0,
            "facts": len(rows),
            "decision_counts": dict(
                sorted(Counter(row["review_status"] for row in rows).items())
            ),
            "provenance": provider,
        }
        if extra_usage:
            usage.update(extra_usage)
        runs.append(
            _run_metadata(
                run_key=resolved_key,
                provider=provider,
                requested_model=requested,
                resolved_model_version=resolved,
                prompt_version=prompt_version,
                prompt_policy=policy,
                source_bundle_sha256=bundle_input_digest,
                source_input_sha256=source_input_sha256,
                result_sha256=digest,
                usage=usage,
            )
        )
        for row in rows:
            all_rows.append({**row, "run_key": resolved_key})

    _add_run(
        carryover_rows,
        provider="andromeda-reviewed-carryover",
        requested="no-new-model-call",
        resolved="exact-input-carryover-of-existing-predictions",
        prompt_version="exact-input-admissions-v1",
        policy=PROMPT_POLICY,
        run_key=f"classification:exact-input-carryover:{CLASSIFICATION_RUN_DATE}:{_result_digest(carryover_rows)}"
        if carryover_rows
        else None,
    )
    repair_expected = int(review2["expected_count"] or 0)
    repair_complete = len(repair_rows) == repair_expected
    repair_key = (
        next(iter(repair_package_keys), None)
        if repair_complete
        else f"classification-repair:{CLASSIFICATION_TAXONOMY_KEY}:{CLASSIFICATION_TAXONOMY_VERSION}:{_result_digest(repair_rows)}"
    )
    _add_run(
        repair_rows,
        provider="andromeda-category-repair",
        requested="none:deterministic-rules-v2",
        resolved="deterministic-rules-v2",
        prompt_version="subject-classification-repair-rules-v2",
        policy=CORRECTION_PROMPT_POLICY,
        run_key=repair_key,
        result_sha256=str(review2["result_sha256"]) if repair_complete else None,
        extra_usage={
            "kind": "subject-classification-repair-package",
            "package_result_sha256": review2["result_sha256"],
            "journal_sha256": review2["journal_sha256"],
            "rules_version": review2["rules_version"],
            "package_expected_count": repair_expected,
            "facts_not_carried_because_superseded_or_dropped": max(
                0, repair_expected - len(repair_rows)
            ),
        },
    )
    _add_run(
        correction_rows,
        provider="andromeda-confirmed-corrections",
        requested="none:confirmed-corrections-v1",
        resolved="confirmed-corrections-v1",
        prompt_version="confirmed-corrections-v1",
        policy=CORRECTION_PROMPT_POLICY,
        run_key=f"classification-confirmed-corrections:v1:{_result_digest(correction_rows)}"
        if correction_rows
        else None,
    )
    _add_run(
        taxonomy_rows,
        provider="andromeda-taxonomy-rules",
        requested="none:deterministic-taxonomy-v1",
        resolved="deterministic-taxonomy-v1",
        prompt_version="deterministic-taxonomy-v1",
        policy=TAXONOMY_PROMPT_POLICY,
        run_key=f"classification-taxonomy-rules:v1:{_result_digest(taxonomy_rows)}"
        if taxonomy_rows
        else None,
    )

    batch = {
        "schema_version": 1,
        "kind": "academic-repair-release-classification",
        "build_version": BUILD_VERSION,
        "bundle_input_digest": bundle_input_digest,
        "subject_input_digest": subject_input_digest,
        "source_input_sha256": source_input_sha256,
        "taxonomy": {
            "taxonomy_key": CLASSIFICATION_TAXONOMY_KEY,
            "taxonomy_version": CLASSIFICATION_TAXONOMY_VERSION,
        },
        "review2": review2,
        "runs": runs,
        "rows": sorted(
            all_rows, key=lambda row: (row["subject_type"], row["subject_external_key"])
        ),
        "decisions": {
            "transferred": len(carryover_rows) + len(repair_rows),
            "carryover": len(carryover_rows),
            "review2_repaired": len(repair_rows),
            "review2_package_expected": int(review2["expected_count"] or 0),
            "confirmed_corrections": len(correction_rows),
            "taxonomy_provisional": len(taxonomy_rows),
            "unclassified": len(blockers),
        },
        "corrections": corrections_applied,
        "normalized_within_plan_conflicts": normalized_conflicts,
        "blockers": blockers,
        "allow_unclassified_subject_keys": allowed_unclassified,
        "complete": not blockers,
    }
    batch["result_sha256"] = _sha256_json(
        {key: value for key, value in batch.items() if key != "result_sha256"}
    )
    output = Path(output_path).expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(batch, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return batch


def publication_batch_from_document(batch: Mapping[str, Any]) -> Any:
    """Convert the JSON batch into the DB repository's verified batch type."""

    from andromeda_db.repositories.release_publication import (
        VerifiedClassificationBatch,
    )

    runs = []
    for run in batch.get("runs") or []:
        runs.append(
            {
                **run,
                "started_at": datetime.fromisoformat(str(run["started_at"])),
                "completed_at": datetime.fromisoformat(str(run["completed_at"])),
            }
        )
    return VerifiedClassificationBatch(
        runs=runs,
        rows=list(batch.get("rows") or []),
        require_complete=True,
        allow_unclassified_subject_keys=list(
            batch.get("allow_unclassified_subject_keys") or []
        ),
    )


def publish_candidate_bundle(
    *,
    bundle_dir: str | Path,
    classification_batch_path: str | Path,
    engine: Any,
    settings: Any,
    actor: str | None = None,
) -> dict[str, Any]:
    """Publish a candidate and its complete classification in one transaction.

    This is the production-safe entrypoint for the repaired release. The
    classification facts are inserted by ``publish_projection`` before the
    active pointer changes, so an incomplete or mismatched batch rolls the
    whole release back and leaves the active pointer unchanged.
    """

    from andromeda_db.repositories.release_publication import publish_projection

    from andromeda_api.application.publication import prepare_release_archive

    projection = project_bundle(bundle_dir)
    document = json.loads(
        Path(classification_batch_path).expanduser().read_text(encoding="utf-8")
    )
    if document.get("bundle_input_digest") != projection.input_digest:
        raise AcademicReleaseError(
            "classification batch does not belong to the candidate bundle digest"
        )
    if not document.get("complete"):
        raise AcademicReleaseError(
            "classification batch is incomplete; publication is blocked before the database write"
        )
    prepare_release_archive(projection)
    return publish_projection(
        engine,
        settings,
        projection,
        actor=actor,
        verified_classifications=publication_batch_from_document(document),
    )


def verify_candidate_bundle(
    *,
    baseline_bundle: str | Path,
    candidate_bundle: str | Path,
    classification_batch_path: str | Path | None = None,
) -> dict[str, Any]:
    """Validate, dry-run, and compare the candidate with its exact baseline."""

    baseline_path = Path(baseline_bundle).expanduser()
    candidate_path = Path(candidate_bundle).expanduser()
    validation = validate_bundle(candidate_path)
    if not validation.get("valid"):
        raise AcademicReleaseError("candidate bundle failed validation")
    projection = project_bundle(candidate_path)
    with BundleReader(baseline_path) as baseline_reader, BundleReader(
        candidate_path
    ) as candidate_reader:
        baseline_hashes = {item.relative_path: item.sha256 for item in baseline_reader.files}
        candidate_hashes = {item.relative_path: item.sha256 for item in candidate_reader.files}
    changed = {
        name: {"before": baseline_hashes.get(name), "after": candidate_hashes.get(name)}
        for name in sorted(set(baseline_hashes) | set(candidate_hashes))
        if baseline_hashes.get(name) != candidate_hashes.get(name)
    }
    protected = sorted(
        name
        for name in baseline_hashes
        if name.startswith("data/")
        and name not in TARGET_DATASETS
        and baseline_hashes.get(name) == candidate_hashes.get(name)
    )
    protected_expected = sorted(
        name
        for name in baseline_hashes
        if name.startswith("data/") and name not in TARGET_DATASETS
    )
    if protected != protected_expected:
        raise AcademicReleaseError("a protected dataset changed in the candidate bundle")
    result: dict[str, Any] = {
        "schema_version": 1,
        "kind": "academic-repair-release-verification",
        "valid": True,
        "bundle_input_digest": validation["input"]["digest"],
        "release_key": projection.release_key,
        "dry_run": {
            "database_connection_opened": False,
            "network_requests": 0,
            "release_key": projection.release_key,
            "source_dataset_counts": projection.report["source_dataset_counts"],
        },
        "validation": {
            "valid": validation["valid"],
            "errors": len(validation["errors"]),
            "warnings": len(validation["warnings"]),
            "dataset_counts": validation["counts"],
        },
        "changed_files": changed,
        "protected_datasets": protected,
        "protected_datasets_unchanged": True,
    }
    if classification_batch_path is not None:
        batch = json.loads(
            Path(classification_batch_path).expanduser().read_text(encoding="utf-8")
        )
        if batch.get("bundle_input_digest") != validation["input"]["digest"]:
            raise AcademicReleaseError("classification batch belongs to another bundle digest")
        result["classification"] = {
            "complete": bool(batch.get("complete")),
            "decisions": batch.get("decisions"),
            "blockers": len(batch.get("blockers") or []),
            "runs": len(batch.get("runs") or []),
            "rows": len(batch.get("rows") or []),
        }
    return result


def _main_build(arguments: argparse.Namespace) -> int:
    report = build_candidate_bundle(
        baseline_bundle=arguments.baseline,
        candidates_dir=arguments.candidates,
        output_dir=arguments.output,
        base_release_id=arguments.base_release_id,
        base_source_bundle_sha256=arguments.base_digest,
    )
    Path(arguments.report).parent.mkdir(parents=True, exist_ok=True)
    Path(arguments.report).write_text(
        json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _main_facts(arguments: argparse.Namespace) -> int:
    report = build_source_facts(
        baseline_bundle=arguments.baseline,
        baseline_facts_csv=arguments.facts_csv,
        review2_package_path=arguments.review2,
        output_path=arguments.output,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _main_classify(arguments: argparse.Namespace) -> int:
    batch = build_classification_batch(
        bundle_dir=arguments.bundle,
        source_facts_path=arguments.facts,
        review2_package_path=arguments.review2,
        output_path=arguments.output,
    )
    print(
        json.dumps(
            {
                "output": str(Path(arguments.output).resolve()),
                "complete": batch["complete"],
                "decisions": batch["decisions"],
                "runs": [run["run_key"] for run in batch["runs"]],
                "result_sha256": batch["result_sha256"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0 if batch["complete"] else 2


def _main_verify(arguments: argparse.Namespace) -> int:
    report = verify_candidate_bundle(
        baseline_bundle=arguments.baseline,
        candidate_bundle=arguments.bundle,
        classification_batch_path=arguments.classifications,
    )
    body = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if arguments.report:
        Path(arguments.report).parent.mkdir(parents=True, exist_ok=True)
        Path(arguments.report).write_text(body, encoding="utf-8")
    print(body)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="academic-release-repair")
    actions = parser.add_subparsers(dest="action", required=True)
    build = actions.add_parser("build", help="assemble the candidate bundle from the active archive")
    build.add_argument("--baseline", required=True)
    build.add_argument("--candidates", required=True)
    build.add_argument("--output", required=True)
    build.add_argument("--base-release-id", required=True)
    build.add_argument("--base-digest", required=True)
    build.add_argument("--report", required=True)
    facts = actions.add_parser("facts", help="rebuild keyed pre-candidate facts from the baseline CSV")
    facts.add_argument("--baseline", required=True)
    facts.add_argument("--facts-csv", required=True)
    facts.add_argument("--review2", required=True)
    facts.add_argument("--output", required=True)
    classify = actions.add_parser("classify", help="derive the verified classification batch")
    classify.add_argument("--bundle", required=True)
    classify.add_argument("--facts", required=True)
    classify.add_argument("--review2", required=True)
    classify.add_argument("--output", required=True)
    verify = actions.add_parser("verify", help="validate, dry-run and compare the candidate")
    verify.add_argument("--baseline", required=True)
    verify.add_argument("--bundle", required=True)
    verify.add_argument("--classifications")
    verify.add_argument("--report")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    try:
        if arguments.action == "build":
            return _main_build(arguments)
        if arguments.action == "facts":
            return _main_facts(arguments)
        if arguments.action == "classify":
            return _main_classify(arguments)
        if arguments.action == "verify":
            return _main_verify(arguments)
    except (AcademicReleaseError, ValueError, OSError) as error:
        print(f"academic repair release failed: {error}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CONFIRMED_CORRECTIONS",
    "TARGET_PLANS",
    "AcademicReleaseError",
    "build_candidate_bundle",
    "build_classification_batch",
    "main",
    "verify_candidate_bundle",
]
