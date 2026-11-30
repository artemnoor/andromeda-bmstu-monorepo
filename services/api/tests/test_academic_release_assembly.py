import json
from pathlib import Path
from uuid import UUID

import pytest
from andromeda_api.application.operations import academic_release as release
from andromeda_db.repositories.release_publication import (
    ReleasePublicationError,
    VerifiedClassificationBatch,
    _validate_verified_classifications,
)


def _write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


def _minimal_bundle(root: Path) -> Path:
    plan = "study_plan:program:bmstu:01.03.01:ИУ5:01.03.01-01:source:1-1"
    program = "program:bmstu:01.03.01:ИУ5:01.03.01-01:source:1-1"
    _write_jsonl(
        root / "data" / "universities.jsonl",
        [{"external_key": "university:bmstu", "code": "bmstu", "name": "МГТУ"}],
    )
    _write_jsonl(
        root / "data" / "directions.jsonl",
        [
            {
                "external_key": "direction:01.03.01",
                "code": "01.03.01",
                "name": "Информатика",
                "university_key": "university:bmstu",
            }
        ],
    )
    _write_jsonl(
        root / "data" / "departments.jsonl",
        [{"external_key": "department:ИУ5", "code": "ИУ5", "name": "ИУ5", "university_key": "university:bmstu"}],
    )
    _write_jsonl(
        root / "data" / "educational_programs.jsonl",
        [
            {
                "external_key": program,
                "code": "01.03.01-01",
                "name": "Программа",
                "direction_key": "direction:01.03.01",
                "department_key": "department:ИУ5",
            }
        ],
    )
    _write_jsonl(root / "data" / "courses.jsonl", [])
    _write_jsonl(
        root / "data" / "curriculum_items.jsonl",
        [
            {
                "external_key": f"curriculum_item:{plan}:row:1",
                "curriculum_key": plan,
                "discipline": "Математический анализ",
                "chair": "ФН1",
                "semester": 1,
                "hours": 108,
                "credits": 3,
            },
            {
                "external_key": f"curriculum_item:{plan}:row:2",
                "curriculum_key": plan,
                "discipline": "Новый профессиональный курс",
                "chair": "ИУ5",
                "semester": 2,
                "hours": 72,
                "credits": 2,
            },
            {
                "external_key": f"curriculum_item:{plan}:row:3",
                "curriculum_key": plan,
                "discipline": "Дисциплина по выбору №1",
                "chair": None,
                "semester": 3,
                "hours": 72,
                "credits": 2,
                "source_row": {"is_choice_group": True, "workload_scope": "core"},
            },
        ],
    )
    return root


def _subjects(root: Path):
    return release._bundle_subjects(root)[0]


def test_title_normalization_and_stable_key_are_document_scoped():
    assert release._normalize_title("  Детали машин. Курсовой проект ") == "детали машин курсовой проект"
    row = {"semester": 1, "source_page": 2, "printed_row_no": 3, "parsed_position": 4, "discipline": "Иностранный язык"}
    left = release._stable_item_key(plan_key="plan", document_sha256="a" * 64, row=row)
    right = release._stable_item_key(plan_key="plan", document_sha256="b" * 64, row=row)
    assert left != right
    assert ":sem:1:" in left and ":page:2:" in left and ":row:3:" in left


def test_audit_candidate_enforces_core_and_semester_totals():
    candidate = {
        "profile_code": "09.03.03/01",
        "rows": [
            {"workload_scope": "core", "semester": 1, "hours": 8640, "credits": 240, "external_key": "a"}
        ],
        "semester_totals": [{"semester": 1, "hours": 8640}],
    }
    report = release._audit_candidate(candidate)
    assert report["core_hours"] == 8640 and report["core_credits"] == 240
    candidate["semester_totals"] = [{"semester": 1, "hours": 1000}]
    with pytest.raises(release.AcademicReleaseError):
        release._audit_candidate(candidate)


def test_corrections_are_exact_title_and_chair_only():
    subject = release._Subject(
        subject_type="curriculum_item",
        external_key="key",
        subject_name="Начертательная геометрия",
        input_sha256="0" * 64,
        plan_key=None,
        title=release._normalize_title("Начертательная геометрия"),
        chair=release._normalize_chair("РК1"),
    )
    assert release._correction_for(subject)["category_code"] == "08"
    other = release._Subject(
        subject_type="curriculum_item",
        external_key="key2",
        subject_name="Начертательная геометрия",
        input_sha256="0" * 64,
        plan_key=None,
        title=release._normalize_title("Начертательная геометрия"),
        chair=release._normalize_chair("ФН1"),
    )
    assert release._correction_for(other) is None


