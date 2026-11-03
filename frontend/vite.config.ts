import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

// The app calls a relative /api (src/api.ts); the dev and preview servers forward it to
// the FastAPI backend. Point at another port with e.g.
// TWITTERTOOLS_API_URL=http://127.0.0.1:8011 npm run dev   (port 8000 may be taken).
// loadEnv reads only TWITTERTOOLS_* here, and only into this config, never the bundle.
// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'TWITTERTOOLS_')
  const proxy = {
    '/api': { target: env.TWITTERTOOLS_API_URL ?? 'http://127.0.0.1:8000', changeOrigin: true },
  }
  return {
    plugins: [react()],
    server: { proxy },
    preview: { proxy },
  }
})
