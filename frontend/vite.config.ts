import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

const currentDir = path.dirname(fileURLToPath(import.meta.url));
const rootEnvFile = path.resolve(currentDir, '..', '.env');
const frontendPort = Number(process.env.FRONTEND_PORT || 5173);

export default defineConfig({
  plugins: [react()],
  // Load shared repo-root .env locally when present; fall back to frontend/ in standalone deploys
  envDir: fs.existsSync(rootEnvFile) ? '..' : '.',
  server: {
    host: '0.0.0.0',
    port: frontendPort,
    strictPort: true,
    watch: {
      usePolling: false,
    },
  },
  preview: {
    host: '0.0.0.0',
    port: frontendPort,
    strictPort: true,
  },
});
