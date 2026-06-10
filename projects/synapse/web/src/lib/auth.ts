const KEY = 'synapse_token';

export function getToken(): string {
  return localStorage.getItem(KEY) || 'change-me-local-token';
}

export function setToken(token: string): void {
  localStorage.setItem(KEY, token);
}
