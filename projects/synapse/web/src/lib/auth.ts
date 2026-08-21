export interface SessionCredentialProvider {
  /** Return the current desktop session credential, or null when signed out. */
  getAccessToken(): string | null;
}

let inMemoryToken: string | null = null;

const inMemoryProvider: SessionCredentialProvider = {
  getAccessToken: () => inMemoryToken,
};

let provider: SessionCredentialProvider = inMemoryProvider;

/**
 * Desktop shells can inject a keychain-backed/session-bound provider at startup.
 * The web UI deliberately does not read credentials from browser persistence.
 */
export function configureSessionCredentialProvider(next: SessionCredentialProvider): void {
  provider = next;
}

export function getToken(): string {
  return provider.getAccessToken() ?? '';
}

/** In-memory compatibility hook for local development; never persists a secret. */
export function setToken(token: string | null): void {
  inMemoryToken = token;
  provider = inMemoryProvider;
}
