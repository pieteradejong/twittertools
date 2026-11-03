/*
 * The one HTTP client for the backend (ROADMAP I.3).
 *
 * Paths are relative to /api, e.g. api.get('/profile'). In development Vite proxies
 * /api to the FastAPI backend (vite.config.ts; TWITTERTOOLS_API_URL picks the target,
 * default http://127.0.0.1:8000), so no component knows the backend's host or port.
 */
import axios from 'axios';

export const api = axios.create({ baseURL: '/api' });
