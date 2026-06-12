import axios from 'axios';
import { getToken } from './auth';
import { getWiki } from './wiki';

// no-cache: polling endpoints must revalidate — a cached SPA-fallback response
// for an /api URL would otherwise be replayed by the browser as stale HTML.
export const api = axios.create({ baseURL: '/', headers: { 'Cache-Control': 'no-cache' } });

/** Routes that address wikis explicitly (or span all of them) — no implicit ?wiki=. */
const WIKI_EXEMPT = ['/api/wikis', '/api/bridges', '/api/librarian', '/api/events'];

api.interceptors.request.use((cfg) => {
  cfg.headers.Authorization = `Bearer ${getToken()}`;
  const url = cfg.url || '';
  if (url.startsWith('/api') && !WIKI_EXEMPT.some((p) => url.startsWith(p))) {
    const params: Record<string, unknown> = (cfg.params = cfg.params ?? {});
    if (params.wiki == null) params.wiki = getWiki();
  }
  return cfg;
});

export interface Stats { notes: number; references: number; synapses: number; recalls: number; }
export type Kind = 'note' | 'reference';
export type EdgeType = 'link' | 'tag' | 'semantic' | 'learned' | 'bridge';

export interface GraphNode {
  id: string; label: string; kind: Kind | 'index'; degree: number; tags: string[];
  /** present in the merged (?wiki=__all__) graph */
  wiki?: string; note_id?: string;
  source_ref?: string;
  image_url?: string;
}
export interface GraphEdge { source: string; target: string; weight: number; type: EdgeType; }
export interface GraphData { nodes: GraphNode[]; edges: GraphEdge[]; }

export interface NoteSummary { id: string; title?: string; path: string; kind: Kind; tags: string[]; degree: number; }
export interface NoteNeighbor { source: string; target: string; weight: number; type: EdgeType; }
export interface Note {
  id: string; path: string; title?: string; tags: string[]; kind: Kind;
  source_ref?: string; content: string; neighbors: NoteNeighbor[];
}

export interface RecallSource {
  ref_id: string;
  original_name: string;
  source_path?: string | null;
  download_url: string;
  reference_note?: string | null;  // note id of refs/{ref_id}.md
}
export interface RecallNode {
  id: string; title?: string; path?: string; kind: Kind | 'index'; activation: number; step: number; snippet: string;
  sources?: RecallSource[];
}
export interface RecallResponse {
  query_id: string; nodes: RecallNode[]; markdown: string;
  trace: Record<string, number>[]; seeds: Record<string, number>;
  scope?: 'local' | 'constellation';
}
export interface RecallDetail { id: string; text: string; outcome?: string; created_at: number; firing: { note_id: string; activation: number; step: number }[]; }
export interface RecallHistoryItem { id: string; text: string; outcome?: string; created_at: number; }
export interface UploadResult {
  reference_id: string; reference_path: string; original_filename: string;
  created: string[]; appended: string[]; errors: string[]; summary: string;
}

/* ------------------------------------------------------------- multi-wiki */

export type SyncType = 'none' | 'local' | 'git' | 's3';
export type SyncState = 'idle' | 'syncing' | 'ok' | 'error';
export interface SyncStatus { state?: SyncState; detail?: string; last_sync_at?: number | string | null; }
export type SyncMode = 'vault' | 'source';
export interface WikiSyncConfig {
  path?: string;        // local
  url?: string; branch?: string;   // git
  bucket?: string; prefix?: string; // s3
  push?: boolean;       // git + s3 (always false in source mode)
  mode?: SyncMode;      // "source": raw files become references + agent-extracted file notes
  include?: string[];   // source-mode glob filters
  exclude?: string[];
}
export interface Wiki {
  id: string;
  name: string;
  color: string;
  sync_type: SyncType;
  sync_config: WikiSyncConfig;
  sync_status: SyncStatus;
  created_at: number;
  stats: { notes: number; synapses: number };
}
export interface CreateWikiBody {
  id?: string;
  name: string;
  color?: string;
  sync?: { type: SyncType; mode?: SyncMode; include?: string[]; exclude?: string[] } & WikiSyncConfig;
}

export interface Bridge {
  id: string;
  from_wiki: string; from_note: string;
  to_wiki: string; to_note: string;
  weight: number;
}

export type LibrarianStatus = 'pending' | 'claimed' | 'done' | 'failed';
export interface LibrarianTask {
  id: string;
  wiki_id: string;
  task_type: string;
  payload?: Record<string, unknown> | null;
  status: LibrarianStatus;
  claimed_by?: string | null;
  created_at: number;
  completed_at?: number | null;
  error?: string | null;
}
export interface LibrarianQueue {
  tasks: LibrarianTask[];
  counts: Record<LibrarianStatus, number>;
}
export interface LibrarianAgent {
  agent: string; wiki_id: string; task_type: string; task_id: string; claimed_at: number;
}
export interface LibrarianActiveTask {
  task_id: string; wiki_id: string; task_type: string; agent: string;
  note_ids: string[]; claimed_at: number;
}
export interface LibrarianRecentTask {
  task_id: string; wiki_id: string; task_type: string;
  note_ids: string[]; status: 'done' | 'failed'; completed_at: number;
}
export interface LibrarianActivity {
  agents: LibrarianAgent[];
  active: LibrarianActiveTask[];
  recent: LibrarianRecentTask[];
}

