"""Audited repair candidate for release-scoped subject categories.

The public API serves exactly one category per typed subject row: the fact of
the latest immutable classification run, ordered by ``completed_at``.  A
correction is therefore expressed as a new *sparse* run that contains only the
reviewed rows; every other row keeps its current fact.

Three decision classes are kept apart on purpose:

* ``source_confirmed`` - a reviewed subject decision backed by a cited public
  primary/advertising source.  It has priority over the model.  Published as
  ``review_status=classified`` with ``category_source_confirmed:<decision>``.
* ``policy`` - a taxonomy-boundary check (for example: category 16 is reserved
  for practices, research and final attestation).  Published as
  ``review_status=needs_review`` with ``category_policy:<rule>``.
* ``heuristic`` - a statistical or model-consistency tie-break.  Published as
  ``review_status=needs_review`` with ``category_heuristic:<rule>``.

The repair never recomputes model provenance: the publication path copies the
prior row's ``confidence``, ``probabilities``, ``jev_answer`` and
``input_sha256`` unchanged.  Only the category, the review status and the
reason keys are new facts.

Input is the read-only public snapshot captured from the active release
(``release``, ``plans``, ``items``); no database or production access is needed
to build and verify a candidate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from andromeda_db.repositories.classification import (
    ClassificationPersistenceError,
    inspect_classification_repair_base,
    load_active_classification_subjects,
    load_classification_repair_run,
    persist_classification_repair,
)

from andromeda_api.application.classification.taxonomy import (
    CATEGORY_NAMES,
    TAXONOMY_KEY,
    TAXONOMY_VERSION,
)

REPAIR_SCHEMA_VERSION = 2
REPAIR_RULES_VERSION = "subject-classification-repair-rules-v2"
REPAIR_PROVIDER = "andromeda-category-repair"
REPAIR_REQUESTED_MODEL = "none:deterministic-rules-v2"
REPAIR_RESOLVED_MODEL = "deterministic-rules-v2"
JOURNAL_KIND = "subject-classification-repair-journal"
PACKAGE_KIND = "subject-classification-repair-package"
JOURNAL_FILENAME = "classification-repair-journal.json"
PACKAGE_FILENAME = "classification-repair-package.json"
VERIFICATION_FILENAME = "classification-repair-verification.json"

DECISION_SOURCE_CONFIRMED = "source_confirmed"
DECISION_POLICY = "policy"
DECISION_HEURISTIC = "heuristic"
DECISION_ROLLBACK = "rollback"
DECISION_KINDS = frozenset(
    {DECISION_SOURCE_CONFIRMED, DECISION_POLICY, DECISION_HEURISTIC, DECISION_ROLLBACK}
)
REASON_PREFIX_BY_KIND = {
    DECISION_SOURCE_CONFIRMED: "category_source_confirmed",
    DECISION_POLICY: "category_policy",
    DECISION_HEURISTIC: "category_heuristic",
    DECISION_ROLLBACK: "category_rollback",
}
REVIEW_STATUS_BY_KIND = {
    DECISION_SOURCE_CONFIRMED: "classified",
    DECISION_POLICY: "needs_review",
    DECISION_HEURISTIC: "needs_review",
    DECISION_ROLLBACK: "needs_review",
}
TAXONOMY_POLICY_16 = "taxonomy-16-practices-only"
PRACTICE_MARKERS = (
    "практик",
    "практикум",
    "нир",
    "вкр",
    "аттестац",
    "производственн",
    "преддипломн",
    "научно-исследовательск",
    "квалификационн",
    "стажировк",
)

SUBJECT_TYPE = "curriculum_item"
EXCLUDED_WORKLOAD_SCOPES = frozenset({"optional", "non_credit"})
PROBABILITY_SUM_TOLERANCE = 0.015

PAIR_MAJORITY_SHARE = 0.50
CHAIR_PLURALITY_SHARE = 0.60
CHAIR_PLURALITY_MINIMUM_ROWS = 5
TITLE_CONSENSUS_SHARE = 0.90
TITLE_CONSENSUS_MINIMUM_ROWS = 10
CHAIR_CONSENSUS_SHARE = 0.90
CHAIR_CONSENSUS_MINIMUM_ROWS = 5
TITLE_OUTLIER_SHARE = 0.95
TITLE_OUTLIER_MINIMUM_ROWS = 10

REASON_WITHIN_PLAN_MAJORITY = "within_plan_majority"
REASON_CHAIR_PLURALITY = "same_title_same_chair_plurality"
REASON_TITLE_CONSENSUS = "same_title_consensus"
REASON_STRONGEST_ROW = "model_strongest_row"
REASON_CHAIR_CONSENSUS = "same_title_same_chair_consensus"
REASON_TITLE_OUTLIER = "cross_plan_dominant_title_outlier"
REASON_COMMENT = {
    REASON_WITHIN_PLAN_MAJORITY: (
        "The plan already assigned the same category to more than half of the rows "
        "for this name; the deviating rows are aligned with that plan-local majority."
    ),
    REASON_CHAIR_PLURALITY: (
        "The same name is taught by the same chair in several plans; the chair-wide "
        "plurality is the best available evidence for the single plan-local category."
    ),
    REASON_TITLE_CONSENSUS: (
        "At least 90% of the same-name rows across all plans share one category; "
        "the plan-local split is aligned with that consensus."
    ),
    REASON_STRONGEST_ROW: (
        "No majority or consensus exists; the category of the highest-confidence "
        "model answer in the pair is applied to the whole pair for plan-local "
        "consistency. This is a tie-break, not new evidence."
    ),
    REASON_CHAIR_CONSENSUS: (
        "A solitary plan-local answer contradicts at least 90% of the same-name, "
        "same-chair rows in other plans."
    ),
    REASON_TITLE_OUTLIER: (
        "A solitary plan-local answer contradicts at least 95% of the same-name "
        "rows in other plans."
    ),
}

POLICY_16_COMMENT = {
    "id": TAXONOMY_POLICY_16,
    "rationale": (
        "Категория 16 определена как «Практики, НИР, выпускная работа и итоговая "
        "аттестация». Название не содержит признака практики/НИР/ВКР, а в паре есть "
        "непроизводственная категория, поэтому выбранная моделью 16 к предмету не "
        "применяется."
    ),
    "sources": ("taxonomy:bmstu-subject-domain-16:v1#16",),
}


@dataclass(frozen=True)
class CategoryDecision:
    """A reviewed subject decision with an explicit scope and provenance."""

    decision_id: str
    title: str
    category: str
    kind: str
    rationale: str
    sources: tuple[str, ...]
    chair: str | None = None
    plan_codes: tuple[str, ...] = ()

    def scope(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "chair": self.chair,
            "plan_codes": list(self.plan_codes),
        }

    def document(self) -> dict[str, Any]:
        return {
            "id": self.decision_id,
            "kind": self.kind,
            "title": self.title,
            "chair": self.chair,
            "plan_codes": list(self.plan_codes),
            "category": self.category,
            "rationale": self.rationale,
            "sources": list(self.sources),
        }

    def priority(self) -> int:
        return (2 if self.plan_codes else 0) + (1 if self.chair else 0)


# Reviewed subject decisions.  These run before any statistical rule and are
# never overridden by the model.  Each entry names the exact scope, the primary
# source and the reason why the category is the correct one.
CATEGORY_DECISIONS: tuple[CategoryDecision, ...] = (
    CategoryDecision(
        decision_id="tmm-rk2-09",
        title="теория механизмов и машин",
        chair="РК2",
        category="09",
        kind=DECISION_SOURCE_CONFIRMED,
        rationale=(
            "Кафедра РК2 ведёт ТММ как курс структурного, кинематического и "
            "динамического исследования механизмов; это механика и инженерный расчёт "
            "(09), а не конструирование (08) и не автоматика (07)."
        ),
        sources=(
            "https://press.bmstu.ru/catalog/item/5564/",
            "https://press.bmstu.ru/catalog/item/7412/",
        ),
    ),
    CategoryDecision(
        decision_id="space-flight-fn3-010303-02-09",
        title="механика космического полета",
        chair="ФН3",
        plan_codes=("01.03.03-02",),
        category="09",
        kind=DECISION_SOURCE_CONFIRMED,
        rationale=(
            "Профиль 01.03.03 ФН-3 «Механика и математическое моделирование» "
            "включает механику космического полёта в разделы динамики кафедры; "
            "дисциплина относится к механике (09), а не к отраслевой специализации (11)."
        ),
        sources=(
            "https://fn.bmstu.ru/sections/program-fn-3-010303/",
            "https://fn.bmstu.ru/departments/fn-3/",
        ),
    ),
    CategoryDecision(
        decision_id="engineering-computer-graphics-rk1-08",
        title="инженерная и компьютерная графика",
        chair="РК1",
        category="08",
        kind=DECISION_SOURCE_CONFIRMED,
        rationale=(
            "Курс кафедры РК1 «Инженерная графика» формирует навыки конструкторской "
            "документации, проектно-конструкторской работы и компьютерной графики; "
            "это конструирование/CAD (08), а не дизайн и визуальные дисциплины (12)."
        ),
        sources=(
            "https://www.iu3.bmstu.ru/Course/Details/109",
            "audit:andromeda-classification-findings-2026-10-29#engineering-computer-graphics",
        ),
    ),
    CategoryDecision(
        decision_id="design-practice-16",
        title="проектно-конструкторская практика",
        category="16",
        kind=DECISION_SOURCE_CONFIRMED,
        rationale=(
            "СУОС 24.05.06 относит «Проектно-конструкторскую практику» к типам "
            "производственной практики; это практика (16) по определению категории."
        ),
        sources=("https://mf.bmstu.ru/sveden/files/SUOS_24.05.06_2021-07-01.pdf",),
    ),
    CategoryDecision(
        decision_id="radio-equipment-testing-rl6-110501-05-11",
        title="испытания радиоэлектронных систем",
        chair="РЛ6",
        plan_codes=("11.05.01-05",),
        category="11",
        kind=DECISION_SOURCE_CONFIRMED,
        rationale=(
            "Дисциплина «Испытания радиоэлектронных систем» — инженерный курс методов "
            "испытаний радиоаппаратуры кафедры РЛ6 (профиль 11.05.01-05), а не практика, "
            "НИР или итоговая аттестация; это отраслевая инженерная специализация (11)."
        ),
        sources=(
            "https://library.bmstu.ru/Catalog/Details/608121",
            "https://press.bmstu.ru/catalog/item/878",
            "https://rl6.bmstu.ru/vysshee-obrazovanie/",
        ),
    ),
)

REVIEWED_EXAMPLES: tuple[dict[str, str], ...] = (
    {
        "plan_code": "01.03.04-03",
        "title": "Инженерная и компьютерная графика",
        "expected_category": "08",
        "expected_decision": "engineering-computer-graphics-rk1-08",
    },
    {
        "plan_code": "01.03.03-02",
        "title": "Механика космического полета",
        "expected_category": "09",
        "expected_decision": "space-flight-fn3-010303-02-09",
    },
    {
        "plan_code": "27.03.04-01",
        "title": "Теоретическая механика",
        "expected_category": "09",
    },
    {
        "plan_code": "15.05.01-01",
        "title": "Теория механизмов и машин",
        "expected_category": "09",
        "expected_decision": "tmm-rk2-09",
    },
    {
        "plan_code": "15.03.03-01",
        "title": "Механика жидкости и газа",
        "expected_category": "09",
    },
    {
        "plan_code": "24.05.02-09",
        "title": "Механика жидкости и газа. Часть 1",
        "expected_category": "09",
    },
    {
        "plan_code": "24.05.06-04",
        "title": "Проектно-конструкторская практика",
        "expected_category": "16",
        "expected_decision": "design-practice-16",
    },
    {
        "plan_code": "11.05.01-05",
        "title": "Испытания радиоэлектронных систем",
        "expected_category": "11",
        "expected_decision": "radio-equipment-testing-rl6-110501-05-11",
    },
)

ANOMALY_CLASSES = {
    "within_plan_category_conflict": {
        "description": "A plan served one discipline name with more than one category.",
        "verification_stage": "repaired by this candidate; no primary source needed",
    },
    "cross_plan_title_divergence": {
        "description": (
            "The same normalized title keeps different categories in different plans. "
            "This is preserved context, not automatically a defect."
        ),
        "verification_stage": (
            "compare the programme and the working syllabus of each plan before any "
            "cross-plan unification"
        ),
    },
    "plan_hours_mismatch": {
        "description": "Declared plan hours differ from the sum of the parsed row hours.",
        "verification_stage": "re-open the primary curriculum document; hours stay untouched",
    },
    "unverified_plan": {
        "description": "The plan is not confirmed against its primary document.",
        "verification_stage": "confirm the source PDF before using its charts",
    },
    "unclassified_main_row": {
        "description": "A main-load row has no subject classification.",
        "verification_stage": "classify the row before expecting a category in the API",
    },
    "carried_classification_run": {
        "description": (
            "The active categories come from a carried-over prediction run rather than "
            "a fresh Jev run on this release."
        ),
        "verification_stage": "rerun Jev on the exact active bundle if provenance must be direct",
    },
    "pre_existing_needs_review": {
        "description": "Rows that already carried model review reasons before the repair.",
        "verification_stage": "manual model-output review; not changed by this candidate",
    },
}


class RepairError(RuntimeError):
    """The snapshot, journal or repair package failed a contract check."""


def normalize_title(value: str) -> str:
    return " ".join(
        unicodedata.normalize("NFKC", value).lower().replace("ё", "е").split()
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _is_digest(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _decimal(value: Any, *, field: str, identity: str) -> Decimal:
    if value in (None, ""):
        return Decimal(0)
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise RepairError(f"{field} is not numeric for {identity}") from error


def _integer(value: Any, *, field: str, identity: str) -> int:
    number = _decimal(value, field=field, identity=identity)
    if number != number.to_integral_value():
        raise RepairError(f"{field} is not whole for {identity}")
    return int(number)


def _read_snapshot(document: Mapping[str, Any]) -> dict[str, Any]:
    release = document.get("release")
    release_key_hint = release if isinstance(release, str) else None
    if not isinstance(release, Mapping):
        snapshot_block = document.get("snapshot")
        release = (
            snapshot_block.get("release") if isinstance(snapshot_block, Mapping) else None
        )
    if not isinstance(release, Mapping):
        raise RepairError("the snapshot has no release block")
    release_key = release.get("release_key") or release_key_hint
    source_digest = release.get("source_bundle_sha256")
    if not isinstance(release_key, str) or not release_key:
        raise RepairError("the snapshot release has no release_key")
    if release_key_hint is not None and release_key_hint != release_key:
        raise RepairError("the snapshot release header contradicts its release block")
    if not _is_digest(source_digest):
        raise RepairError("the snapshot release has no lowercase SHA-256 bundle digest")

    plans = document.get("plans")
    items = document.get("items")
    if not isinstance(plans, list) or not isinstance(items, Mapping):
        raise RepairError("the snapshot must contain plans and per-plan items")
    programs = {
        row.get("external_key"): row
        for row in document.get("programs") or []
        if isinstance(row, Mapping)
    }

    plan_rows: list[dict[str, Any]] = []
    extracted: list[dict[str, Any]] = []
    scope = Counter(
        {
            "rows_total": 0,
            "excluded_workload_scope": 0,
            "excluded_physical_zero_credit": 0,
            "rows_main_load": 0,
            "excluded_physical_education": 0,
            "excluded_choice_unresolved": 0,
            "rows_audited": 0,
            "unclassified_audited_rows": 0,
        }
    )
    main_rows: list[dict[str, Any]] = []
    unscheduled_rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for plan in plans:
        if not isinstance(plan, Mapping):
            raise RepairError("the snapshot contains a malformed study plan")
        plan_key = plan.get("external_key")
        plan_code = plan.get("profile_code")
        if not isinstance(plan_key, str) or not plan_key:
            raise RepairError("a study plan has no external_key")
        plan_items = items.get(plan_key) or []
        if not isinstance(plan_items, list):
            raise RepairError(f"items of {plan_code} are not a list")
        declared_item_count = plan.get("item_count")
        if declared_item_count is not None:
            try:
                declared_item_count = int(declared_item_count)
            except (TypeError, ValueError) as error:
                raise RepairError(f"plan {plan_code} has a non-numeric item_count") from error
            if declared_item_count != len(plan_items):
                raise RepairError(
                    f"plan {plan_code} declares {declared_item_count} rows but the snapshot has "
                    f"{len(plan_items)}"
                )
        program = programs.get(plan.get("program_key")) or {}
        plan_row = {
            "plan_key": plan_key,
            "plan_code": plan_code,
            "program_key": plan.get("program_key"),
            "program_name": program.get("name"),
            "status": plan.get("status"),
            "declared_total_hours": plan.get("total_academic_hours"),
            "unavailable_reason": plan.get("unavailable_reason"),
            "study_plan_url": plan.get("study_plan_url"),
            "semester_totals": [
                {
                    "semester": row.get("semester"),
                    "hours": row.get("hours"),
                }
                for row in plan.get("semester_totals") or []
                if isinstance(row, Mapping)
            ],
        }
        plan_rows.append(plan_row)
        for item in plan_items:
            if not isinstance(item, Mapping):
                raise RepairError(f"plan {plan_code} contains a malformed row")
            external_key = item.get("external_key")
            if not isinstance(external_key, str) or not external_key:
                raise RepairError(f"a row of {plan_code} has no external_key")
            if external_key in seen_keys:
                raise RepairError(f"duplicate subject external key {external_key}")
            seen_keys.add(external_key)
            raw_title = item.get("discipline_name") or ""
            if not isinstance(raw_title, str) or not raw_title.strip():
                raise RepairError(f"row {external_key} has no discipline name")
            title = normalize_title(raw_title)
            physical = (
                item.get("general_education_category") == "physical_education"
                or ("физическ" in title and "культур" in title)
            )
            hours = _integer(item.get("hours"), field="hours", identity=external_key)
            credits = _decimal(item.get("credits"), field="credits", identity=external_key)
            scope["rows_total"] += 1
            if item.get("semester") is None:
                unscheduled_rows.append(
                    {
                        "subject_external_key": external_key,
                        "plan_key": plan_key,
                        "subject_name": raw_title.strip(),
                        "hours": hours,
                        "credits": float(credits),
                    }
                )
            if item.get("workload_scope") in EXCLUDED_WORKLOAD_SCOPES:
                scope["excluded_workload_scope"] += 1
                continue
            if physical and credits == 0:
                scope["excluded_physical_zero_credit"] += 1
                continue
            main_rows.append(
                {
                    "external_key": external_key,
                    "plan_key": plan_key,
                    "semester": item.get("semester"),
                    "hours": hours,
                    "credits": float(credits),
                }
            )
            scope["rows_main_load"] += 1
            if physical:
                scope["excluded_physical_education"] += 1
                continue
            if item.get("general_education_category") == "choice_unresolved":
                scope["excluded_choice_unresolved"] += 1
                continue
            scope["rows_audited"] += 1
            classification = item.get("subject_classification")
            if classification is None:
                scope["unclassified_audited_rows"] += 1
                continue
            extracted.append(
                _build_row(
                    item=item,
                    classification=classification,
                    plan=plan_row,
                    title=title,
                    raw_title=raw_title.strip(),
                    external_key=external_key,
                    hours=hours,
                )
            )
    return {
        "release": {
            "release_key": release_key,
            "source_bundle_sha256": source_digest,
            "activated_at": release.get("activated_at"),
            "mapper_version": release.get("mapper_version"),
        },
        "scope": dict(sorted(scope.items())),
        "rows": extracted,
        "main_rows": main_rows,
        "unscheduled_rows": unscheduled_rows,
        "plans": plan_rows,
    }


def _build_row(
    *,
    item: Mapping[str, Any],
    classification: Any,
    plan: Mapping[str, Any],
    title: str,
    raw_title: str,
    external_key: str,
    hours: int,
) -> dict[str, Any]:
    if not isinstance(classification, Mapping):
        raise RepairError(f"row {external_key} has a malformed classification")
    category = classification.get("category_code")
    if category not in CATEGORY_NAMES:
        raise RepairError(f"row {external_key} carries an unknown category {category!r}")
    confidence = classification.get("confidence")
    if not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise RepairError(f"row {external_key} carries invalid confidence")
    probabilities = classification.get("probabilities")
    if not isinstance(probabilities, Mapping) or set(probabilities) != set(CATEGORY_NAMES):
        raise RepairError(f"row {external_key} does not carry all 16 probabilities")
    if any(
        not isinstance(score, (int, float)) or not 0 <= score <= 1
        for score in probabilities.values()
    ):
        raise RepairError(f"row {external_key} carries invalid probabilities")
    if abs(sum(probabilities.values()) - 1.0) > PROBABILITY_SUM_TOLERANCE:
        raise RepairError(f"row {external_key} probabilities do not sum to one")
    review_reasons = classification.get("review_reasons") or []
    if not isinstance(review_reasons, list) or any(
        not isinstance(reason, str) for reason in review_reasons
    ):
        raise RepairError(f"row {external_key} carries malformed review reasons")
    return {
        "subject_type": SUBJECT_TYPE,
        "external_key": external_key,
        "subject_name": raw_title,
        "normalized_name": title,
        "plan_key": plan["plan_key"],
        "plan_code": plan["plan_code"],
        "program_key": plan["program_key"],
        "program_name": plan["program_name"],
        "chair": item.get("chair_name") or "",
        "semester": item.get("semester"),
        "hours": hours,
        "ordinal": _integer(item.get("ordinal"), field="ordinal", identity=external_key),
        "category": category,
        "confidence": float(confidence),
        "probabilities": {
            code: float(score) for code, score in sorted(probabilities.items())
        },
        "review_status": classification.get("review_status"),
        "review_reasons": sorted(set(review_reasons)),
        "run_key": classification.get("run_key"),
        "model": classification.get("model"),
    }


def _rank_categories(rows: Sequence[Mapping[str, Any]]) -> list[tuple[str, int]]:
    counts = Counter(row["category"] for row in rows)
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _share(rows: Sequence[Mapping[str, Any]], category: str) -> float:
    if not rows:
        return 0.0
    return sum(1 for row in rows if row["category"] == category) / len(rows)


def _strongest_row(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    return min(
        rows,
        key=lambda row: (-row["confidence"], row["category"], row["ordinal"]),
    )


def _pair_key(row: Mapping[str, Any]) -> tuple[str, str]:
    return (row["plan_key"], row["normalized_name"])


def _has_practice_marker(title: str) -> bool:
    return any(marker in title for marker in PRACTICE_MARKERS)


def _match_decision(row: Mapping[str, Any]) -> CategoryDecision | None:
    matches = [
        decision
        for decision in CATEGORY_DECISIONS
        if row["normalized_name"] == decision.title
        and (decision.chair is None or row["chair"] == decision.chair)
        and (not decision.plan_codes or row["plan_code"] in decision.plan_codes)
    ]
    if not matches:
        return None
    matches.sort(key=lambda decision: -decision.priority())
    best = matches[0]
    if (
        len(matches) > 1
        and matches[1].priority() == best.priority()
        and matches[1].category != best.category
    ):
        raise RepairError(
            f"reviewed decisions conflict for {row['normalized_name']} in {row['plan_code']}"
        )
    return best


def _decision_assignment(decision: CategoryDecision) -> dict[str, Any]:
    return {
        "category": decision.category,
        "reason_code": decision.decision_id,
        "kind": decision.kind,
        "decision_id": decision.decision_id,
        "rationale": decision.rationale,
        "sources": list(decision.sources),
        "scope": decision.scope(),
        "steps": [decision.decision_id],
        "evidence": {
            "scope": decision.scope(),
            "sources": list(decision.sources),
        },
    }


def _policy_assignment(category: str, evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "category": category,
        "reason_code": TAXONOMY_POLICY_16,
        "kind": DECISION_POLICY,
        "decision_id": TAXONOMY_POLICY_16,
        "rationale": POLICY_16_COMMENT["rationale"],
        "sources": list(POLICY_16_COMMENT["sources"]),
        "scope": {"rule": "title has no practice marker"},
        "steps": [TAXONOMY_POLICY_16],
        "evidence": evidence,
    }


def _heuristic_assignment(
    category: str, reason: str, evidence: dict[str, Any]
) -> dict[str, Any]:
    return {
        "category": category,
        "reason_code": reason,
        "kind": DECISION_HEURISTIC,
        "decision_id": reason,
        "rationale": REASON_COMMENT[reason],
        "sources": [],
        "scope": {"rule": reason},
        "steps": [reason],
        "evidence": evidence,
    }


def _guard_category_16(
    choice: dict[str, Any],
    ranked: Sequence[tuple[str, int]],
    title: str,
) -> dict[str, Any]:
    """Category 16 is reserved for practices, research and final attestation."""

    if choice["category"] != "16" or _has_practice_marker(title):
        return choice
    alternative = next((category for category, _count in ranked if category != "16"), None)
    if alternative is None:
        return choice
    return _policy_assignment(
        alternative,
        {
            **choice["evidence"],
            "rejected_category": "16",
            "pair_counts": dict(ranked),
        },
    )


def _resolve_rows(
    rows: Sequence[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Assign one category to every plan+name pair and list the cross-plan passes."""

    by_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_title_chair: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_title[row["normalized_name"]].append(row)
        by_title_chair[(row["normalized_name"], row["chair"])].append(row)
        by_pair[_pair_key(row)].append(row)

    assignments: dict[str, dict[str, Any]] = {}
    for row in rows:
        decision = _match_decision(row)
        if decision is not None:
            assignments[row["external_key"]] = _decision_assignment(decision)

    pair_report: list[dict[str, Any]] = []
    for key in sorted(by_pair):
        group = by_pair[key]
        before = _rank_categories(group)
        if len(before) == 1:
            continue
        decided = [
            assignments[row["external_key"]]
            for row in group
            if row["external_key"] in assignments
        ]
        if decided:
            categories = {assignment["category"] for assignment in decided}
            if len(categories) != 1:
                raise RepairError(
                    f"reviewed decisions disagree inside {key[0]} {key[1]}"
                )
            choice = decided[0]
            for row in group:
                if row["external_key"] in assignments:
                    continue
                if row["category"] != choice["category"]:
                    assignments[row["external_key"]] = {
                        **choice,
                        "kind": DECISION_POLICY,
                        "reason_code": f"scope-alignment:{choice['decision_id']}",
                        "decision_id": f"scope-alignment:{choice['decision_id']}",
                        "rationale": (
                            "Одна пара план+название обязана отдавать одну категорию; "
                            "строка вне области явного решения выровнена по нему."
                        ),
                        "steps": [
                            *choice["steps"],
                            f"scope-alignment:{choice['decision_id']}",
                        ],
                    }
        else:
            choice = _choose_pair_category(group, by_title, by_title_chair)
            for row in group:
                if row["category"] != choice["category"]:
                    assignments[row["external_key"]] = choice
        pair_report.append(
            {
                "plan_key": key[0],
                "plan_code": group[0]["plan_code"],
                "title": group[0]["subject_name"],
                "normalized_title": key[1],
                "chair": sorted({row["chair"] for row in group}),
                "rows": len(group),
                "categories_before": {code: count for code, count in before},
                "category_after": choice["category"],
                "reason_code": choice["reason_code"],
                "decision_kind": choice["kind"],
                "changed_rows": sum(
                    1 for row in group if row["category"] != choice["category"]
                ),
            }
        )

    cross_report = _apply_cross_plan_pass(
        by_pair, by_title, by_title_chair, assignments
    )
    return assignments, pair_report, cross_report


