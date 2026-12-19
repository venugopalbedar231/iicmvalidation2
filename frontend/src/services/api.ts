const configuredBaseUrl = (import.meta.env.VITE_API_BASE_URL ?? '').trim();
const rawBaseUrl =
  configuredBaseUrl || (import.meta.env.DEV ? 'http://localhost:8000' : '');

export const API_BASE_URL = rawBaseUrl.replace(/\/+$/, '');

export async function apiGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const response = await fetch(`${API_BASE_URL}${normalizedPath}`, {
    method: 'GET',
    headers: {
      Accept: 'application/json',
    },
    signal,
  });

  if (!response.ok) {
    throw new Error(`API request failed (${response.status} ${response.statusText})`);
  }

  return (await response.json()) as T;
}
