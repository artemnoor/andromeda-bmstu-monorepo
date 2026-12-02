import json
import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'evidence'
os.chdir(ROOT)
API = 'http://127.0.0.1:8084'
XHR = 'http://127.0.0.1:8085'

@contextmanager
def serve(*args, url, **settings):
    process = subprocess.Popen(['node', *args], env={**os.environ, **settings}, stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                with urlopen(url, timeout=.2):
                    break
            except OSError:
                if process.poll() is not None:
                    raise RuntimeError('Сервер завершился')
                time.sleep(.05)
        else:
            raise RuntimeError('Сервер не отвечает: ' + url)
        yield
    finally:
        process.terminate()
        process.wait(timeout=5)

def snap(page, label):
    page.screenshot(path=OUT / (label + '.png'), full_page=True, scale='css')

def assert_text(locator, expected):
    from playwright.sync_api import expect
    expect(locator).to_contain_text(expected)

def keys(page, *values):
    for value in values:
        page.locator('button[data-value="' + value + '"]').click()

def search(page, query):
    page.get_by_role('textbox', name='Код или название').fill(query)
    page.get_by_role('button', name='Найти').click()

def create_program(context, name):
    response = context.request.post(API + '/api/programs', data={'code': '09.03.04', 'name': name})
    assert response.status == 201
    return response.json()['id']

database = ROOT / '.runtime' / 'verification-programs.json'
if database.exists():
    database.unlink()
settings = {'PROGRAMS_FILE': str(database)}
timeline = {}
with sync_playwright() as playwright:
    browser = playwright.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH', '/usr/bin/chromium'), args=[
        '--no-sandbox', '--enable-webgl', '--use-angle=swiftshader', '--enable-unsafe-swiftshader',
    ])
    context = browser.new_context(viewport={'width': 1024, 'height': 690})
    page = context.new_page()
    with serve('serve-web.mjs', 'calculator', url='http://127.0.0.1:8081'):
        page.goto('http://127.0.0.1:8081')
        colors = page.locator('html').evaluate('(node) => Object.fromEntries(["--site-bg","--surface","--hover","--text","--accent"].map(k => [k,getComputedStyle(node).getPropertyValue(k).trim()]))')
        assert colors == {'--site-bg':'#111111','--surface':'#171717','--hover':'#292929','--text':'#f4f4f4','--accent':'#d9b8fe'}
        page.locator('.primary').hover()
        assert page.locator('.primary').evaluate('(node) => getComputedStyle(node).backgroundColor') == 'rgb(228, 204, 255)'
        snap(page, 'lab1')
        keys(page, '8', '5', '+', '9', '2', '=')
        assert_text(page.locator('#exam-display'), '177')
        keys(page, 'C', '2', '7', '5', 'delta', '2', '8', '6', '=')
        assert_text(page.locator('#exam-display'), '-11')
        assert_text(page.locator('#calculator-status'), 'не хватает')
        snap(page, 'lab2')
        keys(page, 'C', '1', '/', '0', '=')
        assert_text(page.locator('#calculator-status'), 'не определён')
        timeline['calculator'] = {'colors': colors, 'sum': 177, 'delta': -11, 'divideByZero': True}
    with serve('serve-web.mjs', 'mock', url='http://127.0.0.1:8083'):
        document = page.goto('http://127.0.0.1:8083')
        assert document.status == 200 and '<!doctype html>' in document.text()
        assert_text(page.locator('#notice'), '5')
        snap(page, 'lab3')
        page.get_by_role('button', name='Копировать первую карточку').click()
        assert_text(page.locator('#notice'), '6')
        page.locator('.card').last.get_by_role('button', name='Удалить').click()
        assert_text(page.locator('#notice'), '5')
        search(page, '09.03.04')
        assert_text(page.locator('.card'), 'Программная инженерия')
        page.get_by_role('link', name='Подробнее').click()
        assert_text(page.locator('#title'), 'Программная инженерия')
        assert page.get_by_role('link', name='Домой').count() == 1
        timeline['mock'] = {'status': document.status, 'contentType': document.headers['content-type'], 'cards': [5, 6, 5, 1]}
        page.goto('http://127.0.0.1:8083/?hw=1')
        page.get_by_role('button', name='Сравнить').click()
        assert_text(page.locator('#code-result'), 'Наборы совпадают')
        page.get_by_role('textbox', name='Проверяемый список кодов').fill('09.03.02,09.03.02,09.03.01')
        page.get_by_role('button', name='Сравнить').click()
        assert_text(page.locator('#code-result'), 'Наборы различаются')
        snap(page, 'hw-list')
        page.get_by_role('link', name='Подробнее').first.click()
        page.locator('#model canvas').wait_for()
        assert_text(page.locator('#content'), '01.03.02 · Бакалавриат')
        snap(page, 'hw-model')
        timeline['hw'] = {'permutation': True, 'changedMultiplicity': False, 'originalCode': '01.03.02', 'WebGL': True}
    with serve('serve-web.mjs', 'xhr', url=XHR):
        with serve('api/server.mjs', url=API + '/api/programs', **settings):
            result = subprocess.run(['npm', 'exec', '--yes', '--package=newman', '--', 'newman', 'run',
                'andromeda.postman_collection.json', '--reporters', 'cli,json', '--reporter-json-export',
                'evidence/newman.json', '--color', 'off'], capture_output=True, text=True, check=True)
            (OUT / 'newman.txt').write_text(result.stdout)
            page.goto(XHR)
            assert_text(page.locator('#notice'), 'Проверьте сервер и настройки CORS')
            snap(page, 'lab5-blocked')
            timeline['xhr'] = {'blockedMessage': page.locator('#notice').inner_text()}
        with serve('api/server.mjs', url=API + '/api/programs', **settings, ALLOW_ORIGIN=XHR):
            program_id = create_program(context, 'Направление для проверки XHR')
            page.goto(XHR)
            assert_text(page.locator('#notice'), '6')
            request_url = API + '/api/programs?q='
            with page.expect_response(lambda response: response.url.startswith(request_url)) as observed:
                search(page, 'проверки XHR')
            response = observed.value
            assert response.request.resource_type == 'xhr'
            assert response.request.all_headers()['origin'] == XHR
            assert response.headers['access-control-allow-origin'] == XHR
            assert_text(page.locator('.card'), 'Направление для проверки XHR')
            snap(page, 'lab5-success')
            page.get_by_role('link', name='Редактировать').click()
            assert page.locator('[name=name]').input_value() == 'Направление для проверки XHR'
            assert page.get_by_role('button', name='Сохранить').count() == 0
            page.locator('[name=name]').fill('Изменение только в форме')
            snap(page, 'lab5-form')
            assert context.request.delete(API + '/api/programs/' + str(program_id)).status == 204
            timeline['xhr'].update(type='xhr', origin=XHR, allowed=response.headers['access-control-allow-origin'])
    with serve('api/server.mjs', url=API + '/api/programs', **settings):
        requested = []
        page.on('request', lambda request: requested.append((request.resource_type, request.url)))
        page.goto(API)
        assert_text(page.locator('#notice'), '5')
        assert [url for kind, url in requested if kind == 'script'] == [API + '/bundle.js']
        assert any(kind == 'fetch' and '/api/programs?q=' in url for kind, url in requested)
        page.get_by_role('link', name='Добавить направление').click()
        page.locator('[name=code]').fill('09.03.03')
        page.locator('[name=name]').fill('Проверка браузерного fetch')
        page.get_by_role('button', name='Сохранить').click()
        assert_text(page.locator('#notice'), '6')
        search(page, 'браузерного fetch')
        assert_text(page.locator("#notice"), "Найдено направлений: 1")
        assert_text(page.locator('.card'), 'Проверка браузерного fetch')
        snap(page, 'lab6')
        page.get_by_role('link', name='Редактировать').click()
        page.locator('[name=name]').fill('Новая версия браузерного fetch')
        page.get_by_role('button', name='Сохранить').click()
        assert_text(page.locator('#notice'), '6')
        search(page, 'новая версия')
        assert_text(page.locator("#notice"), "Найдено направлений: 1")
        assert_text(page.locator('.card'), 'Новая версия браузерного fetch')
        page.get_by_role('button', name='Удалить').click()
        assert_text(page.locator('#notice'), 'Направления не найдены')
        timeline['fetch'] = {'origin': API, 'script': '/bundle.js', 'saved': True, 'updated': True, 'deleted': True}
    browser.close()
(OUT / 'browser-checks.json').write_text(json.dumps(timeline, ensure_ascii=False, indent=2) + '\n')
print(json.dumps(timeline, ensure_ascii=False))
