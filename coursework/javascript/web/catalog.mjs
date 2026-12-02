import { haveSameProgramCodes, mergeProgramFields } from './algorithms.mjs';

const content = document.querySelector('#content');
const notice = document.querySelector('#notice');
const title = document.querySelector('#title');
const api = '/api/programs';
const stage = globalThis.ANDROMEDA_STAGE || 'xhr';
const params = new URLSearchParams(location.search);
const programId = params.get('id');
const editor = params.get('edit');
const homework = stage === 'mock' && params.get('hw') === '1';
let mockPrograms;

function el(tag, value, attrs = {}) {
  const element = document.createElement(tag);
  element.textContent = value;
  for (const [key, attr] of Object.entries(attrs)) element.setAttribute(key, attr);
  return element;
}

function xhrGet(url) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open('GET', url);
    request.responseType = 'json';
    request.onload = () => {
      if (request.status >= 200 && request.status < 300) resolve(request.response);
      else reject(new Error(request.response?.error || ('HTTP ' + request.status)));
    };
    request.onerror = () => reject(new Error('XHR недоступен. Проверьте сервер и настройки CORS.'));
    request.send();
  });
}

async function programRequest(path, options) {
  if (stage === 'mock') {
    const url = new URL(path, location.origin);
    const id = url.pathname.split('/')[3];
    if (id) {
      const program = mockPrograms.find((item) => String(item.id) === id);
      if (!program) throw new Error('Направление не найдено');
      return program;
    }
    const filter = (url.searchParams.get('q') || '').toLowerCase();
    return mockPrograms.filter((program) => (program.name + ' ' + program.code).toLowerCase().includes(filter));
  }
  if (stage === 'xhr') return xhrGet('http://127.0.0.1:8084' + path);
  const response = await fetch(path, options);
  const data = response.status === 204 ? null : await response.json();
  if (!response.ok) throw new Error(data?.error || ('HTTP ' + response.status));
  return data;
}

function button(label, click) {
  const item = el('button', label, { type: 'button' });
  item.addEventListener('click', click);
  return item;
}

function link(label, href) {
  return el('a', label, { href, class: 'action' });
}

function showError(error) { notice.textContent = error.message; }

async function renderCatalog() {
  title.textContent = 'Направления подготовки';
  const search = el('input', '', { 'aria-label': 'Код или название', placeholder: 'Код или название' });
  const filters = el('form', '', { class: 'bar' });
  filters.append(search, el('button', 'Найти', { type: 'submit' }));
  const grid = el('div', '', { class: 'grid' });
  content.append(filters, grid);

  if (stage === 'mock') {
    filters.append(button('Копировать первую карточку', async () => {
      const first = mockPrograms[0];
      if (!first) return;
      const id = Math.max(...mockPrograms.map((item) => item.id)) + 1;
      mockPrograms.push({ ...first, id, name: first.name + ' (копия)' });
      sessionStorage.setItem('andromeda-mock-programs', JSON.stringify(mockPrograms));
      await showPrograms();
    }));
    if (homework) showHomeworkCatalog();
  } else {
    filters.append(link('Добавить направление', '/?edit=new'));
  }

  async function showPrograms() {
    notice.textContent = '';
    try {
      const programs = await programRequest(api + '?q=' + encodeURIComponent(search.value.trim()));
      grid.replaceChildren();
      notice.textContent = programs.length ? ('Найдено направлений: ' + programs.length) : 'Направления не найдены';
      for (const program of programs) {
        const card = el('article', '', { class: 'panel card' });
        const controls = el('div', '', { class: 'bar' });
        controls.append(link('Подробнее', '/?id=' + program.id + (homework ? '&hw=1' : '')));
        if (stage !== 'mock') controls.append(link('Редактировать', '/?edit=' + program.id));
        if (stage !== 'xhr') {
          controls.append(button('Удалить', async () => {
            try {
              if (stage === 'mock') {
                mockPrograms = mockPrograms.filter((item) => item.id !== program.id);
                sessionStorage.setItem('andromeda-mock-programs', JSON.stringify(mockPrograms));
              } else {
                await programRequest(api + '/' + program.id, { method: 'DELETE' });
              }
              await showPrograms();
            } catch (error) { showError(error); }
          }));
        }
        card.append(el('p', program.code, { class: 'meta' }), el('h2', program.name), controls);
        grid.append(card);
      }
    } catch (error) { showError(error); }
  }
  filters.addEventListener('submit', (event) => {
    event.preventDefault();
    void showPrograms();
  });
  await showPrograms();
}

