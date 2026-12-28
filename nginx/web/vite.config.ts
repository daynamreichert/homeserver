import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';
import { viteSingleFile } from 'vite-plugin-singlefile';

const root = fileURLToPath(new URL('.', import.meta.url));

export default defineConfig(({ mode }) => {
  const known: Record<string, string> = { index: 'index', log: 'log', deploy: 'deploy' };
  const page = known[mode] ?? 'index';
  return {
    root,
    plugins: [viteSingleFile()],
    build: {
      outDir: resolve(root, 'dist'),
      emptyOutDir: page === 'index',
      modulePreload: { polyfill: false },
      rollupOptions: {
        input: resolve(root, `${page}.html`),
      },
    },
  };
});
