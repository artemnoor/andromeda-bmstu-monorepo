import { build } from 'esbuild';
import { cp, mkdir, readFile, writeFile } from 'node:fs/promises';

const stage = process.argv[2] || 'fetch';
if (!['mock', 'fetch'].includes(stage)) throw new Error('Допустимые режимы сборки: mock, fetch');
const output = 'dist/' + stage;
await mkdir(output, { recursive: true });
await build({
  entryPoints: ['web/catalog.mjs'],
  outfile: output + '/bundle.js',
  bundle: true,
  minify: true,
  sourcemap: false,
  legalComments: 'inline',
  define: {
    'globalThis.ANDROMEDA_STAGE': JSON.stringify(stage),
    'globalThis.ANDROMEDA_HAS_3D': String(stage === 'mock'),
  },
});
const html = await readFile('web/index.html', 'utf8');
await writeFile(output + '/index.html', html.replace('/catalog.mjs', '/bundle.js'));
const files = stage === 'mock' ? ['style.css', 'programs.json', 'campus.svg', 'campus.glb'] : ['style.css'];
await Promise.all(files.map((file) => cp('web/' + file, output + '/' + file)));
console.log('Build: ' + output);