def _choose_pair_category(
    group: Sequence[Mapping[str, Any]],
    by_title: Mapping[str, Sequence[Mapping[str, Any]]],
    by_title_chair: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    ranked = _rank_categories(group)
    title = group[0]["normalized_name"]
    if ranked[0][1] > len(group) * PAIR_MAJORITY_SHARE:
        return _guard_category_16(
            _heuristic_assignment(
                ranked[0][0],
                REASON_WITHIN_PLAN_MAJORITY,
                {"pair_counts": dict(ranked), "pair_rows": len(group)},
            ),
            ranked,
            title,
        )

    chairs = sorted({row["chair"] for row in group})
    if len(chairs) == 1:
        chair_rows = by_title_chair[(title, chairs[0])]
        chair_ranked = _rank_categories(chair_rows)
        if (
            len(chair_rows) >= CHAIR_PLURALITY_MINIMUM_ROWS
            and _share(chair_rows, chair_ranked[0][0]) >= CHAIR_PLURALITY_SHARE
        ):
            return _guard_category_16(
                _heuristic_assignment(
                    chair_ranked[0][0],
                    REASON_CHAIR_PLURALITY,
                    {
                        "pair_counts": dict(ranked),
                        "pair_rows": len(group),
                        "chair": chairs[0],
                        "chair_counts": dict(chair_ranked),
                        "chair_rows": len(chair_rows),
                    },
                ),
                ranked,
                title,
            )

    title_rows = by_title[title]
    title_ranked = _rank_categories(title_rows)
    if (
        len(title_rows) >= TITLE_CONSENSUS_MINIMUM_ROWS
        and _share(title_rows, title_ranked[0][0]) >= TITLE_CONSENSUS_SHARE
    ):
        return _guard_category_16(
            _heuristic_assignment(
                title_ranked[0][0],
                REASON_TITLE_CONSENSUS,
                {
                    "pair_counts": dict(ranked),
                    "pair_rows": len(group),
                    "title_counts": dict(title_ranked),
                    "title_rows": len(title_rows),
                },
            ),
            ranked,
            title,
        )

    strongest = _strongest_row(group)
    return _guard_category_16(
        _heuristic_assignment(
            strongest["category"],
            REASON_STRONGEST_ROW,
            {
                "pair_counts": dict(ranked),
                "pair_rows": len(group),
                "strongest_row": {
                    "category": strongest["category"],
                    "confidence": strongest["confidence"],
                    "semester": strongest["semester"],
                    "hours": strongest["hours"],
                    "ordinal": strongest["ordinal"],
                },
            },
        ),
        ranked,
        title,
    )


def _apply_cross_plan_pass(
    by_pair: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    by_title: Mapping[str, Sequence[Mapping[str, Any]]],
    by_title_chair: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    assignments: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Align solitary plan-local answers that contradict the rest of the release.

    Groups that contain an explicit reviewed decision are never touched: a
    source-confirmed subject decision has priority over the model.
    """

    report: list[dict[str, Any]] = []
    for key in sorted(by_pair):
        group = by_pair[key]
        if any(row["external_key"] in assignments for row in group):
            continue
        current = {row["category"] for row in group}
        if len(current) != 1:
            raise RepairError(f"pair {key[0]} did not resolve to one category")
        category = current.pop()
        title = key[1]
        target: str | None = None
        reason = ""
        evidence: dict[str, Any] = {}
        chairs = sorted({row["chair"] for row in group})
        if len(chairs) == 1:
            chair_rows = by_title_chair[(title, chairs[0])]
            chair_ranked = _rank_categories(chair_rows)
            if (
                len(chair_rows) >= CHAIR_CONSENSUS_MINIMUM_ROWS
                and chair_ranked[0][0] != category
                and _share(chair_rows, chair_ranked[0][0]) >= CHAIR_CONSENSUS_SHARE
            ):
                target = chair_ranked[0][0]
                reason = REASON_CHAIR_CONSENSUS
                evidence = {
                    "chair": chairs[0],
                    "chair_counts": dict(chair_ranked),
                    "chair_rows": len(chair_rows),
                }
        if target is None:
            title_rows = by_title[title]
            title_ranked = _rank_categories(title_rows)
            if (
                len(title_rows) >= TITLE_OUTLIER_MINIMUM_ROWS
                and title_ranked[0][0] != category
                and _share(title_rows, title_ranked[0][0]) >= TITLE_OUTLIER_SHARE
            ):
                target = title_ranked[0][0]
                reason = REASON_TITLE_OUTLIER
                evidence = {
                    "title_counts": dict(title_ranked),
                    "title_rows": len(title_rows),
                }
        if target is None:
            continue
        if target == "16" and not _has_practice_marker(title):
            continue
        assignment = _heuristic_assignment(target, reason, evidence)
        for row in group:
            if row["category"] != target:
                assignments[row["external_key"]] = assignment
        report.append(
            {
                "plan_key": key[0],
                "plan_code": group[0]["plan_code"],
                "title": group[0]["subject_name"],
                "category_before": category,
                "category_after": target,
                "reason_code": reason,
                "decision_kind": DECISION_HEURISTIC,
                "changed_rows": sum(
                    1 for row in group if row["category"] != target
                ),
            }
        )
    return report


def _final_categories(rows: Sequence[Mapping[str, Any]], decisions: Mapping[str, Any]) -> dict[str, str]:
    return {
        row["external_key"]: (
            decisions[row["external_key"]]["category"]
            if row["external_key"] in decisions
            else row["category"]
        )
        for row in rows
    }


def _hours_by_category(
    rows: Sequence[Mapping[str, Any]], final: Mapping[str, str]
) -> dict[str, int]:
    hours: Counter[str] = Counter()
    for row in rows:
        if row["hours"] > 0:
            hours[final[row["external_key"]]] += row["hours"]
    return dict(sorted(hours.items()))


def _build_changes(
    rows: Sequence[Mapping[str, Any]], decisions: Mapping[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    changes = []
    for row in rows:
        decision = decisions.get(row["external_key"])
        if decision is None or decision["category"] == row["category"]:
            continue
        review_status = REVIEW_STATUS_BY_KIND[decision["kind"]]
        changes.append(
            {
                "subject_type": row["subject_type"],
                "subject_external_key": row["external_key"],
                "subject_name": row["subject_name"],
                "plan_key": row["plan_key"],
                "plan_code": row["plan_code"],
                "program_key": row["program_key"],
                "program_name": row["program_name"],
                "chair": row["chair"],
                "semester": row["semester"],
                "hours": row["hours"],
                "category_before": row["category"],
                "category_name_before": CATEGORY_NAMES[row["category"]],
                "category_after": decision["category"],
                "category_name_after": CATEGORY_NAMES[decision["category"]],
                "confidence_before": row["confidence"],
                "review_status_before": row["review_status"],
                "review_reasons_before": row["review_reasons"],
                "prior_run_key": row["run_key"],
                "reason_code": decision["reason_code"],
                "reason_steps": decision["steps"],
                "decision": {
                    "kind": decision["kind"],
                    "id": decision["decision_id"],
                    "rationale": decision["rationale"],
                    "sources": decision["sources"],
                    "scope": decision["scope"],
                },
                "review_status_after": review_status,
                "review_reasons_add": [
                    f"{REASON_PREFIX_BY_KIND[decision['kind']]}:{decision['decision_id']}"
                ],
                "evidence": decision["evidence"],
            }
        )
    return sorted(changes, key=lambda row: (row["plan_key"], row["subject_external_key"]))


def _decision_report(
    assignments: Mapping[str, Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Summarise every decision that produced or confirmed a row category."""

    row_by_key = {row["external_key"]: row for row in rows}
    grouped: dict[str, dict[str, Any]] = {}
    for key, assignment in assignments.items():
        entry = grouped.setdefault(
            assignment["decision_id"],
            {
                "id": assignment["decision_id"],
                "kind": assignment["kind"],
                "rationale": assignment["rationale"],
                "sources": assignment["sources"],
                "scope": assignment["scope"],
                "assigned_rows": 0,
                "changed_rows": 0,
                "plans": set(),
            },
        )
        entry["assigned_rows"] += 1
        entry["plans"].add(row_by_key[key]["plan_code"])
        if row_by_key[key]["category"] != assignment["category"]:
            entry["changed_rows"] += 1
    return [
        {
            **entry,
            "plans": sorted(entry["plans"]),
        }
        for entry in sorted(grouped.values(), key=lambda item: item["id"])
    ]


def _pair_conflicts(
    rows: Sequence[Mapping[str, Any]], final: Mapping[str, str]
) -> list[tuple[str, str]]:
    categories: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in rows:
        categories[_pair_key(row)].add(final[row["external_key"]])
    return sorted(key for key, values in categories.items() if len(values) > 1)


def _transitions(changes: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for change in changes:
        key = (change["category_before"], change["category_after"])
        bucket = grouped.setdefault(
            key,
            {"category_before": key[0], "category_after": key[1], "rows": 0, "hours": 0, "reason_codes": Counter()},
        )
        bucket["rows"] += 1
        bucket["hours"] += change["hours"]
        bucket["reason_codes"][change["reason_code"]] += 1
    return [
        {
            **bucket,
            "reason_codes": dict(sorted(bucket["reason_codes"].items())),
        }
        for _, bucket in sorted(grouped.items())
    ]


def _plan_hours_report(
    state: Mapping[str, Any],
    final: Mapping[str, str],
    changed_plans: set[str],
) -> dict[str, Any]:
    rows_by_plan: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in state["rows"]:
        rows_by_plan[row["plan_key"]].append(row)
    main_hours_by_plan: Counter[str] = Counter()
    for row in state["main_rows"]:
        main_hours_by_plan[row["plan_key"]] += row["hours"]

    affected = []
    for plan in state["plans"]:
        if plan["plan_key"] not in changed_plans:
            continue
        before: Counter[str] = Counter()
        after: Counter[str] = Counter()
        for row in rows_by_plan.get(plan["plan_key"], []):
            if row["hours"] <= 0:
                continue
            before[row["category"]] += row["hours"]
            after[final[row["external_key"]]] += row["hours"]
        affected.append(
            {
                "plan_key": plan["plan_key"],
                "plan_code": plan["plan_code"],
                "category_hours_before": dict(sorted(before.items())),
                "category_hours_after": dict(sorted(after.items())),
            }
        )

    mismatches = []
    for plan in state["plans"]:
        declared = plan["declared_total_hours"]
        parsed = main_hours_by_plan.get(plan["plan_key"], 0)
        if declared is None:
            continue
        declared_number = int(declared)
        if declared_number == parsed:
            continue
        delta = parsed - declared_number
        equal_rows = [
            row
            for row in state["main_rows"]
            if row["plan_key"] == plan["plan_key"] and row["hours"] == delta
        ]
        plan_main = [
            row for row in state["main_rows"] if row["plan_key"] == plan["plan_key"]
        ]
        parsed_credits = round(sum(row["credits"] for row in plan_main), 2)
        ratios = {
            round(row["hours"] / row["credits"], 4)
            for row in plan_main
            if row["credits"] > 0
        }
        hours_per_credit = ratios.pop() if len(ratios) == 1 else None
        declared_credits = (
            round(declared_number / hours_per_credit, 2) if hours_per_credit else None
        )
        mismatches.append(
            {
                "plan_key": plan["plan_key"],
                "plan_code": plan["plan_code"],
                "plan_status": plan["status"],
                "declared_total_hours": declared_number,
                "parsed_main_hours": parsed,
                "delta_hours": delta,
                "parsed_credits": parsed_credits,
                "hours_per_credit": hours_per_credit,
                "declared_credits_equivalent": declared_credits,
                "credits_delta": (
                    round(parsed_credits - declared_credits, 2)
                    if declared_credits is not None
                    else None
                ),
                "rows_with_hours_equal_to_delta": len(equal_rows),
                "primary_document_available": bool(plan["study_plan_url"])
                and plan["status"] == "parsed",
                "unavailable_reason": plan["unavailable_reason"],
                "rows_without_semester": sorted(
                    (
                        {
                            "subject_external_key": row["subject_external_key"],
                            "subject_name": row["subject_name"],
                            "hours": row["hours"],
                            "credits": row["credits"],
                        }
                        for row in state["unscheduled_rows"]
                        if row["plan_key"] == plan["plan_key"]
                    ),
                    key=lambda row: row["subject_external_key"],
                ),
                "anomaly_class": "plan_hours_mismatch",
                "action": (
                    "compare the declared header total and every elective row with the "
                    "primary curriculum document; hours were not rewritten"
                ),
            }
        )
    return {"affected_plans": affected, "mismatches": mismatches}


def _cross_plan_divergence(
    rows: Sequence[Mapping[str, Any]], final: Mapping[str, str]
) -> list[dict[str, Any]]:
    by_title: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        by_title[row["normalized_name"]].append(row)
    result = []
    for title in sorted(by_title):
        group = by_title[title]
        counts = Counter(final[row["external_key"]] for row in group)
        if len(counts) < 2:
            continue
        result.append(
            {
                "title": group[0]["subject_name"],
                "normalized_title": title,
                "rows": len(group),
                "categories": dict(sorted(counts.items(), key=lambda item: (-item[1], item[0]))),
                "plans": sorted({row["plan_code"] for row in group}),
                "anomaly_class": "cross_plan_title_divergence",
            }
        )
    return result


def _reviewed_examples(
    state: Mapping[str, Any],
    final: Mapping[str, str],
    decisions: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    result = []
    for example in REVIEWED_EXAMPLES:
        title = normalize_title(example["title"])
        rows = [
            row
            for row in state["rows"]
            if row["plan_code"] == example["plan_code"] and row["normalized_name"] == title
        ]
        categories_after = sorted({final[row["external_key"]] for row in rows})
        applied_decisions = sorted(
            {
                decisions[row["external_key"]]["decision_id"]
                for row in rows
                if row["external_key"] in decisions
            }
        )
        expected = example.get("expected_category")
        expected_decision = example.get("expected_decision")
        present = bool(rows)
        result.append(
            {
                "plan_code": example["plan_code"],
                "title": example["title"],
                "present": present,
                "rows": len(rows),
                "categories_before": sorted({row["category"] for row in rows}),
                "categories_after": categories_after,
                "single_category_after": len(categories_after) <= 1,
                "expected_category": expected,
                "categories_match_expected": not present
                or expected is None
                or categories_after == [expected],
                "expected_decision": expected_decision,
                "applied_decisions": applied_decisions,
                "decision_matches_expected": not present
                or expected_decision is None
                or expected_decision in applied_decisions,
                "changed_rows": sum(
                    1 for row in rows if final[row["external_key"]] != row["category"]
                ),
            }
        )
    return result


def _anomaly_summary(
    state: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    pairs_before: int,
    changed_rows: int,
    cross_plan: Sequence[Mapping[str, Any]],
    plan_hours: Mapping[str, Any],
) -> dict[str, Any]:
    run_keys = Counter(row["run_key"] for row in rows)
    models = Counter(row["model"] for row in rows)
    pre_review = sum(
        1
        for row in rows
        if row["review_status"] == "needs_review" or row["review_reasons"]
    )
    plan_status = Counter(plan["status"] for plan in state["plans"])
    return {
        "classes": ANOMALY_CLASSES,
        "counts": {
            "inside_plan_pairs_with_multiple_categories_before": pairs_before,
            "cross_plan_titles_with_multiple_categories": len(cross_plan),
            "plan_hours_mismatches": len(plan_hours["mismatches"]),
            "plans_not_confirmed_by_primary_document": sum(
                1 for plan in state["plans"] if plan["status"] != "parsed"
            ),
            "rows_changed_by_repair": changed_rows,
            "audited_rows_still_needs_review_before_repair": pre_review,
            "audited_rows_without_classification": state["scope"].get(
                "unclassified_audited_rows", 0
            ),
            "plans_by_status": dict(sorted(plan_status.items())),
        },
        "active_classification_runs": {
            "run_keys": dict(sorted(run_keys.items())),
            "models": dict(sorted(models.items())),
            "anomaly_class": "carried_classification_run"
            if any("carryover" in (key or "") for key in run_keys)
            else None,
        },
    }


def build_candidate(document: Mapping[str, Any]) -> dict[str, Any]:
    """Build the journal, the publication package and the verification report."""

    state = _read_snapshot(document)
    rows = state["rows"]
    decisions, pair_report, cross_report = _resolve_rows(rows)
    final = _final_categories(rows, decisions)
    changes = _build_changes(rows, decisions)
    decisions_applied = _decision_report(decisions, rows)
    conflicts_after = _pair_conflicts(rows, final)

    if any(not change["prior_run_key"] for change in changes):
        raise RepairError("a changed row has no prior classification run key")
    prior_run_keys = sorted({change["prior_run_key"] for change in changes})
    if len(prior_run_keys) > 1:
        raise RepairError(
            "the repaired rows do not come from exactly one prior classification run"
        )
    prior_run_key = prior_run_keys[0] if prior_run_keys else None

    hours_before = _hours_by_category(rows, {row["external_key"]: row["category"] for row in rows})
    hours_after = _hours_by_category(rows, final)
    changed_plans = {change["plan_key"] for change in changes}
    plan_hours = _plan_hours_report(state, final, changed_plans)
    cross_plan = _cross_plan_divergence(rows, final)

    journal = {
        "kind": JOURNAL_KIND,
        "schema_version": REPAIR_SCHEMA_VERSION,
        "rules_version": REPAIR_RULES_VERSION,
        "release": state["release"],
        "taxonomy": {"key": TAXONOMY_KEY, "version": TAXONOMY_VERSION},
        "scope": state["scope"],
        "thresholds": {
            "pair_majority_share": PAIR_MAJORITY_SHARE,
            "chair_plurality_share": CHAIR_PLURALITY_SHARE,
            "chair_plurality_minimum_rows": CHAIR_PLURALITY_MINIMUM_ROWS,
            "title_consensus_share": TITLE_CONSENSUS_SHARE,
            "title_consensus_minimum_rows": TITLE_CONSENSUS_MINIMUM_ROWS,
            "chair_consensus_share": CHAIR_CONSENSUS_SHARE,
            "chair_consensus_minimum_rows": CHAIR_CONSENSUS_MINIMUM_ROWS,
            "title_outlier_share": TITLE_OUTLIER_SHARE,
            "title_outlier_minimum_rows": TITLE_OUTLIER_MINIMUM_ROWS,
        },
        "reason_codes": REASON_COMMENT,
        "policies": {TAXONOMY_POLICY_16: POLICY_16_COMMENT},
        "decision_registry": [
            decision.document() for decision in CATEGORY_DECISIONS
        ],
        "decisions_applied": decisions_applied,
        "prior": {
            "run_key": prior_run_key,
            "rows": len(rows),
        },
        "pairs": pair_report,
        "cross_plan_passes": cross_report,
        "changes": changes,
        "hours": {
            "before": hours_before,
            "after": hours_after,
            "delta": dict(
                sorted(
                    {
                        code: hours_after.get(code, 0) - hours_before.get(code, 0)
                        for code in set(hours_before) | set(hours_after)
                    }.items()
                )
            ),
            "transitions": _transitions(changes),
        },
        "plans": plan_hours,
        "anomalies": _anomaly_summary(
            state, rows, len(pair_report), len(changes), cross_plan, plan_hours
        ),
        "cross_plan_title_divergence": cross_plan,
        "summary": {
            "rows_changed": len(changes),
            "plans_changed": len(changed_plans),
            "pairs_before": len(pair_report),
            "pairs_after": len(conflicts_after),
            "reason_counts": dict(
                sorted(Counter(change["reason_code"] for change in changes).items())
            ),
            "decision_counts": dict(
                sorted(
                    Counter(
                        change["decision"]["kind"] for change in changes
                    ).items()
                )
            ),
            "review_status_counts": dict(
                sorted(
                    Counter(
                        change["review_status_after"] for change in changes
                    ).items()
                )
            ),
        },
    }
    journal["decision_sha256"] = sha256_json(journal)

    repairs = [
        {
            "subject_type": change["subject_type"],
            "subject_external_key": change["subject_external_key"],
            "subject_name": change["subject_name"],
            "plan_key": change["plan_key"],
            "plan_code": change["plan_code"],
            "hours": change["hours"],
            "category_before": change["category_before"],
            "category_after": change["category_after"],
            "reason_code": change["reason_code"],
            "decision_kind": change["decision"]["kind"],
            "decision_id": change["decision"]["id"],
            "review_status_after": change["review_status_after"],
        }
        for change in changes
    ]
    package = {
        "kind": PACKAGE_KIND,
        "schema_version": REPAIR_SCHEMA_VERSION,
        "rules_version": REPAIR_RULES_VERSION,
        "release": state["release"],
        "taxonomy": {"key": TAXONOMY_KEY, "version": TAXONOMY_VERSION},
        "prior_run_key": prior_run_key,
        "journal_sha256": journal["decision_sha256"],
        "result_sha256": sha256_json(repairs),
        "expected_count": len(repairs),
        "repairs": repairs,
    }
    verification = _verify(
        state,
        rows,
        final,
        journal,
        _reviewed_examples(state, final, decisions),
    )
    return {"journal": journal, "package": package, "verification": verification}


def _verify(
    state: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    final: Mapping[str, str],
    journal: Mapping[str, Any],
    examples: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    failures: list[str] = []
    seen: set[str] = set()
    for change in journal["changes"]:
        key = change["subject_external_key"]
        if key in seen:
            failures.append(f"duplicate change key {key}")
        seen.add(key)
        if change["category_after"] not in CATEGORY_NAMES:
            failures.append(f"unknown repaired category for {key}")
        if change["category_before"] == change["category_after"]:
            failures.append(f"no-op change for {key}")
        expected_status = REVIEW_STATUS_BY_KIND.get(change["decision"]["kind"])
        if expected_status is None:
            failures.append(f"unknown decision kind for {key}")
        elif change["review_status_after"] != expected_status:
            failures.append(f"inconsistent review status for {key}")
        if (
            change["decision"]["kind"] != DECISION_SOURCE_CONFIRMED
            and change["review_status_after"] != "needs_review"
        ):
            failures.append(f"provisional decision for {key} would not be marked for review")
        if (
            change["decision"]["kind"] == DECISION_SOURCE_CONFIRMED
            and not change["decision"]["sources"]
        ):
            failures.append(f"source-confirmed decision for {key} has no source")

    pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in rows:
        pairs[_pair_key(row)].add(final[row["external_key"]])
    conflicts = sorted(key for key, categories in pairs.items() if len(categories) > 1)
    for key in conflicts[:20]:
        failures.append(f"plan+name pair still diverges: {key[0]} {key[1]}")

    hours_after = _hours_by_category(rows, final)
    if hours_after != journal["hours"]["after"]:
        failures.append("recomputed category hours differ from the journal")
    if any(not example["single_category_after"] for example in examples):
        failures.append("a reviewed example still has more than one category in its plan")
    for example in examples:
        if not example["categories_match_expected"]:
            failures.append(
                "reviewed example does not match the expected category: "
                f"{example['plan_code']} {example['title']}"
            )
        if not example["decision_matches_expected"]:
            failures.append(
                "reviewed example does not carry the expected decision: "
                f"{example['plan_code']} {example['title']}"
            )

    return {
        "passed": not failures,
        "failures": failures,
        "within_plan_conflicts_before": journal["summary"]["pairs_before"],
        "within_plan_conflicts_after": len(conflicts),
        "rows_changed": journal["summary"]["rows_changed"],
        "decision_sha256": journal["decision_sha256"],
        "decision_counts": journal["summary"]["decision_counts"],
        "review_status_counts": journal["summary"]["review_status_counts"],
        "decisions_applied": journal["decisions_applied"],
        "hours_before": journal["hours"]["before"],
        "hours_after": hours_after,
        "hours_delta": journal["hours"]["delta"],
        "reviewed_examples": list(examples),
        "cross_plan_title_divergence_count": len(journal["cross_plan_title_divergence"]),
        "scope": state["scope"],
    }


def build_rollback_candidate(
    document: Mapping[str, Any],
    journal: Mapping[str, Any],
    *,
    repair_run_key: str,
) -> dict[str, Any]:
    """Build the compensating package that restores the pre-repair categories.

    Classification facts and runs are append-only, so a rollback cannot delete
    the repair run.  It appends one more sparse run whose categories equal the
    original ones.
    """

    if journal.get("kind") != JOURNAL_KIND:
        raise RepairError("the supplied file is not a repair journal")
    if journal.get("decision_sha256") != sha256_json(
        {key: value for key, value in journal.items() if key != "decision_sha256"}
    ):
        raise RepairError("the repair journal digest does not match its contents")
    if not repair_run_key.startswith("classification-repair:"):
        raise RepairError("rollback requires the repair run key that is being undone")
    if not journal["changes"]:
        raise RepairError("the repair journal contains no changes to undo")

    state = _read_snapshot(document)
    repaired = {change["subject_external_key"]: change for change in journal["changes"]}
    rows_by_key = {row["external_key"]: row for row in state["rows"]}
    missing = sorted(set(repaired) - set(rows_by_key))
    if missing:
        raise RepairError(f"the snapshot no longer contains {len(missing)} repaired rows")
    for key, change in repaired.items():
        if rows_by_key[key]["category"] != change["category_before"]:
            raise RepairError(f"row {key} does not match the journal's pre-repair category")

    rollback_changes = []
    for change in journal["changes"]:
        rollback_changes.append(
            {
                **change,
                "category_before": change["category_after"],
                "category_name_before": change["category_name_after"],
                "category_after": change["category_before"],
                "category_name_after": change["category_name_before"],
                "prior_run_key": repair_run_key,
                "reason_code": DECISION_ROLLBACK,
                "reason_steps": [DECISION_ROLLBACK],
                "decision": {
                    "kind": DECISION_ROLLBACK,
                    "id": DECISION_ROLLBACK,
                    "rationale": (
                        "Компенсирующий прогон возвращает категории, записанные до "
                        "исправления; исходный repair-прогон не удаляется."
                    ),
                    "sources": [],
                    "scope": {"rule": "rollback"},
                },
                "review_status_after": REVIEW_STATUS_BY_KIND[DECISION_ROLLBACK],
                "review_reasons_add": [
                    f"{REASON_PREFIX_BY_KIND[DECISION_ROLLBACK]}:{DECISION_ROLLBACK}"
                ],
                "evidence": {
                    "rollback_of_journal_sha256": journal["decision_sha256"],
                    "restored_reason_code": change["reason_code"],
                },
            }
        )
    rollback_journal = {
        "kind": JOURNAL_KIND,
        "schema_version": REPAIR_SCHEMA_VERSION,
        "rules_version": REPAIR_RULES_VERSION,
        "release": state["release"],
        "taxonomy": journal["taxonomy"],
        "scope": state["scope"],
        "thresholds": journal["thresholds"],
        "reason_codes": {
            DECISION_ROLLBACK: "Restore the categories recorded before the repair."
        },
        "policies": journal.get("policies", {}),
        "decision_registry": journal.get("decision_registry", []),
        "decisions_applied": [
            {
                "id": DECISION_ROLLBACK,
                "kind": DECISION_ROLLBACK,
                "rationale": "Restore the pre-repair categories.",
                "sources": [],
                "scope": {"rule": "rollback"},
                "assigned_rows": len(rollback_changes),
                "changed_rows": len(rollback_changes),
                "plans": sorted({change["plan_code"] for change in rollback_changes}),
            }
        ],
        "prior": {"run_key": repair_run_key, "rows": len(state["rows"])},
        "changes": rollback_changes,
        "summary": {
            "rows_changed": len(rollback_changes),
            "rows_restored": len(rollback_changes),
            "rollback_of_journal_sha256": journal["decision_sha256"],
            "reason_counts": {DECISION_ROLLBACK: len(rollback_changes)},
            "decision_counts": {DECISION_ROLLBACK: len(rollback_changes)},
            "review_status_counts": {
                REVIEW_STATUS_BY_KIND[DECISION_ROLLBACK]: len(rollback_changes)
            },
        },
    }
    rollback_journal["decision_sha256"] = sha256_json(rollback_journal)
    repairs = [
        {
            "subject_type": change["subject_type"],
            "subject_external_key": change["subject_external_key"],
            "subject_name": change["subject_name"],
            "plan_key": change["plan_key"],
            "plan_code": change["plan_code"],
            "hours": change["hours"],
            "category_before": change["category_before"],
            "category_after": change["category_after"],
            "reason_code": DECISION_ROLLBACK,
            "decision_kind": DECISION_ROLLBACK,
            "decision_id": DECISION_ROLLBACK,
            "review_status_after": REVIEW_STATUS_BY_KIND[DECISION_ROLLBACK],
        }
        for change in rollback_changes
    ]
    package = {
        "kind": PACKAGE_KIND,
        "schema_version": REPAIR_SCHEMA_VERSION,
        "rules_version": REPAIR_RULES_VERSION,
        "release": state["release"],
        "taxonomy": journal["taxonomy"],
        "prior_run_key": repair_run_key,
        "journal_sha256": rollback_journal["decision_sha256"],
        "result_sha256": sha256_json(repairs),
        "expected_count": len(repairs),
        "repairs": repairs,
    }
    verification = {
        "passed": all(
            change["category_after"] == repaired[change["subject_external_key"]]["category_before"]
            for change in rollback_changes
        ),
        "restores_original_categories": True,
        "rows_restored": len(rollback_changes),
        "rollback_of_journal_sha256": journal["decision_sha256"],
        "target_repair_run_key": repair_run_key,
    }
    return {"journal": rollback_journal, "package": package, "verification": verification}


def write_candidate(candidate: Mapping[str, Any], output_dir: Path) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "journal": output_dir / JOURNAL_FILENAME,
        "package": output_dir / PACKAGE_FILENAME,
        "verification": output_dir / VERIFICATION_FILENAME,
    }
    for path in paths.values():
        if path.exists():
            raise RepairError(f"refusing to overwrite existing audit artifact {path.name}")
    for name, path in paths.items():
        path.write_text(
            json.dumps(candidate[name], ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return {name: str(path) for name, path in paths.items()}


def load_artifact(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RepairError(f"cannot read {path.name}") from error
    if not isinstance(document, dict):
        raise RepairError(f"{path.name} must contain a JSON object")
    return document


def _validate_package_pair(
    package: Mapping[str, Any], journal: Mapping[str, Any]
) -> str:
    if package.get("kind") != PACKAGE_KIND:
        raise RepairError("the package is not a subject-classification repair package")
    if journal.get("kind") != JOURNAL_KIND:
        raise RepairError("the journal is not a subject-classification repair journal")
    journal_digest = sha256_json(
        {key: value for key, value in journal.items() if key != "decision_sha256"}
    )
    if journal_digest != journal.get("decision_sha256"):
        raise RepairError("the journal digest does not match its contents")
    if journal_digest != package.get("journal_sha256"):
        raise RepairError("the package does not reference this journal")
    exports = {
        (
            change["subject_external_key"],
            change["category_before"],
            change["category_after"],
            change["decision"]["kind"],
            change["decision"]["id"],
            change["review_status_after"],
        )
        for change in journal["changes"]
    }
    if package.get("result_sha256") != sha256_json(package.get("repairs")):
        raise RepairError("the package result digest does not match its repairs")
    if package.get("expected_count") != len(package.get("repairs") or []):
        raise RepairError("the package expected count does not match its repairs")
    declared = {
        (
            repair["subject_external_key"],
            repair["category_before"],
            repair["category_after"],
            repair["decision_kind"],
            repair["decision_id"],
            repair["review_status_after"],
        )
        for repair in package.get("repairs") or []
    }
    if exports != declared:
        raise RepairError("the package repairs differ from the journal changes")
    return journal_digest


def _build_repairs(
    package: Mapping[str, Any], state: Mapping[str, Any]
) -> list[dict[str, Any]]:
    if not package.get("repairs"):
        raise RepairError("the package contains no repairs")
    release = state["release"]
    if release["release_key"] != package["release"]["release_key"]:
        raise RepairError("the package targets a different release than the active one")
    if release["source_bundle_sha256"] != package["release"]["source_bundle_sha256"]:
        raise RepairError("the active release bundle digest differs from the package")
    by_key = {
        (subject_type, row["external_key"]): row
        for subject_type, subjects in state["subjects"].items()
        for row in subjects
    }
    repairs = []
    for repair in package["repairs"]:
        identity = (repair["subject_type"], repair["subject_external_key"])
        stored = by_key.get(identity)
        if stored is None:
            raise RepairError(f"the active release has no row {identity[1]}")
        if stored["subject_name"] != repair["subject_name"]:
            raise RepairError(f"the active release title differs for {identity[1]}")
        if repair["category_before"] == repair["category_after"]:
            raise RepairError(f"repair for {identity[1]} does not change the category")
        if repair["category_after"] not in CATEGORY_NAMES:
            raise RepairError(f"repair for {identity[1]} uses an unknown category")
        decision_kind = repair["decision_kind"]
        if decision_kind not in DECISION_KINDS:
            raise RepairError(f"repair for {identity[1]} uses an unknown decision kind")
        expected_status = REVIEW_STATUS_BY_KIND[decision_kind]
        if repair["review_status_after"] != expected_status:
            raise RepairError(
                f"repair for {identity[1]} would publish an inconsistent review status"
            )
        repairs.append(
            {
                "subject_type": repair["subject_type"],
                "subject_id": stored["id"],
                "subject_external_key": repair["subject_external_key"],
                "category_before": repair["category_before"],
                "category_after": repair["category_after"],
                "reason_code": repair["reason_code"],
                "review_status": expected_status,
                "review_reasons_add": [
                    f"{REASON_PREFIX_BY_KIND[decision_kind]}:{repair['decision_id']}"
                ],
            }
        )
    return repairs


def apply_package(
    engine: Any,
    package: Mapping[str, Any],
    journal: Mapping[str, Any],
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Check the package against the active release and optionally publish it."""

    journal_digest = _validate_package_pair(package, journal)
    state = load_active_classification_subjects(engine)
    repairs = _build_repairs(package, state)
    release = state["release"]
    run_key = (
        f"classification-repair:{package['taxonomy']['key']}:"
        f"{package['taxonomy']['version']}:{package['result_sha256']}"
    )
    existing = load_classification_repair_run(
        engine, release_id=release["release_id"], run_key=run_key
    )
    if existing is not None:
        if existing["result_sha256"] != package["result_sha256"]:
            raise RepairError("repair run key conflicts with stored facts")
        current = inspect_classification_repair_base(
            engine,
            release_id=release["release_id"],
            taxonomy_key=package["taxonomy"]["key"],
            taxonomy_version=package["taxonomy"]["version"],
            prior_run_key=run_key,
            repairs=[
                {**repair, "category_before": repair["category_after"]}
                for repair in repairs
            ],
        )
        superseded = bool(current["drifted"])
        return {
            "status": "already_imported",
            "state": "already_applied_superseded" if superseded else "already_applied",
            "release_key": release["release_key"],
            "run_key": run_key,
            "classified_count": existing["classified_count"],
            "result_sha256": existing["result_sha256"],
            "journal_sha256": journal_digest,
            "still_effective_rows": current["matched_count"],
            "superseded_rows": len(current["drifted"]),
        }
    prior_check = inspect_classification_repair_base(
        engine,
        release_id=release["release_id"],
        taxonomy_key=package["taxonomy"]["key"],
        taxonomy_version=package["taxonomy"]["version"],
        prior_run_key=package["prior_run_key"],
        repairs=repairs,
    )
    if dry_run:
        return {
            "status": "dry_run",
            "release_key": release["release_key"],
            "planned_repairs": len(repairs),
            "journal_sha256": journal_digest,
            "base": prior_check,
        }
    if prior_check["drifted"]:
        raise RepairError(
            "the repair base drifted; run the dry run again and rebuild the package"
        )
    result = persist_classification_repair(
        engine,
        expected_release_id=release["release_id"],
        expected_source_digest=release["source_bundle_sha256"],
        prior_run_key=package["prior_run_key"],
        run_key=run_key,
        result_sha256=package["result_sha256"],
        run_template={
            "taxonomy_key": package["taxonomy"]["key"],
            "taxonomy_version": package["taxonomy"]["version"],
            "provider": REPAIR_PROVIDER,
            "requested_model": REPAIR_REQUESTED_MODEL,
            "resolved_model_version": REPAIR_RESOLVED_MODEL,
            "prompt_version": REPAIR_RULES_VERSION,
            "prompt_sha256": sha256_json(
                {
                    "rules_version": REPAIR_RULES_VERSION,
                    "thresholds": journal["thresholds"],
                    "reason_codes": journal["reason_codes"],
                    "policies": journal["policies"],
                    "decision_registry": journal["decision_registry"],
                }
            ),
            "usage": {
                "kind": PACKAGE_KIND,
                "journal_sha256": journal_digest,
                "rules_version": REPAIR_RULES_VERSION,
                "prior_run_key": package["prior_run_key"],
                "reason_counts": journal["summary"]["reason_counts"],
                "decision_counts": journal["summary"]["decision_counts"],
                "review_status_counts": journal["summary"]["review_status_counts"],
                "decision_registry_sha256": sha256_json(
                    journal["decision_registry"]
                ),
                "hours_delta": (journal.get("hours") or {}).get("delta", {}),
                "source_confirmed": (
                    "rows marked category_source_confirmed are reviewed decisions "
                    "backed by the sources recorded in the journal"
                ),
                "heuristic": (
                    "rows marked category_heuristic are provisional tie-breaks and "
                    "need review; they are not manual or source-confirmed choices"
                ),
                "carried_provenance": (
                    "confidence, probabilities, jev_answer and input_sha256 are copied "
                    "unchanged from the prior fact"
                ),
            },
        },
        repairs=repairs,
    )
    return {
        **result,
        "journal_sha256": journal_digest,
        "release_key": release["release_key"],
    }


def _assert_repair_target(settings: Any) -> None:
    """Allow publication only on the service database or the isolated test copy.

    The settings loader has already restricted ``ACADEMIC_DATA_ENV=test`` to
    ``localhost/academic_data_test``; this guard repeats the identity check so a
    test-mode process cannot publish anywhere else.  The active-release and
    bundle-digest checks still run inside the persistence transaction.
    """

    producer = settings.database_name == "academic_data_2026"
    isolated_test = (
        settings.environment == "test"
        and settings.database_name == "academic_data_test"
        and settings.database_host in {"localhost", "127.0.0.1"}
    )
    if not (producer or isolated_test):
        raise RepairError("refusing to repair outside academic_data_2026 or localhost academic_data_test")


def _create_engine() -> Any:
    from andromeda_db.connection import create_service_engine, verify_server_identity

    from andromeda_api.application.settings import load_settings

    settings = load_settings()
    _assert_repair_target(settings)
    engine = create_service_engine(settings)
    try:
        with engine.connect() as connection:
            verify_server_identity(connection, settings)
    except Exception:
        engine.dispose()
        raise
    return engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    build = commands.add_parser("build", help="build and verify a repair candidate")
    build.add_argument("--snapshot", type=Path, required=True)
    build.add_argument("--output-dir", type=Path, required=True)
    build.add_argument(
        "--write",
        action="store_true",
        help="write the journal, package and verification report (dry run by default)",
    )

    apply = commands.add_parser("apply", help="check or publish a repair package")
    apply.add_argument("--package", type=Path, required=True)
    apply.add_argument("--journal", type=Path, required=True)
    apply.add_argument(
        "--apply",
        action="store_true",
        help="actually append the repair run (dry run by default)",
    )

    rollback = commands.add_parser(
        "rollback", help="build the compensating package that restores prior categories"
    )
    rollback.add_argument("--snapshot", type=Path, required=True)
    rollback.add_argument("--journal", type=Path, required=True)
    rollback.add_argument("--repair-run-key", required=True)
    rollback.add_argument("--output-dir", type=Path, required=True)
    rollback.add_argument("--write", action="store_true")

    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "build":
            candidate = build_candidate(load_artifact(arguments.snapshot))
            if not candidate["verification"]["passed"]:
                print(
                    json.dumps(
                        {
                            "status": "verification_failed",
                            "candidate": candidate["verification"],
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                )
                return 2
            paths = (
                write_candidate(candidate, arguments.output_dir) if arguments.write else None
            )
            print(
                json.dumps(
                    {
                        "status": "written" if paths else "dry_run",
                        "paths": paths,
                        "candidate": candidate["verification"],
                        "package_sha256": candidate["package"]["result_sha256"],
                        "journal_sha256": candidate["journal"]["decision_sha256"],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 0
        if arguments.command == "rollback":
            candidate = build_rollback_candidate(
                load_artifact(arguments.snapshot),
                load_artifact(arguments.journal),
                repair_run_key=arguments.repair_run_key,
            )
            paths = (
                write_candidate(candidate, arguments.output_dir) if arguments.write else None
            )
            print(
                json.dumps(
                    {"status": "written" if paths else "dry_run", "paths": paths,
                     "verification": candidate["verification"]},
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 0
        engine = _create_engine()
        try:
            report = apply_package(
                engine,
                load_artifact(arguments.package),
                load_artifact(arguments.journal),
                dry_run=not arguments.apply,
            )
        finally:
            engine.dispose()
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, default=str))
        return 0
    except (RepairError, ClassificationPersistenceError, OSError) as error:
        print(f"classification repair failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
