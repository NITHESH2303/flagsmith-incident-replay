import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import { resolve } from 'node:path'

export default defineConfig({
  plugins: [vue(), tailwindcss()],
  build: {
    outDir: resolve(__dirname, '../src/incident_replay/static'),
    emptyOutDir: true,
  },
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:18721',
      '/import': 'http://127.0.0.1:18721',
      '/batches': 'http://127.0.0.1:18721',
      '/snapshot-baseline': 'http://127.0.0.1:18721',
      '/health': 'http://127.0.0.1:18721',
    },
  },
})