def test_classification_batch_keeps_review2_as_separate_provenance(tmp_path):
    root = _minimal_bundle(tmp_path / "bundle")
    plan = "study_plan:program:bmstu:01.03.01:ИУ5:01.03.01-01:source:1-1"
    subjects = {subject.external_key: subject for subject in _subjects(root)}
    repaired_key = f"curriculum_item:{plan}:row:1"
    new_key = f"curriculum_item:{plan}:row:2"
    general_key = f"curriculum_item:{plan}:row:3"
    assert repaired_key in subjects

    facts = [
        {
            "subject_type": "curriculum_item",
            "subject_external_key": repaired_key,
            "subject_name": subjects[repaired_key].subject_name,
            "plan_key": plan,
            "chair": "ФН1",
            "category_code": "01",
            "input_sha256": subjects[repaired_key].input_sha256,
            "confidence": 0.6,
            "probabilities": {"01": 0.6},
            "jev_answer": {"choice": "01"},
            "review_reasons": ["candidate_repaired"],
            "review_status": "classified",
        }
    ]
    facts_path = tmp_path / "facts.jsonl"
    _write_jsonl(facts_path, facts)
    package = {
        "schema_version": 1,
        "rules_version": "subject-classification-repair-rules-v2",
        "taxonomy": {"key": "bmstu-subject-domain-16", "version": "v1"},
        "expected_count": 1,
        "result_sha256": "a" * 64,
        "journal_sha256": "b" * 64,
        "repairs": [
            {
                "subject_type": "curriculum_item",
                "subject_external_key": repaired_key,
                "category_after": "01",
                "review_status_after": "classified",
                "review_reasons_add": ["candidate_repaired"],
            }
        ],
    }
    package_path = tmp_path / "review2.json"
    package_path.write_text(json.dumps(package), encoding="utf-8")

    batch = release.build_classification_batch(
        bundle_dir=root,
        source_facts_path=facts_path,
        review2_package_path=package_path,
        output_path=tmp_path / "batch.json",
    )
    assert batch["complete"] is True
    assert batch["decisions"]["review2_repaired"] == 1
    assert batch["decisions"]["taxonomy_provisional"] == 1
    assert f"curriculum_item:{general_key}" in batch["allow_unclassified_subject_keys"]
    repair_runs = [run for run in batch["runs"] if run["run_key"].startswith("classification-repair:")]
    assert len(repair_runs) == 1
    assert repair_runs[0]["usage"]["package_result_sha256"] == "a" * 64
    repair_decisions = [row for row in batch["rows"] if row["run_key"] == repair_runs[0]["run_key"]]
    assert len(repair_decisions) == 1
    assert repair_decisions[0]["confidence"] == 0.6
    assert new_key in {
        row["subject_external_key"]
        for row in batch["rows"]
        if row["run_key"] != repair_runs[0]["run_key"]
    }


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def __iter__(self):
        return iter(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalar_one(self):
        return self._rows[0]


class _FakeConnection:
    def __init__(self, categories=("01", "04", "14")):
        self.categories = categories
        self.inserts = 0

    def execute(self, statement, parameters=None):
        if getattr(statement, "is_insert", False):
            self.inserts += 1
            return _Rows([])
        sql = str(statement)
        if "FROM curriculum_items" in sql:
            return _Rows([{"external_key": "item:1", "id": UUID("00000000-0000-0000-0000-000000000001")}])
        if "FROM catalog_courses" in sql:
            return _Rows([])
        if "FROM subject_taxonomies" in sql:
            return _Rows(["bmstu-subject-domain-16"])
        if "FROM subject_taxonomy_categories" in sql:
            return _Rows([(code,) for code in self.categories])
        raise AssertionError(f"unexpected query: {sql}")


class _Projection:
    release_id = UUID("00000000-0000-0000-0000-0000000000aa")
    input_digest = "c" * 64


def _batch(**overrides):
    run = {
        "run_key": "run:1",
        "taxonomy_key": "bmstu-subject-domain-16",
        "taxonomy_version": "v1",
        "provider": "test",
        "requested_model": "test",
        "resolved_model_version": "test",
        "prompt_version": "test",
        "prompt_sha256": "d" * 64,
        "source_bundle_sha256": "c" * 64,
        "source_input_sha256": "e" * 64,
        "result_sha256": "f" * 64,
        "started_at": release.FIXED_PROCESSED_AT,
        "completed_at": release.FIXED_PROCESSED_AT,
        "expected_count": 1,
    }
    row = {
        "run_key": "run:1",
        "subject_type": "curriculum_item",
        "subject_external_key": "item:1",
        "category_code": "01",
        "input_sha256": "a" * 64,
        "confidence": 0.5,
        "probabilities": {"01": 1.0},
        "jev_answer": {"choice": "01"},
        "review_reasons": [],
        "review_status": "classified",
    }
    run.update(overrides.pop("run", {}))
    row.update(overrides.pop("row", {}))
    return VerifiedClassificationBatch(runs=[run], rows=[row], require_complete=True)


def test_publication_rejects_a_run_from_another_bundle_before_any_insert():
    connection = _FakeConnection()
    with pytest.raises(ReleasePublicationError, match="does not belong"):
        _validate_verified_classifications(
            connection, _Projection(), _batch(run={"source_bundle_sha256": "0" * 64})
        )
    assert connection.inserts == 0


def test_publication_rejects_incomplete_classification_before_any_insert():
    connection = _FakeConnection()
    batch = VerifiedClassificationBatch(runs=[], rows=[], require_complete=True)
    with pytest.raises(ReleasePublicationError, match="empty"):
        _validate_verified_classifications(connection, _Projection(), batch)
    assert connection.inserts == 0


def test_publication_rejects_category_outside_taxonomy_before_any_insert():
    connection = _FakeConnection(categories=("14",))
    with pytest.raises(ReleasePublicationError, match="outside its taxonomy"):
        _validate_verified_classifications(connection, _Projection(), _batch())
    assert connection.inserts == 0
