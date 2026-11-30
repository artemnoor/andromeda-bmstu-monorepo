"""Official DAM capture and workload-scope preservation regressions.

The exact PDF is an environment artifact captured from the public BMSTU DAM
card.  Tests that need it are skipped when the file is absent; the URL,
failure-mode and model-default tests remain runnable without it.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
from collections import Counter
from pathlib import Path
from uuid import uuid4

import pytest
from andromeda.ingestion.contracts.raw import RawCurriculumRow
from andromeda.ingestion.universities.bmstu.capture import (
    BmstuSource,
    _dam_file_url,
    _dam_share_token,
    _is_supported_download_url,
    _is_supported_public_plan_url,
)
from andromeda.ingestion.universities.bmstu.source_models import FetchedResource
from andromeda.modules.curricula.contracts.public import CurriculumItem
from andromeda_api.application.queries import AcademicDataQueries
from andromeda_ingestion_cli.cli import ApiIngestionOperations
from andromeda_parser.bundle import (
    _workload_scope,
    build_candidate_bundle,
    materialize_reviewed_bundle,
)
from andromeda_parser.ingest import capture_sources, parse_capture, write_parse_report

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "bmstu" / "ingestion"
BASE_BUNDLE = ROOT / "data" / "bmstu-2026"
EXACT_PDF = Path("C:/CodexTemp/andromeda-curriculum-repair/090303-01-current-official.pdf")
EXACT_SHA = "16932f24d69dd81d7c522d7f3085ef0c16387263601e388a61f5724c3ae42f5f"
TOKEN = "6PT4TUqqbFNyWewJnK7iAVQROoSpYTAj"
CARD_URL = f"https://api-cms-proxy.bmstu.ru/gw/dam/share/{TOKEN}"
FILE_URL = f"https://api-cms-proxy.bmstu.ru/gw/dam/api/v1/public/shares/{TOKEN}/file"
FAKE_TOKEN = "A" * 32
FAKE_CARD = f"https://api-cms-proxy.bmstu.ru/gw/dam/share/{FAKE_TOKEN}"
FAKE_FILE = f"https://api-cms-proxy.bmstu.ru/gw/dam/api/v1/public/shares/{FAKE_TOKEN}/file"


class _FakeDamFetcher:
    def __init__(
        self,
        body: bytes,
        *,
        content_type: str = "application/pdf",
        final_url: str | None = None,
        status_code: int = 200,
        error: str | None = None,
        error_code: str | None = None,
    ) -> None:
        self.body = body
        self.content_type = content_type
        self.final_url = final_url
        self.status_code = status_code
        self.error = error
        self.error_code = error_code
        self.urls: list[str] = []

    def fetch_http(self, url: str) -> FetchedResource:
        self.urls.append(url)
        return FetchedResource(
            requested_url=url,
            final_url=self.final_url or url,
            status_code=self.status_code,
            content_type=self.content_type,
            body=self.body,
            fetched_at="2026-11-29T00:00:00+00:00",
            error=self.error,
            error_code=self.error_code,
        )


class _UnusedMainFetcher:
    def fetch(self, url: str) -> FetchedResource:  # pragma: no cover - assertion helper
        raise AssertionError(f"main fetcher must not be used for DAM: {url}")

    def fetch_http(self, url: str) -> FetchedResource:  # pragma: no cover
        raise AssertionError(f"main fetcher must not be used for DAM: {url}")


def _exact_pdf_bytes() -> bytes:
    if not EXACT_PDF.is_file():
        pytest.skip(f"exact official PDF is not present at {EXACT_PDF}")
    body = EXACT_PDF.read_bytes()
    digest = hashlib.sha256(body).hexdigest()
    if digest != EXACT_SHA:
        pytest.fail(f"exact official PDF changed: {digest}")
    return body


def _dam_source(dam: _FakeDamFetcher) -> BmstuSource:
    return BmstuSource(
        fetcher=_UnusedMainFetcher(),  # type: ignore[arg-type]
        dam_fetcher=dam,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    "url,expected",
    [
        (CARD_URL, TOKEN),
        (f"https://api-cms-proxy.bmstu.ru:443/gw/dam/share/{TOKEN}", TOKEN),
    ],
)
def test_dam_share_url_accepts_only_the_exact_public_route(url: str, expected: str) -> None:
    assert _dam_share_token(url) == expected
    assert _dam_file_url(expected) == (
        f"https://api-cms-proxy.bmstu.ru/gw/dam/api/v1/public/shares/{expected}/file"
    )


@pytest.mark.parametrize(
    "url",
    [
        f"http://api-cms-proxy.bmstu.ru/gw/dam/share/{TOKEN}",
        f"https://api-cms-proxy.bmstu.ru.evil/gw/dam/share/{TOKEN}",
        f"https://evil.example/gw/dam/share/{TOKEN}",
        f"https://api-cms-proxy.bmstu.ru:8443/gw/dam/share/{TOKEN}",
        f"https://api-cms-proxy.bmstu.ru/gw/dam/share/{TOKEN}/",
        f"https://api-cms-proxy.bmstu.ru/gw/dam/share/{TOKEN}/extra",
        f"https://api-cms-proxy.bmstu.ru/gw/dam/share/{TOKEN}?download=1",
        f"https://api-cms-proxy.bmstu.ru/gw/dam/share/{TOKEN}#fragment",
        f"https://api-cms-proxy.bmstu.ru/gw/dam/share/{TOKEN[:-1]}",
        f"https://api-cms-proxy.bmstu.ru/gw/dam/share/{TOKEN[:-1]}_",
        f"https://api-cms-proxy.bmstu.ru/gw/dam/api/v1/public/shares/{TOKEN}/file",
        f"https://api-cms-proxy.bmstu.ru/gw/dam/api/v1/public/shares/{TOKEN}",
    ],
)
def test_dam_share_url_rejects_other_hosts_paths_and_tokens(url: str) -> None:
    assert _dam_share_token(url) is None


def test_capture_fetches_the_dam_pdf_endpoint_not_the_card_html() -> None:
    body = b"%PDF-1.7\nsynthetic official plan\n%%EOF"
    dam = _FakeDamFetcher(body)
    source = _dam_source(dam)
    snapshots = source._fetch_public_documents(FAKE_CARD)
    assert dam.urls == [FAKE_FILE]
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert snapshot.source_kind == "bmstu_curriculum_document"
    assert str(snapshot.requested_url) == FAKE_CARD
    assert str(snapshot.final_url) == FAKE_FILE
    assert snapshot.body == body
    assert snapshot.content_sha256 == hashlib.sha256(body).hexdigest()
    assert source._capture_gaps == []


def test_capture_retains_the_exact_official_dam_pdf() -> None:
    body = _exact_pdf_bytes()
    dam = _FakeDamFetcher(body)
    source = _dam_source(dam)
    snapshots = source._fetch_public_documents(CARD_URL)
    assert dam.urls == [FILE_URL]
    assert len(snapshots) == 1
    assert snapshots[0].content_sha256 == EXACT_SHA
    assert snapshots[0].body == body


@pytest.mark.skipif(
    os.environ.get("ANDROMEDA_LIVE_DAM") != "1",
    reason="set ANDROMEDA_LIVE_DAM=1 to fetch the public official DAM card",
)
def test_live_capture_restores_the_exact_official_dam_pdf() -> None:
    source = BmstuSource()
    try:
        snapshots = source._fetch_public_documents(CARD_URL)
    finally:
        source.close()
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert str(snapshot.requested_url) == CARD_URL
    assert str(snapshot.final_url) == FILE_URL
    assert snapshot.content_sha256 == EXACT_SHA
    assert snapshot.body.startswith(b"%PDF")


def test_capture_rejects_a_foreign_host_without_network_access() -> None:
    dam = _FakeDamFetcher(b"%PDF-1.7")
    source = _dam_source(dam)
    assert source._fetch_public_documents("https://evil.example/gw/dam/share/" + TOKEN) == ()
    assert dam.urls == []
    assert source._capture_gaps[-1].reason == "unsupported_source_host"


def test_capture_rejects_a_non_pdf_dam_response() -> None:
    dam = _FakeDamFetcher(b"<html>share page</html>", content_type="text/html")
    source = _dam_source(dam)
    assert source._fetch_public_documents(FAKE_CARD) == ()
    assert dam.urls == [FAKE_FILE]
    assert source._capture_gaps[-1].reason == "dam_document_not_pdf"


def test_capture_rejects_a_dam_redirect_to_another_route() -> None:
    dam = _FakeDamFetcher(
        b"%PDF-1.7",
        final_url=f"https://api-cms-proxy.bmstu.ru/gw/dam/api/v1/public/shares/{FAKE_TOKEN}",
    )
    source = _dam_source(dam)
    assert source._fetch_public_documents(FAKE_CARD) == ()
    assert source._capture_gaps[-1].reason == "dam_document_redirected"


def test_capture_reports_a_failed_dam_download() -> None:
    dam = _FakeDamFetcher(b"", status_code=503, error="http_error", error_code="http_error")
    source = _dam_source(dam)
    assert source._fetch_public_documents(FAKE_CARD) == ()
    assert source._capture_gaps[-1].reason == "http_error"


def test_existing_yandex_link_policy_is_not_weakened() -> None:
    assert _is_supported_public_plan_url("https://disk.yandex.ru/d/abc")
    assert not _is_supported_public_plan_url("http://disk.yandex.ru/d/abc")
    assert not _is_supported_public_plan_url("https://disk.yandex.ru.evil/d/abc")
    assert _is_supported_download_url("https://downloader.disk.yandex.net/file.pdf")
    assert not _is_supported_download_url("https://api-cms-proxy.bmstu.ru/file.pdf")
    assert not _is_supported_download_url("http://downloader.disk.yandex.net/file.pdf")


def _write_dam_fixture(root: Path, pdf: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURE_DIR / "common.html", root / "common.html")
    (root / "curriculum.pdf").write_bytes(pdf)
    detail = json.dumps(
        {
            "description": "2026",
            "additional": {"code": "09.03.03", "name": "Прикладная информатика"},
            "chairs": {
                "items": [
                    {
                        "code": "СГН3",
                        "title": "Кафедра СГН3",
                        "educationalProgram": {
                            "items": [
                                {
                                    "code": "09.03.03/01",
                                    "name": "Прикладная информатика",
                                    "plan": CARD_URL,
                                }
                            ]
                        },
                    }
                ]
            },
        },
        ensure_ascii=False,
    )
    (root / "detail.json").write_text(detail, encoding="utf-8")
    manifest = {
        "snapshots": [
            {
                "source_kind": "bmstu_common",
                "requested_url": "https://bmstu.ru/sveden/common/",
                "final_url": "https://bmstu.ru/sveden/common/",
                "status_code": 200,
                "content_type": "text/html; charset=utf-8",
                "captured_at": "2026-11-29T00:00:00+00:00",
                "content_sha256": hashlib.sha256((root / "common.html").read_bytes()).hexdigest(),
                "body_path": "common.html",
            },
            {
                "source_kind": "bmstu_major_detail",
                "requested_url": "https://bmstu.ru/bachelor/majors/test",
                "final_url": "https://bmstu.ru/bachelor/majors/test",
                "status_code": 200,
                "content_type": "application/json",
                "captured_at": "2026-11-29T00:00:00+00:00",
                "content_sha256": hashlib.sha256(detail.encode()).hexdigest(),
                "body_path": "detail.json",
            },
            {
                "source_kind": "bmstu_curriculum_document",
                "requested_url": CARD_URL,
                "final_url": FILE_URL,
                "status_code": 200,
                "content_type": "application/pdf",
                "captured_at": "2026-11-29T00:00:00+00:00",
                "content_sha256": hashlib.sha256(pdf).hexdigest(),
                "body_path": "curriculum.pdf",
            },
        ]
    }
    (root / "source_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return root


def _candidate_curriculum_paths(candidate: Path) -> list[dict]:
    rows = [
        json.loads(line)
        for line in (candidate / "data/bmstu_ingestion_candidates.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    result = []
    for row in rows:
        if row.get("target_dataset") != "curriculum_items.jsonl":
            continue
        payload = json.loads(row["payload_json"])
        result.append({"candidate": row, "payload": payload})
    return result


@pytest.fixture(scope="module")
def dam_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict:
    pdf = _exact_pdf_bytes()
    base = tmp_path_factory.mktemp("dam-bundle")
    fixture = _write_dam_fixture(base / "fixture", pdf)
    capture = capture_sources(mode="fixture", fixture_dir=fixture, output_dir=base / "capture")
    report = parse_capture(capture.capture_dir)
    report_path = write_parse_report(report, base / "parsed.json")
    candidate = base / "candidate"
    build_candidate_bundle(
        base_bundle=BASE_BUNDLE,
        parse_report_path=report_path,
        output_dir=candidate,
    )
    yield {
        "root": base,
        "report": report,
        "report_path": report_path,
        "candidate": candidate,
    }
    shutil.rmtree(base, ignore_errors=True)


def test_capture_parse_and_bundle_preserve_workload_scope(dam_bundle: dict) -> None:
    report = dam_bundle["report"]
    items = [
        item
        for curriculum in report.normalized["curricula"]
        for item in curriculum["items"]
    ]
    assert len(items) == 87
    assert Counter(item["workload_scope"] for item in items) == {
        "core": 74,
        "optional": 12,
        "non_credit": 1,
    }
    assert Counter(item["is_choice_group"] for item in items) == {False: 83, True: 4}
    curriculum = report.normalized["curricula"][0]
    assert curriculum["source_url"] == CARD_URL
    dam_sources = [
        source
        for source in report.sources
        if source["source_kind"] == "bmstu_curriculum_document"
    ]
    assert len(dam_sources) == 1
    assert dam_sources[0]["requested_url"] == CARD_URL
    assert dam_sources[0]["final_url"] == FILE_URL
    assert dam_sources[0]["sha256"] == EXACT_SHA

    rows = _candidate_curriculum_paths(dam_bundle["candidate"])
    assert len(rows) == 87
    scopes = Counter(row["payload"]["source_row"]["workload_scope"] for row in rows)
    assert scopes == {"core": 74, "optional": 12, "non_credit": 1}
    choices = Counter(row["payload"]["source_row"]["is_choice_group"] for row in rows)
    assert choices == {False: 83, True: 4}
    vk = [
        row["payload"]
        for row in rows
        if "VK" in str(row["payload"].get("discipline"))
    ]
    assert vk
    assert all(item["source_row"]["workload_scope"] == "optional" for item in vk)
    physical = next(
        row["payload"]
        for row in rows
        if row["payload"]["source_row"]["workload_scope"] == "non_credit"
    )
    assert physical["source_row"]["workload_scope"] == "non_credit"
    assert physical["semester"] is None
    assert physical["hours"] == 340
    core = [row for row in rows if row["payload"]["source_row"]["workload_scope"] == "core"]
    assert sum(item["payload"]["hours"] for item in core) == 8640
    assert sum(float(item["payload"]["credits"]) for item in core) == 240


def _accept_all(candidate: Path, decisions: Path) -> Path:
    template = candidate / "review_decisions.csv"
    candidate_rows = {
        row["external_key"]: row
        for row in (
            json.loads(line)
            for line in (candidate / "data/bmstu_ingestion_candidates.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        )
    }
    rows = list(csv.DictReader(template.open(encoding="utf-8-sig", newline="")))
    with decisions.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=(
                "external_key",
                "decision",
                "reviewed_at",
                "target_external_key",
                "reviewed_by",
            ),
        )
        writer.writeheader()
        for row in rows:
            key = row["external_key"]
            candidate_row = candidate_rows[key]
            target = row.get("suggested_target_external_key") or ""
            if candidate_row["candidate_type"] == "canonical_snapshot":
                decision, target = "accept_observation", ""
            elif target:
                decision = "accept_typed_fact"
            else:
                decision, target = "reject", ""
            writer.writerow(
                {
                    "external_key": key,
                    "decision": decision,
                    "reviewed_at": "2026-11-29T00:00:00+00:00",
                    "target_external_key": target,
                    "reviewed_by": "reviewer@example.invalid",
                }
            )
    return decisions


@pytest.fixture(scope="module")
def dam_materialized(dam_bundle: dict, tmp_path_factory: pytest.TempPathFactory) -> dict:
    base = tmp_path_factory.mktemp("dam-materialized")
    decisions = _accept_all(dam_bundle["candidate"], base / "decisions.csv")
    output = base / "reviewed"
    result = materialize_reviewed_bundle(
        candidate_dir=dam_bundle["candidate"],
        decisions_path=decisions,
        output_dir=output,
        project_bundle=ApiIngestionOperations().project_bundle,
    )
    plans = [
        json.loads(line)
        for line in (output / "data/study_plans.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    plan = next(row for row in plans if row.get("study_plan_url") == CARD_URL)
    items = [
        json.loads(line)
        for line in (output / "data/curriculum_items.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    plan_items = [row for row in items if row.get("curriculum_key") == plan["external_key"]]
    yield {
        "result": result,
        "output": output,
        "plan": plan,
        "items": plan_items,
    }
    shutil.rmtree(base, ignore_errors=True)


def test_materialized_scope_and_identity_are_preserved(dam_bundle: dict, dam_materialized: dict) -> None:
    materialized = dam_materialized
    assert materialized["result"]["validation"]["valid"] is True
    items = materialized["items"]
    assert len(items) == 87
    assert Counter((row.get("source_row") or {}).get("workload_scope") for row in items) == {
        "core": 74,
        "optional": 12,
        "non_credit": 1,
    }
    assert Counter((row.get("source_row") or {}).get("is_choice_group") for row in items) == {
        False: 83,
        True: 4,
    }
    assert all(row.get("study_plan_url") == CARD_URL for row in items)
    # The identity algorithm is unchanged by the new source-row keys.
    candidate_identities = {
        row["candidate"]["source_identity"]
        for row in _candidate_curriculum_paths(dam_bundle["candidate"])
    }
    assert all(row.get("source_sha256") == EXACT_SHA for row in items)
    assert len(candidate_identities) == 87


def _db_row(row: dict) -> dict:
    return {
        "id": uuid4(),
        "external_key": row["external_key"],
        "study_plan_id": uuid4(),
        "ordinal": 1,
        "discipline_name": row.get("discipline"),
        "semester": row.get("semester"),
        "credits": row.get("credits"),
        "hours": row.get("hours"),
        "lecture_hours": None,
        "practice_hours": None,
        "lab_hours": None,
        "self_study_hours": None,
        "total_hours": None,
        "assessment_type": row.get("assessment_type"),
        "department_name": None,
        "faculty_name": None,
        "chair_name": row.get("chair"),
        "source_row": row.get("source_row") or {},
        "subject_classification": None,
    }


class _Repository:
    def get_by_id(self, table: str, identifier: object) -> dict:
        return {"external_key": f"{table}:fixture"}

    def evidence_for(self, table: str, identifier: object) -> list:
        return []

    def manual_reviews_for(self, key: str) -> list:
        return []


def test_cabinet_mapping_receives_scope_and_no_invented_categories(
    dam_materialized: dict,
) -> None:
    items = dam_materialized["items"]
    queries = AcademicDataQueries(_Repository())
    vk_row = next(row for row in items if "VK" in str(row.get("discipline")))
    vk = queries._curriculum_item(_db_row(vk_row))
    assert vk.workload_scope == "optional"
    assert vk.general_education_category is None
    physical_row = next(
        row
        for row in items
        if (row.get("source_row") or {}).get("workload_scope") == "non_credit"
    )
    physical = queries._curriculum_item(_db_row(physical_row))
    assert physical.workload_scope == "non_credit"
    assert physical.general_education_category == "physical_education"
    choice_row = next(
        row
        for row in items
        if (row.get("source_row") or {}).get("is_choice_group") is True
        and not (
            "физическ" in str(row.get("discipline", "")).casefold()
            and "культур" in str(row.get("discipline", "")).casefold()
        )
    )
    choice = queries._curriculum_item(_db_row(choice_row))
    assert choice.general_education_category == "choice_unresolved"
    assert choice.subject_classification is None


def test_legacy_payload_without_scope_is_compatible_and_keeps_identity(
    dam_bundle: dict, tmp_path_factory: pytest.TempPathFactory
) -> None:
    payload = json.loads(dam_bundle["report_path"].read_text(encoding="utf-8"))
    for curriculum in payload["normalized"]["curricula"]:
        for item in curriculum["items"]:
            item.pop("workload_scope", None)
            item.pop("is_choice_group", None)
    base = tmp_path_factory.mktemp("dam-legacy")
    legacy_report = base / "legacy.json"
    legacy_report.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )
    legacy_candidate = base / "candidate"
    result = build_candidate_bundle(
        base_bundle=BASE_BUNDLE,
        parse_report_path=legacy_report,
        output_dir=legacy_candidate,
    )
    assert result["validation"]["valid"] is True
    legacy_rows = _candidate_curriculum_paths(legacy_candidate)
    assert len(legacy_rows) == 87
    assert all(
        row["payload"]["source_row"]["workload_scope"] == "unknown"
        for row in legacy_rows
    )
    assert all(
        row["payload"]["source_row"]["is_choice_group"] is False for row in legacy_rows
    )
    current_rows = _candidate_curriculum_paths(dam_bundle["candidate"])
    assert {row["candidate"]["source_identity"] for row in legacy_rows} == {
        row["candidate"]["source_identity"] for row in current_rows
    }
    shutil.rmtree(base, ignore_errors=True)


def test_historical_rows_default_to_unknown_scope() -> None:
    raw = RawCurriculumRow(
        program_code="09.03.03-01",
        discipline="Физика",
        hours=72,
        source_url="https://disk.yandex.ru/d/fixture",
        locator={"source_url": "https://disk.yandex.ru/d/fixture"},
    )
    assert raw.workload_scope == "unknown"
    assert raw.is_choice_group is False
    item = CurriculumItem(
        id="curriculum-item:program:bmstu:09.03.03-01:discipline:0123456789abcdef:1",
        discipline_id="discipline:0123456789abcdef",
        source_name="Физика",
        semester=1,
        hours=72,
    )
    assert item.workload_scope == "unknown"
    assert item.is_choice_group is False
    assert _workload_scope(None) == "unknown"
    assert _workload_scope("optional") == "optional"
    assert _workload_scope("invented") == "unknown"
