import { createServer } from 'node:http';
import { copyFile, mkdir, readFile, rename, writeFile } from 'node:fs/promises';
import { basename } from 'node:path';
import { fileURLToPath } from 'node:url';

const home = new URL('../', import.meta.url);
const runtimeDirectory = new URL('./.runtime/', home);
const database = process.env.PROGRAMS_FILE || fileURLToPath(new URL('programs.json', runtimeDirectory));
const temporaryDatabase = database + '.tmp';
const seed = new URL('./web/programs.json', home);
const frontend = new URL('./dist/fetch/', home);
const allowOrigin = process.env.ALLOW_ORIGIN;
const port = Number(process.env.PORT || 8084);
await mkdir(runtimeDirectory, { recursive: true });
try { await readFile(database); }
catch (error) {
  if (error.code !== 'ENOENT') throw error;
  await copyFile(seed, database);
}
const initial = JSON.parse(await readFile(database, 'utf8'));
let programsState = Array.isArray(initial)
  ? { programs: initial, nextId: Math.max(0, ...initial.map((p) => p.id)) + 1 }
  : initial;
let pendingWrite = Promise.resolve();

function json(response, status, data) {
  response.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' });
  response.end(status === 204 ? undefined : JSON.stringify(data));
}

async function parseProgram(request) {
  let body = '';
  for await (const chunk of request.setEncoding('utf8')) {
    body += chunk;
    if (Buffer.byteLength(body) > 16384) throw Object.assign(new Error('Слишком большой запрос'), { status: 413 });
  }
  let input;
  try { input = JSON.parse(body); }
  catch { throw Object.assign(new Error('Некорректный JSON'), { status: 400 }); }
  if (!input || typeof input !== 'object' || typeof input.code !== 'string'
      || !/^\d{2}\.\d{2}\.\d{2}$/.test(input.code.trim()) || typeof input.name !== 'string'
      || !input.name.trim() || input.name.length > 200
      || (input.description !== undefined && typeof input.description !== 'string')
      || (input.courses !== undefined && (!Array.isArray(input.courses) || input.courses.some((course) => typeof course !== 'string')))) {
    throw Object.assign(new Error('Введите код в формате 09.03.04 и название направления'), { status: 400 });
  }
  return { code: input.code.trim(), name: input.name.trim(), description: input.description || '', courses: input.courses || [] };
}

function mutatePrograms(update) {
  const operation = pendingWrite.then(async () => {
    const next = structuredClone(programsState);
    const result = update(next);
    if (result.status < 400) {
      await writeFile(temporaryDatabase, JSON.stringify(next, null, 2) + '\n');
      await rename(temporaryDatabase, database);
      programsState = next;
    }
    return result;
  });
  pendingWrite = operation.catch(() => {});
  return operation;
}

const notFound = { error: 'Направление не найдено' };
const assets = new Map([
  ['index.html', 'text/html; charset=utf-8'], ['bundle.js', 'text/javascript; charset=utf-8'],
  ['style.css', 'text/css; charset=utf-8'],
]);

createServer(async (request, response) => {
  try {
    const url = new URL(request.url, 'http://localhost');
    const route = /^\/api\/programs(?:\/(\d+))?$/.exec(url.pathname);
    if (!route) {
      const file = url.pathname === '/' ? 'index.html' : basename(url.pathname);
      if (request.method !== 'GET' || (url.pathname !== '/' && url.pathname !== '/' + file) || !assets.has(file)) {
        return json(response, 404, { error: 'Маршрут не найден' });
      }
      const data = await readFile(new URL(file, frontend)).catch((error) => {
        if (error.code === 'ENOENT') return null;
        throw error;
      });
      if (!data) return json(response, 404, { error: 'Сначала выполните npm run build' });
      response.writeHead(200, { 'Content-Type': assets.get(file) });
      return response.end(data);
    }
    if (allowOrigin && request.headers.origin === allowOrigin) {
      response.setHeader('Access-Control-Allow-Origin', allowOrigin);
      response.setHeader('Vary', 'Origin');
    }

    const id = route[1] ? Number(route[1]) : null;
    const method = request.method;
    if (method === 'GET') {
      if (id !== null) {
        const program = programsState.programs.find((item) => item.id === id);
        return program ? json(response, 200, program) : json(response, 404, notFound);
      }
      const query = (url.searchParams.get('q') || '').trim().toLowerCase();
      return json(response, 200, programsState.programs.filter(
        (program) => (program.name + ' ' + program.code).toLowerCase().includes(query),
      ));
    }
    const known = id === null ? method === 'POST' : ['PUT', 'DELETE'].includes(method);
    if (!known) {
      response.setHeader('Allow', id === null ? 'GET, POST' : 'GET, PUT, DELETE');
      return json(response, 405, { error: 'Метод недоступен для этого маршрута' });
    }
    const program = method === 'DELETE' ? null : await parseProgram(request);
    const result = await mutatePrograms((next) => {
      if (method === 'POST') {
        const created = { ...program, id: next.nextId++ };
        next.programs.push(created);
        return { status: 201, data: created };
      }
      const index = next.programs.findIndex((item) => item.id === id);
      if (index === -1) return { status: 404, data: notFound };
      if (method === 'DELETE') {
        next.programs.splice(index, 1);
        return { status: 204 };
      }
      const edited = { ...next.programs[index], ...program, id };
      next.programs[index] = edited;
      return { status: 200, data: edited };
    });
    if (result.status === 201) response.setHeader('Location', '/api/programs/' + result.data.id);
    return json(response, result.status, result.data);
  } catch (error) {
    if (!error.status) console.error(error);
    if (!response.headersSent) json(response, error.status || 500, { error: error.status ? error.message : 'Ошибка сервера' });
  }
}).listen(port, '127.0.0.1', () => console.log('API: http://127.0.0.1:' + port));
