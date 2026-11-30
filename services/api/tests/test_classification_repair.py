import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from andromeda_api.application.classification import repair
from andromeda_api.application.classification.repair import RepairError
from andromeda_api.application.classification.taxonomy import CATEGORY_NAMES
from andromeda_db.repositories.classification import (
    ClassificationPersistenceError,
    persist_classification_repair,
)

RELEASE_KEY = "bmstu-2026:" + "a" * 64 + ":bmstu-2026-bundle-v5"
SOURCE_DIGEST = "a" * 64
PRIOR_RUN = "classification:exact-input-carryover:20261026:prior"
RELEASE_ID = uuid4()
PRIOR_RUN_ID = uuid4()
SUBJECT_ID = uuid4()


def classification(category, confidence=0.9):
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
        "run_key": PRIOR_RUN,
        "review_status": "classified",
        "review_reasons": [],
    }


def plan(plan_key, code, item_count, total_hours=144, status="parsed"):
    return {
        "external_key": plan_key,
        "profile_code": code,
        "program_key": "program:bmstu:test",
        "profile_name_in_plan": code,
        "item_count": item_count,
        "total_academic_hours": total_hours,
        "status": status,
        "study_plan_url": None if status != "parsed" else "https://example.invalid/plan.pdf",
        "unavailable_reason": None if status == "parsed" else "PDF is unavailable",
        "semester_totals": [],
    }


def item(
    key,
    name,
    category,
    *,
    hours=72,
    semester=1,
    chair="ИУ1",
    ordinal=1,
    scope="core",
    credits="2.00",
    general_category=None,
    confidence=0.9,
):
    return {
        "external_key": key,
        "study_plan_key": key.rsplit(":", 1)[0],
        "ordinal": ordinal,
        "discipline_name": name,
        "semester": semester,
        "credits": credits,
        "hours": hours,
        "workload_scope": scope,
        "general_education_category": general_category,
        "chair_name": chair,
        "subject_classification": classification(category, confidence),
    }


