import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

const backend = process.env.SYNAPSE_BACKEND || 'http://localhost:8765';

export default defineConfig({
  plugins: [react()],
  build: { outDir: 'dist' },
  server: {
    port: 5174,
    proxy: {
      '/api': { target: backend, changeOrigin: true },
      '/files': { target: backend, changeOrigin: true },
      '/mcp': { target: backend, changeOrigin: true },
    },
  },
});
