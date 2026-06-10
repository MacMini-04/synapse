import { useSyncExternalStore } from 'react';

const KEY = 'synapse_wiki';
const EVT = 'synapse:wiki';

export const DEFAULT_WIKI = 'default';

export function getWiki(): string {
  try {
    return localStorage.getItem(KEY) || DEFAULT_WIKI;
  } catch {
    return DEFAULT_WIKI;
  }
}

export function setWiki(id: string): void {
  try {
    localStorage.setItem(KEY, id);
  } catch {
    /* private mode — in-memory only */
  }
  window.dispatchEvent(new Event(EVT));
}

function subscribe(cb: () => void): () => void {
  window.addEventListener(EVT, cb);
  window.addEventListener('storage', cb);
  return () => {
    window.removeEventListener(EVT, cb);
    window.removeEventListener('storage', cb);
  };
}

/** Reactive hook — re-renders when the active cluster changes anywhere in the app. */
export function useWiki(): string {
  return useSyncExternalStore(subscribe, getWiki);
}