def snapshot(plans, items):
    return {
        "release": RELEASE_KEY,
        "programs": [],
        "plans": plans,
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


def plan_key(code):
    return f"study_plan:program:bmstu:test:{code}:source:1-1"


def build_conflicting_snapshot():
    """One plan that serves the same name with 08 and 12, one clean plan."""

    first = plan_key("01.01.01-01")
    second = plan_key("01.01.01-02")
    plans = [plan(first, "01.01.01-01", 2), plan(second, "01.01.01-02", 1)]
    items = {
        first: [
            item(first + ":row:1", "Инженерная графика", "08", semester=1, ordinal=1),
            item(first + ":row:2", "Инженерная графика", "12", semester=2, ordinal=2),
        ],
        second: [item(second + ":row:1", "Физика", "02")],
    }
    return snapshot(plans, items)


def test_candidate_removes_every_within_plan_conflict():
    candidate = repair.build_candidate(build_conflicting_snapshot())
    verification = candidate["verification"]
    assert verification["passed"] is True
    assert verification["failures"] == []
    assert verification["within_plan_conflicts_before"] == 1
    assert verification["within_plan_conflicts_after"] == 0
    assert verification["rows_changed"] == 1
    assert candidate["journal"]["summary"]["pairs_after"] == 0


def test_second_build_returns_the_same_decision():
    first = repair.build_candidate(build_conflicting_snapshot())
    second = repair.build_candidate(build_conflicting_snapshot())
    assert first["journal"]["decision_sha256"] == second["journal"]["decision_sha256"]
    assert first["package"]["result_sha256"] == second["package"]["result_sha256"]
    assert first["journal"]["changes"] == second["journal"]["changes"]


def test_heuristic_changes_are_provisional_and_labelled():
    candidate = repair.build_candidate(build_conflicting_snapshot())
    change = candidate["journal"]["changes"][0]
    assert change["decision"]["kind"] == repair.DECISION_HEURISTIC
    assert change["review_status_after"] == "needs_review"
    assert change["review_reasons_add"] == [
        "category_heuristic:" + change["reason_code"]
    ]
    assert change["confidence_before"] == 0.9
    assert change["category_before"] != change["category_after"]


def test_source_confirmed_decision_wins_over_the_model_and_is_classified():
    key = plan_key("04.04.04-01")
    plans = [plan(key, "04.04.04-01", 2, total_hours=288)]
    items = {
        key: [
            item(
                key + ":row:1",
                "Теория механизмов и машин",
                "08",
                confidence=0.99,
                ordinal=1,
                chair="РК2",
            ),
            item(
                key + ":row:2",
                "Теория механизмов и машин",
                "08",
                confidence=0.98,
                ordinal=2,
                chair="РК2",
            ),
        ]
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    changes = candidate["journal"]["changes"]
    assert len(changes) == 2
    for change in changes:
        assert change["category_after"] == "09"
        assert change["decision"]["kind"] == repair.DECISION_SOURCE_CONFIRMED
        assert change["decision"]["id"] == "tmm-rk2-09"
        assert change["decision"]["sources"]
        assert change["review_status_after"] == "classified"
        assert change["review_reasons_add"] == ["category_source_confirmed:tmm-rk2-09"]
    applied = {entry["id"]: entry for entry in candidate["journal"]["decisions_applied"]}
    assert applied["tmm-rk2-09"]["assigned_rows"] == 2
    assert applied["tmm-rk2-09"]["changed_rows"] == 2
    assert applied["tmm-rk2-09"]["sources"]


def test_source_decision_scope_is_limited_to_its_chair():
    inside = plan_key("04.04.04-02")
    outside = plan_key("04.04.04-03")
    plans = [plan(inside, "04.04.04-02", 2), plan(outside, "04.04.04-03", 2)]
    items = {
        inside: [
            item(inside + ":row:1", "Инженерная и компьютерная графика", "12", chair="РК1", ordinal=1),
            item(inside + ":row:2", "Инженерная и компьютерная графика", "12", chair="РК1", ordinal=2),
        ],
        outside: [
            item(outside + ":row:1", "Инженерная и компьютерная графика", "12", chair="СМ9", ordinal=1),
            item(outside + ":row:2", "Инженерная и компьютерная графика", "12", chair="СМ9", ordinal=2),
        ],
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    changes = {change["subject_external_key"]: change for change in candidate["journal"]["changes"]}
    assert set(changes) == {inside + ":row:1", inside + ":row:2"}
    assert all(change["category_after"] == "08" for change in changes.values())
    assert all(
        change["decision"]["id"] == "engineering-computer-graphics-rk1-08"
        for change in changes.values()
    )


def test_category_16_is_reserved_for_practice_marked_subjects():
    subject_plan = plan_key("04.04.04-04")
    practice_plan = plan_key("04.04.04-05")
    plans = [plan(subject_plan, "04.04.04-04", 2), plan(practice_plan, "04.04.04-05", 2)]
    items = {
        subject_plan: [
            item(subject_plan + ":row:1", "Теория неразрушающих методов контроля", "16", confidence=0.9, ordinal=1),
            item(subject_plan + ":row:2", "Теория неразрушающих методов контроля", "11", confidence=0.3, ordinal=2),
        ],
        practice_plan: [
            item(practice_plan + ":row:1", "Учебная практика", "16", confidence=0.9, ordinal=1),
            item(practice_plan + ":row:2", "Учебная практика", "11", confidence=0.3, ordinal=2),
        ],
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    changes = {change["subject_external_key"]: change for change in candidate["journal"]["changes"]}
    subject_change = changes[subject_plan + ":row:1"]
    assert subject_change["category_after"] == "11"
    assert subject_change["decision"]["kind"] == repair.DECISION_POLICY
    assert subject_change["decision"]["id"] == repair.TAXONOMY_POLICY_16
    assert subject_change["review_status_after"] == "needs_review"
    assert subject_change["decision"]["sources"] == ["taxonomy:bmstu-subject-domain-16:v1#16"]
    assert practice_plan + ":row:1" not in changes  # practice may keep 16


def test_radio_equipment_testing_decision_is_source_confirmed_and_plan_scoped():
    confirmed = plan_key("11.05.01-05")
    other = plan_key("99.99.99-01")
    plans = [plan(confirmed, "11.05.01-05", 2), plan(other, "99.99.99-01", 2)]
    items = {
        confirmed: [
            item(
                confirmed + ":row:1",
                "Испытания радиоэлектронных систем",
                "11",
                chair="РЛ6",
                confidence=0.35,
                ordinal=1,
            ),
            item(
                confirmed + ":row:2",
                "Испытания радиоэлектронных систем",
                "16",
                chair="РЛ6",
                confidence=0.37,
                ordinal=2,
            ),
        ],
        other: [
            item(
                other + ":row:1",
                "Испытания радиоэлектронных систем",
                "11",
                chair="РЛ6",
                confidence=0.35,
                ordinal=1,
            ),
            item(
                other + ":row:2",
                "Испытания радиоэлектронных систем",
                "16",
                chair="РЛ6",
                confidence=0.37,
                ordinal=2,
            ),
        ],
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    changes = {change["subject_external_key"]: change for change in candidate["journal"]["changes"]}
    decision = changes[confirmed + ":row:2"]
    assert decision["category_after"] == "11"
    assert decision["decision"]["kind"] == repair.DECISION_SOURCE_CONFIRMED
    assert decision["decision"]["id"] == "radio-equipment-testing-rl6-110501-05-11"
    assert len(decision["decision"]["sources"]) == 3
    assert decision["review_status_after"] == "classified"
    outside = changes[other + ":row:2"]
    assert outside["category_after"] == "11"
    assert outside["decision"]["kind"] == repair.DECISION_POLICY
    assert outside["decision"]["id"] == repair.TAXONOMY_POLICY_16
    assert outside["review_status_after"] == "needs_review"


def test_hours_and_transitions_are_recalculated():
    candidate = repair.build_candidate(build_conflicting_snapshot())
    journal = candidate["journal"]
    change = journal["changes"][0]
    before = journal["hours"]["before"]
    after = journal["hours"]["after"]
    assert after[change["category_after"]] == before[change["category_after"]] + change["hours"]
    assert before[change["category_before"]] == (
        after.get(change["category_before"], 0) + change["hours"]
    )
    assert journal["hours"]["transitions"] == [
        {
            "category_before": change["category_before"],
            "category_after": change["category_after"],
            "rows": 1,
            "hours": change["hours"],
            "reason_codes": {change["reason_code"]: 1},
        }
    ]
    assert journal["plans"]["affected_plans"][0]["category_hours_after"] != (
        journal["plans"]["affected_plans"][0]["category_hours_before"]
    )


def test_out_of_scope_rows_do_not_create_changes():
    key = plan_key("01.01.01-03")
    plans = [plan(key, "01.01.01-03", 3)]
    items = {
        key: [
            item(key + ":row:1", "Инженерная графика", "08"),
            item(key + ":row:2", "Инженерная графика", "12", scope="optional"),
            item(
                key + ":row:3",
                "Физическая культура и спорт",
                "12",
                general_category="physical_education",
                credits="0",
                hours=0,
            ),
        ]
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    assert candidate["journal"]["changes"] == []
    assert candidate["journal"]["scope"]["excluded_workload_scope"] == 1
    assert candidate["journal"]["scope"]["excluded_physical_zero_credit"] == 1


def test_generic_name_is_not_unified_across_plans_by_text():
    first = plan_key("01.01.01-04")
    second = plan_key("01.01.01-05")
    plans = [plan(first, "01.01.01-04", 1), plan(second, "01.01.01-05", 1)]
    items = {
        first: [item(first + ":row:1", "Введение в специальность", "03", chair="ИУ1")],
        second: [item(second + ":row:1", "Введение в специальность", "13", chair="ИБМ1")],
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    assert candidate["journal"]["changes"] == []
    assert candidate["verification"]["passed"] is True
    assert candidate["verification"]["cross_plan_title_divergence_count"] == 1


def test_within_plan_majority_wins():
    key = plan_key("01.01.01-06")
    plans = [plan(key, "01.01.01-06", 3, total_hours=216)]
    items = {
        key: [
            item(key + ":row:1", "Теоретическая механика", "09", ordinal=1),
            item(key + ":row:2", "Теоретическая механика", "09", ordinal=2),
            item(key + ":row:3", "Теоретическая механика", "02", ordinal=3, confidence=0.99),
        ]
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    change = candidate["journal"]["changes"][0]
    assert change["category_after"] == "09"
    assert change["reason_code"] == "within_plan_majority"
    assert change["evidence"]["pair_counts"] == {"09": 2, "02": 1}


def test_same_chair_plurality_breaks_a_tied_pair():
    conflicted = plan_key("01.01.01-07")
    chair_a = plan_key("01.01.01-08")
    chair_b = plan_key("01.01.01-09")
    chair_c = plan_key("01.01.01-10")
    plans = [
        plan(conflicted, "01.01.01-07", 2),
        plan(chair_a, "01.01.01-08", 1),
        plan(chair_b, "01.01.01-09", 1),
        plan(chair_c, "01.01.01-10", 1),
    ]
    items = {
        conflicted: [
            item(conflicted + ":row:1", "Инженерная графика", "08", chair="РК1"),
            item(conflicted + ":row:2", "Инженерная графика", "12", chair="РК1", semester=2),
        ],
        chair_a: [item(chair_a + ":row:1", "Инженерная графика", "08", chair="РК1")],
        chair_b: [item(chair_b + ":row:1", "Инженерная графика", "08", chair="РК1")],
        chair_c: [item(chair_c + ":row:1", "Инженерная графика", "08", chair="РК1")],
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    change = candidate["journal"]["changes"][0]
    assert change["category_after"] == "08"
    assert change["reason_code"] == "same_title_same_chair_plurality"
    assert change["evidence"]["chair_counts"] == {"08": 4, "12": 1}


def test_low_evidence_tie_break_uses_the_strongest_model_row():
    key = plan_key("01.01.01-11")
    plans = [plan(key, "01.01.01-11", 2)]
    items = {
        key: [
            item(key + ":row:1", "Лопаточные машины", "11", confidence=0.4, hours=180),
            item(key + ":row:2", "Лопаточные машины", "09", confidence=0.55, hours=108),
        ]
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    change = candidate["journal"]["changes"][0]
    assert change["category_after"] == "09"
    assert change["reason_code"] == "model_strongest_row"
    assert change["evidence"]["strongest_row"]["confidence"] == 0.55


def test_solitary_outlier_is_aligned_with_the_release_consensus():
    plans = []
    items = {}
    for index in range(19):
        code = f"02.02.02-{index:02d}"
        key = plan_key(code)
        plans.append(plan(key, code, 1))
        items[key] = [item(key + ":row:1", "Учебно-технологический практикум", "16")]
    outlier_plan = plan_key("02.02.02-99")
    plans.append(plan(outlier_plan, "02.02.02-99", 1))
    items[outlier_plan] = [
        item(outlier_plan + ":row:1", "Учебно-технологический практикум", "03", chair="ИУ2")
    ]
    candidate = repair.build_candidate(snapshot(plans, items))
    change = candidate["journal"]["changes"][0]
    assert change["category_after"] == "16"
    assert change["reason_code"] == "cross_plan_dominant_title_outlier"


def test_plan_hours_mismatch_is_classified_without_rewriting_hours():
    key = plan_key("03.03.03-01")
    plans = [plan(key, "03.03.03-01", 3, total_hours=8640, status="unverified")]
    items = {
        key: [
            item(key + ":row:1", "Физика", "02", hours=72, ordinal=1),
            item(key + ":row:2", "Химия", "02", hours=72, ordinal=2),
            item(
                key + ":row:3",
                "Элективный курс по физической культуре",
                "02",
                hours=340,
                ordinal=3,
                semester=None,
                credits="0",
                general_category="physical_education",
            ),
        ]
    }
    candidate = repair.build_candidate(snapshot(plans, items))
    journal = candidate["journal"]
    assert journal["changes"] == []
    mismatch = journal["plans"]["mismatches"][0]
    assert mismatch["declared_total_hours"] == 8640
    assert mismatch["parsed_main_hours"] == 144
    assert mismatch["delta_hours"] == -8496
    assert mismatch["parsed_credits"] == 4.0
    assert mismatch["hours_per_credit"] == 36.0
    assert mismatch["declared_credits_equivalent"] == 240.0
    assert mismatch["credits_delta"] == -236.0
    assert mismatch["plan_status"] == "unverified"
    assert mismatch["primary_document_available"] is False
    assert mismatch["anomaly_class"] == "plan_hours_mismatch"
    assert mismatch["rows_without_semester"] == [
        {
            "subject_external_key": key + ":row:3",
            "subject_name": "Элективный курс по физической культуре",
            "hours": 340,
            "credits": 0.0,
        }
    ]
    assert journal["anomalies"]["counts"]["plan_hours_mismatches"] == 1
    assert journal["hours"]["before"] == {"02": 144}
    assert journal["hours"]["after"] == journal["hours"]["before"]


def test_duplicate_subject_keys_are_rejected():
    key = plan_key("01.01.01-12")
    plans = [plan(key, "01.01.01-12", 2)]
    duplicate = item(key + ":row:1", "Физика", "02")
    items = {key: [duplicate, dict(duplicate)]}
    with pytest.raises(RepairError, match="duplicate subject external key"):
        repair.build_candidate(snapshot(plans, items))


def test_item_count_mismatch_is_rejected():
    key = plan_key("01.01.01-13")
    plans = [plan(key, "01.01.01-13", 2)]
    items = {key: [item(key + ":row:1", "Физика", "02")]}
    with pytest.raises(RepairError, match="declares 2 rows"):
        repair.build_candidate(snapshot(plans, items))


def test_unknown_category_is_rejected():
    key = plan_key("01.01.01-14")
    plans = [plan(key, "01.01.01-14", 1)]
    broken = item(key + ":row:1", "Физика", "02")
    broken["subject_classification"]["category_code"] = "17"
    items = {key: [broken]}
    with pytest.raises(RepairError, match="unknown category"):
        repair.build_candidate(snapshot(plans, items))


def test_incomplete_probabilities_are_rejected():
    key = plan_key("01.01.01-15")
    plans = [plan(key, "01.01.01-15", 1)]
    broken = item(key + ":row:1", "Физика", "02")
    broken["subject_classification"]["probabilities"].pop("16")
    items = {key: [broken]}
    with pytest.raises(RepairError, match="all 16 probabilities"):
        repair.build_candidate(snapshot(plans, items))


def test_package_and_journal_digests_protect_the_publication_input():
    candidate = repair.build_candidate(build_conflicting_snapshot())
    assert repair._validate_package_pair(candidate["package"], candidate["journal"])
    tampered = json.loads(json.dumps(candidate["journal"]))
    tampered["changes"][0]["category_after"] = "16"
    with pytest.raises(RepairError, match="journal digest"):
        repair._validate_package_pair(candidate["package"], tampered)
    stolen = json.loads(json.dumps(candidate["package"]))
    stolen["repairs"][0]["category_after"] = "16"
    with pytest.raises(RepairError, match="result digest"):
        repair._validate_package_pair(stolen, candidate["journal"])


def test_rollback_candidate_restores_the_prior_categories():
    document = build_conflicting_snapshot()
    candidate = repair.build_candidate(document)
    rollback_run_key = "classification-repair:bmstu-subject-domain-16:v1:rollback"
    rollback = repair.build_rollback_candidate(
        document, candidate["journal"], repair_run_key=rollback_run_key
    )
    assert rollback["verification"]["passed"] is True
    assert rollback["verification"]["rows_restored"] == 1
    original = candidate["journal"]["changes"][0]
    reversed_change = rollback["journal"]["changes"][0]
    assert reversed_change["category_before"] == original["category_after"]
    assert reversed_change["category_after"] == original["category_before"]
    assert reversed_change["reason_code"] == "rollback"
    assert rollback["package"]["prior_run_key"] == rollback_run_key


def test_write_refuses_to_overwrite_an_existing_artifact(tmp_path):
    candidate = repair.build_candidate(build_conflicting_snapshot())
    repair.write_candidate(candidate, tmp_path)
    with pytest.raises(RepairError, match="refusing to overwrite"):
        repair.write_candidate(candidate, tmp_path)


class _Target:
    def __init__(self, database_name, environment, database_host):
        self.database_name = database_name
        self.environment = environment
        self.database_host = database_host


def test_repair_target_guard_allows_the_service_and_isolated_test_databases():
    repair._assert_repair_target(_Target("academic_data_2026", "production", "db.internal"))
    repair._assert_repair_target(_Target("academic_data_2026", "development", "localhost"))
    repair._assert_repair_target(_Target("academic_data_test", "test", "localhost"))
    repair._assert_repair_target(_Target("academic_data_test", "test", "127.0.0.1"))


def test_repair_target_guard_rejects_other_databases_and_remote_test_hosts():
    for database_name, environment, host in (
        ("academic_data_test", "production", "localhost"),
        ("academic_data_test", "test", "10.0.0.5"),
        ("academic_data_test", "development", "localhost"),
        ("andromeda_core", "test", "localhost"),
    ):
        with pytest.raises(RepairError, match="refusing to repair"):
            repair._assert_repair_target(_Target(database_name, environment, host))


class FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def mappings(self):
        return self

    def one_or_none(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class FakeConnection:
    def __init__(self, script, log):
        self._script = list(script)
        self.log = log

    def execute(self, statement, parameters=None):
        if getattr(statement, "is_insert", False):
            if parameters is None:
                self.log.append(("insert", statement.compile().params))
            else:
                self.log.append(("executemany", list(parameters)))
            return FakeResult([])
        if not self._script:
            raise AssertionError("unexpected select")
        return FakeResult(self._script.pop(0))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeEngine:
    def __init__(self, script):
        self.script = script
        self.log = []

    def begin(self):
        return FakeConnection(self.script, self.log)

    def connect(self):
        return FakeConnection(self.script, self.log)


def fact(category, *, run_key=PRIOR_RUN, subject_id=SUBJECT_ID):
    return {
        "subject_id": subject_id,
        "category_code": category,
        "input_sha256": "b" * 64,
        "confidence": Decimal("0.51"),
        "probabilities": {code: 0.0 for code in CATEGORY_NAMES} | {category: 1.0},
        "jev_answer": {"type": "choice", "choice": category, "confidence": 0.51},
        "review_reasons": ["jev_confidence_below_0.70"],
        "review_status": "needs_review",
        "run_key": run_key,
    }


def repair_item(category_before="12", category_after="08"):
    return {
        "subject_type": "curriculum_item",
        "subject_id": SUBJECT_ID,
        "subject_external_key": "curriculum_item:fixture:row:1",
        "category_before": category_before,
        "category_after": category_after,
        "reason_code": "within_plan_majority",
        "review_status": "needs_review",
        "review_reasons_add": ["manual_category_correction:within_plan_majority"],
    }


def run_template():
    return {
        "taxonomy_key": "bmstu-subject-domain-16",
        "taxonomy_version": "v1",
        "provider": "andromeda-manual-review",
        "requested_model": "manual-review",
        "resolved_model_version": "manual-review-v1",
        "prompt_version": "subject-classification-repair-rules-v1",
        "prompt_sha256": "c" * 64,
        "usage": {"kind": "subject-classification-repair-package"},
    }


def release_row():
    return {"id": RELEASE_ID, "source_bundle_sha256": SOURCE_DIGEST, "release_key": RELEASE_KEY}


def test_persist_repair_carries_prior_provenance_unchanged():
    engine = FakeEngine(
        [
            [release_row()],
            [],
            [{"id": PRIOR_RUN_ID, "result_sha256": "d" * 64}],
            [fact("12")],
        ]
    )
    result = persist_classification_repair(
        engine,
        expected_release_id=RELEASE_ID,
        expected_source_digest=SOURCE_DIGEST,
        prior_run_key=PRIOR_RUN,
        run_key="classification-repair:bmstu-subject-domain-16:v1:" + "e" * 64,
        result_sha256="e" * 64,
        run_template=run_template(),
        repairs=[repair_item()],
    )
    assert result["status"] == "imported"
    assert result["prior_result_sha256"] == "d" * 64
    assert result["reason_counts"] == {"within_plan_majority": 1}

    runs = [entry for entry in engine.log if entry[0] == "insert"]
    rows = [entry for entry in engine.log if entry[0] == "executemany"]
    assert len(runs) == 1 and len(rows) == 1
    run_row = runs[0][1]
    assert run_row["provider"] == "andromeda-manual-review"
    assert run_row["resolved_model_version"] == "manual-review-v1"
    assert run_row["expected_count"] == run_row["classified_count"] == 1
    assert run_row["source_input_sha256"] == hashlib.sha256(("b" * 64).encode()).hexdigest()

    stored = rows[0][1][0]
    assert stored["category_code"] == "08"
    assert stored["confidence"] == Decimal("0.51")
    assert stored["probabilities"] == fact("12")["probabilities"]
    assert stored["jev_answer"] == fact("12")["jev_answer"]
    assert stored["input_sha256"] == "b" * 64
    assert stored["review_status"] == "needs_review"
    assert stored["review_reasons"] == [
        "jev_confidence_below_0.70",
        "manual_category_correction:within_plan_majority",
    ]


def test_persist_repair_rejects_a_superseded_prior_run():
    engine = FakeEngine(
        [
            [release_row()],
            [],
            [{"id": PRIOR_RUN_ID, "result_sha256": "d" * 64}],
            [fact("12", run_key="classification:newer")],
        ]
    )
    with pytest.raises(ClassificationPersistenceError, match="base drifted"):
        persist_classification_repair(
            engine,
            expected_release_id=RELEASE_ID,
            expected_source_digest=SOURCE_DIGEST,
            prior_run_key=PRIOR_RUN,
            run_key="classification-repair:bmstu-subject-domain-16:v1:" + "e" * 64,
            result_sha256="e" * 64,
            run_template=run_template(),
            repairs=[repair_item()],
        )
    assert not [entry for entry in engine.log if entry[0] in {"insert", "executemany"}]


def test_persist_repair_rejects_a_changed_category():
    engine = FakeEngine(
        [
            [release_row()],
            [],
            [{"id": PRIOR_RUN_ID, "result_sha256": "d" * 64}],
            [fact("09")],
        ]
    )
    with pytest.raises(ClassificationPersistenceError, match="category_changed_since_audit"):
        persist_classification_repair(
            engine,
            expected_release_id=RELEASE_ID,
            expected_source_digest=SOURCE_DIGEST,
            prior_run_key=PRIOR_RUN,
            run_key="classification-repair:bmstu-subject-domain-16:v1:" + "e" * 64,
            result_sha256="e" * 64,
            run_template=run_template(),
            repairs=[repair_item()],
        )


def test_persist_repair_rejects_another_active_release():
    engine = FakeEngine([[{"id": uuid4(), "source_bundle_sha256": SOURCE_DIGEST, "release_key": "x"}]])
    with pytest.raises(ClassificationPersistenceError, match="active release changed"):
        persist_classification_repair(
            engine,
            expected_release_id=RELEASE_ID,
            expected_source_digest=SOURCE_DIGEST,
            prior_run_key=PRIOR_RUN,
            run_key="classification-repair:bmstu-subject-domain-16:v1:" + "e" * 64,
            result_sha256="e" * 64,
            run_template=run_template(),
            repairs=[repair_item()],
        )


def test_persist_repair_is_idempotent_for_the_same_result():
    engine = FakeEngine([[release_row()], [{"result_sha256": "e" * 64, "classified_count": 1}]])
    result = persist_classification_repair(
        engine,
        expected_release_id=RELEASE_ID,
        expected_source_digest=SOURCE_DIGEST,
        prior_run_key=PRIOR_RUN,
        run_key="classification-repair:bmstu-subject-domain-16:v1:" + "e" * 64,
        result_sha256="e" * 64,
        run_template=run_template(),
        repairs=[repair_item()],
    )
    assert result["status"] == "already_imported"
    assert not [entry for entry in engine.log if entry[0] in {"insert", "executemany"}]


def test_apply_dry_run_does_not_publish(monkeypatch):
    candidate = repair.build_candidate(build_conflicting_snapshot())
    calls = {"persist": 0}

    def fake_persist(*args, **kwargs):
        calls["persist"] += 1
        return {}

    monkeypatch.setattr(
        repair,
        "load_active_classification_subjects",
        lambda engine: {
            "release": {
                "release_id": RELEASE_ID,
                "release_key": RELEASE_KEY,
                "source_bundle_sha256": SOURCE_DIGEST,
            },
            "subjects": {
                "catalog_course": [],
                "curriculum_item": [
                    {
                        "id": SUBJECT_ID,
                        "external_key": candidate["package"]["repairs"][0][
                            "subject_external_key"
                        ],
                        "subject_name": candidate["package"]["repairs"][0]["subject_name"],
                    }
                ],
            },
        },
    )
    monkeypatch.setattr(
        repair,
        "inspect_classification_repair_base",
        lambda *args, **kwargs: {"checked_count": 1, "matched_count": 1, "drifted": []},
    )
    monkeypatch.setattr(repair, "load_classification_repair_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(repair, "persist_classification_repair", fake_persist)
    report = repair.apply_package(
        object(), candidate["package"], candidate["journal"], dry_run=True
    )
    assert report["status"] == "dry_run"
    assert report["planned_repairs"] == 1
    assert calls["persist"] == 0


def test_apply_rejects_a_title_that_changed_on_the_active_release(monkeypatch):
    candidate = repair.build_candidate(build_conflicting_snapshot())
    monkeypatch.setattr(
        repair,
        "load_active_classification_subjects",
        lambda engine: {
            "release": {
                "release_id": RELEASE_ID,
                "release_key": RELEASE_KEY,
                "source_bundle_sha256": SOURCE_DIGEST,
            },
            "subjects": {
                "catalog_course": [],
                "curriculum_item": [
                    {
                        "id": SUBJECT_ID,
                        "external_key": candidate["package"]["repairs"][0][
                            "subject_external_key"
                        ],
                        "subject_name": "Другое название",
                    }
                ],
            },
        },
    )
    with pytest.raises(RepairError, match="title differs"):
        repair.apply_package(
            object(), candidate["package"], candidate["journal"], dry_run=True
        )


LIVE_SNAPSHOT = Path(
    os.environ.get(
        "ANDROMEDA_CLASSIFICATION_SNAPSHOT",
        Path(os.environ.get("TEMP", "/tmp")) / "andromeda-live-classification-data.json",
    )
)


@pytest.mark.skipif(
    not LIVE_SNAPSHOT.exists(),
    reason="the read-only public classification snapshot is not present",
)
def test_live_snapshot_candidate_has_no_within_plan_conflicts():
    candidate = repair.build_candidate(repair.load_artifact(LIVE_SNAPSHOT))
    verification = candidate["verification"]
    assert verification["passed"] is True
    assert verification["within_plan_conflicts_after"] == 0
    assert verification["within_plan_conflicts_before"] > 0
    assert all(example["single_category_after"] for example in verification["reviewed_examples"])
    # A second run over the same snapshot must reproduce the same decision.
    again = repair.build_candidate(repair.load_artifact(LIVE_SNAPSHOT))
    assert again["journal"]["decision_sha256"] == verification["decision_sha256"]
    assert again["journal"]["changes"] == candidate["journal"]["changes"]