/* ---------------------------------------------------------------- events */

export type EventKind =
  | 'file_ingested' | 'file_updated' | 'file_removed'
  | 'note_created' | 'note_updated' | 'note_deleted'
  | 'index_updated' | 'task_queued' | 'task_claimed'
  | 'task_completed' | 'task_failed' | 'bridge_created'
  | 'wiki_created' | 'wiki_deleted' | 'sync_started'
  | 'sync_finished' | 'digest_written' | 'curation_written';

export interface SynapseEvent {
  id: number;
  ts: number;                      // unix seconds
  wiki_id: string;
  kind: EventKind | string;        // forward-compatible with new kinds
  actor: string;                   // "server" | "agent:{name}"
  subject?: string | null;
  line: string;
  meta?: Record<string, unknown> | null;
}
export interface EventsResponse { events: SynapseEvent[]; last_id: number; }

export interface LibrarianHelp {
  task_types: Record<string, { payload: Record<string, unknown>; result: Record<string, unknown>; example: Record<string, unknown> }>;
  auth: Record<string, unknown>;
  endpoints: Record<string, string>;
}

export const API = {
  stats: () => api.get<Stats>('/api/stats').then((r) => r.data),
  /** Pass `'__all__'` for the merged cross-cluster graph (bridge edges included). */
  graph: (wiki?: string) =>
    api.get<GraphData>('/api/graph', wiki ? { params: { wiki } } : undefined).then((r) => r.data),
  notes: () => api.get<NoteSummary[]>('/api/notes').then((r) => r.data),
  note: (id: string, wiki?: string) =>
    api.get<Note>(`/api/notes/${id}`, wiki ? { params: { wiki } } : undefined).then((r) => r.data),
  updateNote: (id: string, content: string) => api.put<Note>(`/api/notes/${id}`, { content }).then((r) => r.data),
  createNote: (path: string, content: string) => api.post<Note>('/api/notes', { path, content }).then((r) => r.data),
  deleteNote: (id: string) => api.delete(`/api/notes/${id}`),
  recall: (query: string, scope: 'auto' | 'local' | 'all' = 'auto') =>
    api.post<RecallResponse>('/api/recall', { query, scope }).then((r) => r.data),
  recalls: () => api.get<{ recalls: RecallHistoryItem[] }>('/api/recalls').then((r) => r.data.recalls),
  recallDetail: (id: string) => api.get<RecallDetail>(`/api/recall/${id}`).then((r) => r.data),
  setOutcome: (id: string, outcome: string) => api.post(`/api/recall/${id}/outcome`, { outcome }).then((r) => r.data),
  upload: (file: File) => {
    const fd = new FormData();
    fd.append('file', file);
    return api.post<UploadResult>('/api/upload', fd).then((r) => r.data);
  },

  /* clusters */
  wikis: () => api.get<Wiki[]>('/api/wikis').then((r) => r.data),
  createWiki: (body: CreateWikiBody) => api.post<Wiki>('/api/wikis', body).then((r) => r.data),
  deleteWiki: (id: string) => api.delete(`/api/wikis/${encodeURIComponent(id)}`).then(() => undefined),
  syncWiki: (id: string) => api.post<Wiki>(`/api/wikis/${encodeURIComponent(id)}/sync`).then((r) => r.data),

  /* bridges */
  bridges: (wiki: string) => api.get<Bridge[]>('/api/bridges', { params: { wiki } }).then((r) => r.data),
  createBridge: (b: { from_wiki: string; from_note: string; to_wiki: string; to_note: string; weight?: number }) =>
    api.post<Bridge>('/api/bridges', b).then((r) => r.data),
  deleteBridge: (id: string) => api.delete(`/api/bridges/${encodeURIComponent(id)}`).then(() => undefined),

  /* librarian */
  librarianQueue: (wiki: string) =>
    api.get<LibrarianQueue>('/api/librarian/queue', { params: { wiki } }).then((r) => r.data),
  librarianActivity: () =>
    api.get<LibrarianActivity>('/api/librarian/activity').then((r) => r.data),
  createLibrarianTask: (t: { wiki_id?: string; task_type: string; payload: unknown }) =>
    api.post<LibrarianTask>('/api/librarian/tasks', t).then((r) => r.data),
  getLibrarianHelp: () =>
    api.get<LibrarianHelp>('/api/librarian/help').then((r) => r.data),

  /* events */
  getEvents: (params: { wiki?: string; kinds?: string; since_id?: number; limit?: number }) =>
    api.get<EventsResponse>('/api/events', { params }).then((r) => r.data),
};

export function mcpSnippet(): string {
  const origin = typeof window !== 'undefined' ? window.location.origin : 'http://localhost:8765';
  return JSON.stringify(
    { mcpServers: { synapse: { url: `${origin}/mcp`, headers: { Authorization: `Bearer ${getToken()}` } } } },
    null,
    2,
  );
}
