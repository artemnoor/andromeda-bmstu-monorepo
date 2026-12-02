import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { basename, extname } from 'node:path';

const stage = process.argv[2] || 'xhr';
const port = stage === 'mock' ? 8083 : stage === 'calculator' ? 8081 : 8085;
const base = new URL(stage === 'mock' ? './dist/mock/' : './web/', import.meta.url);
const types = {
  '.html': 'text/html; charset=utf-8', '.mjs': 'text/javascript; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
  '.json': 'application/json', '.svg': 'image/svg+xml', '.glb': 'model/gltf-binary',
};
createServer(async (request, response) => {
  const route = new URL(request.url, 'http://localhost').pathname;
  const file = route === '/' ? (stage === 'calculator' ? 'calculator.html' : 'index.html') : basename(route);
  const contentType = types[extname(file)];
  if (request.method !== 'GET' || !contentType || (route !== '/' && route !== '/' + file)) {
    response.writeHead(404).end();
    return;
  }
  try {
    const data = await readFile(new URL(file, base));
    response.writeHead(200, { 'Content-Type': contentType }).end(data);
  } catch (error) {
    response.writeHead(error.code === 'ENOENT' ? 404 : 500).end();
  }
}).listen(port, '127.0.0.1', () => console.log(stage + ': http://127.0.0.1:' + port));
