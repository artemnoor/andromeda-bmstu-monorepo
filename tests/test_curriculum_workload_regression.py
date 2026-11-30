"""Regression against the public PDF that exposed repeated course totals."""
import shutil
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

import pytest
from andromeda.ingestion.universities.bmstu.parser.campaign_2026.curricula.parser import (
    parse_curriculum_document,
)
from andromeda.ingestion.universities.bmstu.parser.curriculum import _plan_header


@pytest.mark.skipif(shutil.which('pdftotext') is None, reason='Poppler is required for PDF extraction')
def test_academic_core_reconciles_and_vk_modules_stay_optional():
    body=(Path(__file__).parent/'fixtures/bmstu/ingestion/curriculum-010302-01.pdf').read_bytes()
    parsed=parse_curriculum_document(body,content_type='application/pdf',final_url='https://disk.yandex.ru/d/f-X955NpK4DpTw',share_url='https://clck.ru/3UDeyQ',profile={'code':'01.03.02-01','study_plan_external_key':'study_plan:regression'},retrieved_at='2026-10-26T00:00:00+00:00')
    core=[item for item in parsed['items'] if item['source_row']['workload_scope']=='core']
    assert sum(item['hours'] or 0 for item in core)==12960
    assert sum(item['credits'] or 0 for item in core)==360
    assert sum(item['hours'] or 0 for item in core if item['semester']==3)==1044
    assert [row['hours'] for row in parsed['semester_totals']]==[1116,1044,1044,1116,1116,1188,900,1080,1080,1116,1080,1080]
    vk=[item for item in parsed['items'] if item['discipline']=='Программа по веб-разработке (модуль 1 от VK)']
    assert [(row['semester'],row['hours'],row['credits']) for row in vk]==[(3,360,10),(4,756,21),(5,396,11)]
    assert all(row['source_row']['workload_scope']=='optional' for row in vk)
    pe=next(item for item in parsed['items'] if item['discipline'].startswith('Элективный курс по физической'))
    assert pe['source_row']['workload_scope']=='non_credit'
    assert pe['semester'] is None and pe['hours']==340


@pytest.mark.skipif(shutil.which('pdftotext') is None, reason='Poppler is required for PDF extraction')
@pytest.mark.parametrize('filename,code,semesters,hours,credits', [
    ('curriculum-020301-01.pdf','02.03.01-01',8,8640,240),
    ('curriculum-090301-53-adaptive.pdf','09.03.01-53',14,12960,360),
])
def test_four_and_seven_year_templates_reconcile_every_semester(filename,code,semesters,hours,credits):
    body=(Path(__file__).parent/'fixtures/bmstu/ingestion'/filename).read_bytes()
    parsed=parse_curriculum_document(body,content_type='application/pdf',final_url='https://disk.yandex.ru/i/fixture',share_url='https://disk.yandex.ru/i/fixture',profile={'code':code,'study_plan_external_key':'study_plan:regression'},retrieved_at='2026-10-26T00:00:00+00:00')
    core=[item for item in parsed['items'] if item['source_row']['workload_scope']=='core']
    assert parsed['semester_count']==semesters
    assert sum(item['hours'] or 0 for item in core)==hours
    assert sum(item['credits'] or 0 for item in core)==credits
    assert all(item['semester'] is not None for item in core)
    for total in parsed['semester_totals']:
        assert total['hours']==sum(item['hours'] or 0 for item in core if item['semester']==total['semester'])
        assert total['credits']==sum(item['credits'] or 0 for item in core if item['semester']==total['semester'])


def test_profile_header_reads_both_labels_and_keeps_the_printed_slash_code():
    profile = _plan_header([
        'ПЛАН УЧЕБНОГО ПРОЦЕССА',
        'Направление подготовки — 09.03.03, Прикладная информатика',
        'Направленность — Информационная аналитика (09.03.03/01)',
        'Срок обучения — 4 года. Год начала обучения — 2026',
    ])
    assert profile['program_profile_code'] == '09.03.03/01'
    assert profile['program_profile'] == 'Информационная аналитика'
    # The same rule must expose the printed archive code instead of hiding a
    # binding conflict behind an empty header value.
    archived = _plan_header([
        'ПЛАН УЧЕБНОГО ПРОЦЕССА',
        'Направление подготовки — 09.03.03, Прикладная информатика',
        'Направленность — Информационная аналитика (09.03.03/71)',
    ])
    assert archived['program_profile_code'] == '09.03.03/71'
    assert archived['program_profile_code'] != '09.03.03/01'
    legacy = _plan_header([
        'Профиль — Математические методы (01.03.02-01)',
    ])
    assert legacy['program_profile_code'] == '01.03.02-01'
    wrapped = _plan_header([
        'Профиль —',
        'Математические методы (01.03.02-01)',
        'Срок обучения — 6 лет. Год начала обучения — 2026',
    ])
    assert wrapped['program_profile_code'] == '01.03.02-01'
    # A discipline title that contains the same word is not a labelled header
    # field and must never supply a plan code.
    noise = _plan_header([
        'ПЛАН УЧЕБНОГО ПРОЦЕССА',
        'Направление подготовки — 09.03.03, Прикладная информатика',
        'Направленность информационных потоков в системах управления',
        'Профильная подготовка по аналитике данных',
    ])
    assert noise['program_profile_code'] is None