function showHomeworkCatalog() {
  const panel = el('section', '', { class: 'panel' });
  const first = el('input', '', { 'aria-label': 'Исходный список кодов' });
  const second = el('input', '', { 'aria-label': 'Проверяемый список кодов' });
  first.value = '09.03.01,09.03.02,09.03.01';
  second.value = '09.03.02,09.03.01,09.03.01';
  const result = el('output', '', { id: 'code-result' });
  const codeList = (value) => value.split(',').map((code) => code.trim()).filter(Boolean);
  panel.append(el('h2', 'Сравнение списков направлений'), first, second,
    button('Сравнить', () => {
      result.textContent = haveSameProgramCodes(codeList(first.value), codeList(second.value))
        ? ' Наборы совпадают' : ' Наборы различаются';
    }), result);
  content.prepend(panel);
}

async function renderDetails() {
  const program = await programRequest(api + '/' + programId);
  title.textContent = program.name;
  const fields = homework ? mergeProgramFields(program, {
    qualification: 'Бакалавриат',
    code: 'резервный код',
  }) : program;
  const card = el('article', '', { class: 'panel' });
  if (globalThis.ANDROMEDA_HAS_3D !== false && homework) {
    const media = el('div', '', { class: 'college-media' });
    const model = el('div', '', { id: 'model', 'aria-label': 'Учебная трёхмерная модель корпуса' });
    media.append(el('img', '', { src: '/campus.svg', alt: 'Схема учебного корпуса' }), model);
    card.append(media);
    void import('./model.mjs').then(({ showCampus }) => showCampus(model)).catch((error) => {
      model.textContent = 'Модель недоступна: ' + error.message;
    });
  }
  card.append(el('p', [fields.code, fields.qualification].filter(Boolean).join(' · ')),
    el('p', fields.description));
  const disciplines = el('ul', '');
  for (const course of fields.courses || []) disciplines.append(el('li', course));
  card.append(disciplines, link('К списку', homework ? '/?hw=1' : '/'));
  content.append(card);
}

async function renderEditor() {
  title.textContent = editor === 'new' ? 'Добавление направления' : 'Редактирование направления';
  const program = editor === 'new' ? {} : await programRequest(api + '/' + editor);
  const form = el('form', '', { class: 'panel' });
  for (const [key, label] of [['code', 'Код'], ['name', 'Название'], ['description', 'Описание']]) {
    const labelElement = el('label', label);
    const field = el(key === 'description' ? 'textarea' : 'input', '', { name: key });
    field.value = program[key] || '';
    field.required = key !== 'description';
    labelElement.append(field);
    form.append(labelElement);
  }
  if (stage === 'fetch') form.append(el('button', 'Сохранить', { type: 'submit', class: 'primary' }));
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (stage !== 'fetch') return;
    const payload = { ...Object.fromEntries(new FormData(form)), courses: program.courses || [] };
    try {
      await programRequest(editor === 'new' ? api : api + '/' + editor, {
        method: editor === 'new' ? 'POST' : 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      location.href = '/';
    } catch (error) { showError(error); }
  });
  content.append(form);
}

async function main() {
  document.querySelector('#mode').textContent = {
    mock: homework ? 'Домашнее задание · коллекции и 3D' : 'Лабораторная работа №3 · mock-данные',
    xhr: 'Лабораторная работа №5 · XMLHttpRequest',
    fetch: 'Лабораторная работа №6 · fetch',
  }[stage];
  if (stage === 'mock') {
    mockPrograms = JSON.parse(sessionStorage.getItem('andromeda-mock-programs') || 'null')
      ?? await fetch('/programs.json').then((response) => response.json());
    if (homework) document.querySelector('nav a').href = '/?hw=1';
  }
  if (editor) await renderEditor();
  else if (programId) await renderDetails();
  else await renderCatalog();
}
main().catch(showError);