@pytest.mark.skipif(shutil.which('pdftotext') is None, reason='Poppler is required for PDF extraction')
def test_informational_analytics_01_is_read_from_the_exact_official_pdf():
    body=(Path(__file__).parent/'fixtures/bmstu/ingestion/curriculum-090303-01.pdf').read_bytes()
    assert sha256(body).hexdigest()=='16932f24d69dd81d7c522d7f3085ef0c16387263601e388a61f5724c3ae42f5f'
    parsed=parse_curriculum_document(body,content_type='application/pdf',final_url='https://api-cms-proxy.bmstu.ru/gw/dam/share/6PT4TUqqbFNyWewJnK7iAVQROoSpYTAj',share_url='https://api.www.bmstu.ru/majors/prikladnaa-informatika-090303',profile={'code':'09.03.03/01','study_plan_external_key':'study_plan:regression-090303-01'},retrieved_at='2026-11-29T00:00:00+00:00')
    assert parsed['header_profile_code']=='09.03.03/01'
    assert parsed['profile_name_in_plan']=='Информационная аналитика'
    assert parsed['error'] is None
    assert parsed['semester_count']==8
    assert parsed['overall_academic']['total_hours']==8640
    assert parsed['overall_academic']['total_credits']==240
    core=[item for item in parsed['items'] if item['source_row']['workload_scope']=='core']
    assert len(core)==74
    assert sum(item['hours'] or 0 for item in core)==8640
    assert sum(item['credits'] or 0 for item in core)==240
    assert [total['hours'] for total in parsed['semester_totals']]==[1080,1080,1044,1116,1080,1080,1080,1080]
    assert [total['credits'] for total in parsed['semester_totals']]==[30,30,29,31,30,30,30,30]
    for total in parsed['semester_totals']:
        assert total['hours']==sum(item['hours'] or 0 for item in core if item['semester']==total['semester'])
        assert total['credits']==sum(item['credits'] or 0 for item in core if item['semester']==total['semester'])
    optional=[item for item in parsed['items'] if item['source_row']['workload_scope']=='optional']
    assert len(optional)==12
    facultative=[item for item in optional if item['discipline'] in {'История науки и техники','Основы антикоррупционной деятельности в Российской Федерации'}]
    assert {(item['semester'],item['hours'],item['credits']) for item in facultative}=={(5,72,2),(6,72,2)}
    vk=[item for item in optional if item['discipline']=='Программа по веб-разработке (программа VK)']
    assert [(item['semester'],item['hours'],item['credits']) for item in vk]==[(3,324,9),(4,540,15),(5,324,9)]
    assert all(item['total_hours']==1188 and item['total_credits']==33 for item in vk)
    physical=next(item for item in parsed['items'] if item['discipline'].startswith('Дисциплина по выбору №1 Элективный'))
    assert physical['source_row']['workload_scope']=='non_credit'
    assert physical['semester'] is None and physical['hours']==340 and physical['credits'] is None


def _parse_seven_year(filename, code, plan_key):
    body=(Path(__file__).parent/'fixtures/bmstu/ingestion'/filename).read_bytes()
    return parse_curriculum_document(body,content_type='application/pdf',final_url='https://api-cms-proxy.bmstu.ru/gw/dam/share/fixture',share_url='https://api.www.bmstu.ru/majors/fixture',profile={'code':code,'study_plan_external_key':plan_key},retrieved_at='2026-11-29T00:00:00+00:00')


def _printed_row_groups(parsed):
    groups=defaultdict(list)
    for item in parsed['items']:
        key=(item['source_page'],item['row_no'],item['course_block'],item['source_part'],item['discipline'])
        groups[key].append(item)
    return groups


@pytest.mark.skipif(shutil.which('pdftotext') is None, reason='Poppler is required for PDF extraction')
def test_seven_year_total_blocks_are_read_from_the_printed_geometry():
    body=(Path(__file__).parent/'fixtures/bmstu/ingestion/curriculum-090301-62-official.pdf').read_bytes()
    assert sha256(body).hexdigest()=='3580f9e78d40ae6f0f9f65a6336b9749f98047004765db489d8233ce9e554c76'
    parsed=_parse_seven_year('curriculum-090301-62-official.pdf','09.03.01-62','study_plan:regression-090301-62')
    assert parsed['header_profile_code']=='09.03.01-62'
    assert parsed['education_year']==2026
    assert parsed['error'] is None
    assert parsed['semester_count']==14
    core=[item for item in parsed['items'] if item['source_row']['workload_scope']=='core']
    assert len(core)==119
    assert sum(item['hours'] or 0 for item in core)==12960
    assert sum(item['credits'] or 0 for item in core)==360
    assert [total['hours'] for total in parsed['semester_totals']]==[684,720,504,612,936,1152,936,972,1080,1080,1116,1044,1044,1080]
    assert [total['credits'] for total in parsed['semester_totals']]==[19,20,14,17,26,32,26,27,30,30,31,29,29,30]
    for total in parsed['semester_totals']:
        assert total['hours']==sum(item['hours'] or 0 for item in core if item['semester']==total['semester'])
        assert total['credits']==sum(item['credits'] or 0 for item in core if item['semester']==total['semester'])
    geometry=next(item for item in parsed['items'] if item['discipline']=='Аналитическая геометрия')
    assert (geometry['total_hours'],geometry['total_credits'],geometry['audited_hours'])==(144,4,68)
    assert geometry['total_self_study']==76
    graphics=next(item for item in parsed['items'] if item['discipline']=='Инженерная и компьютерная графика')
    assert (graphics['total_hours'],graphics['total_credits'],graphics['audited_hours'])==(216,6,102)
    english=[item for item in parsed['items'] if item['discipline']=='Иностранный язык']
    first=[item for item in english if item['source_page']==1 and item['row_no']==1]
    second=[item for item in english if item['source_page']==1 and item['row_no']==8]
    adaptive=[item for item in english if item['source_page']==4 and item['row_no']==1]
    assert {(item['semester'],item['hours'],item['credits'],item['total_hours'],item['total_credits']) for item in first}=={(s,36,1,144,4) for s in (1,2,3,4)}
    assert {(item['semester'],item['hours'],item['credits'],item['total_hours'],item['total_credits']) for item in second}=={(s,72,2,288,8) for s in (5,6,7,8)}
    assert {(item['semester'],item['hours'],item['credits'],item['total_hours'],item['total_credits']) for item in adaptive}=={(s,108,3,432,12) for s in (1,2,3,4)}
    assert all(item['source_row']['workload_scope']=='core' for item in first+second)
    assert all(item['source_row']['workload_scope']=='optional' for item in adaptive)
    optional=[item for item in parsed['items'] if item['source_row']['workload_scope']=='optional']
    assert len(optional)==35
    assert sum(item['hours'] or 0 for item in optional)==1836
    assert sum(item['credits'] or 0 for item in optional)==51
    for group in _printed_row_groups(parsed).values():
        with_semester=[item for item in group if item['semester'] is not None]
        if not with_semester:
            continue
        assert group[0]['total_hours']==sum(item['hours'] or 0 for item in with_semester)
        assert group[0]['total_credits']==sum(item['credits'] or 0 for item in with_semester)


@pytest.mark.skipif(shutil.which('pdftotext') is None, reason='Poppler is required for PDF extraction')
def test_second_seven_year_plan_keeps_core_and_facultatives():
    body=(Path(__file__).parent/'fixtures/bmstu/ingestion/curriculum-150304-61-official.pdf').read_bytes()
    assert sha256(body).hexdigest()=='3b7aae2aa1f0117bc7bfa13c840c6596aedd949b82930ad109b3f6312ea6c8a4'
    parsed=_parse_seven_year('curriculum-150304-61-official.pdf','15.03.04-61','study_plan:regression-150304-61')
    assert parsed['header_profile_code']=='15.03.04-61'
    assert parsed['education_year']==2026
    assert parsed['error'] is None
    assert parsed['semester_count']==14
    core=[item for item in parsed['items'] if item['source_row']['workload_scope']=='core']
    assert len(core)==118
    assert sum(item['hours'] or 0 for item in core)==12960
    assert sum(item['credits'] or 0 for item in core)==360
    assert [total['hours'] for total in parsed['semester_totals']]==[684,720,612,684,828,1080,972,828,1044,1152,1116,1116,1044,1080]
    assert [total['credits'] for total in parsed['semester_totals']]==[19,20,17,19,23,30,27,23,29,32,31,31,29,30]
    for total in parsed['semester_totals']:
        assert total['hours']==sum(item['hours'] or 0 for item in core if item['semester']==total['semester'])
        assert total['credits']==sum(item['credits'] or 0 for item in core if item['semester']==total['semester'])
    optional=[item for item in parsed['items'] if item['source_row']['workload_scope']=='optional']
    assert len(optional)==35
    assert sum(item['hours'] or 0 for item in optional)==1836
    assert sum(item['credits'] or 0 for item in optional)==51
    adaptive=[item for item in optional if item['discipline']=='Иностранный язык' and item['source_page']==3]
    assert {(item['semester'],item['hours'],item['credits'],item['total_hours'],item['total_credits']) for item in adaptive}=={(s,108,3,432,12) for s in (1,2,3,4)}
    for group in _printed_row_groups(parsed).values():
        with_semester=[item for item in group if item['semester'] is not None]
        if not with_semester:
            continue
        assert group[0]['total_hours']==sum(item['hours'] or 0 for item in with_semester)
        assert group[0]['total_credits']==sum(item['credits'] or 0 for item in with_semester)
