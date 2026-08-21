import axios from 'axios';
import { getToken } from './auth';
import { getWiki } from './wiki';

// no-cache: polling endpoints must revalidate — a cached SPA-fallback response
// for an /api URL would otherwise be replayed by the browser as stale HTML.
export const api = axios.create({ baseURL: '/', headers: { 'Cache-Control': 'no-cache' } });

/** Routes that address wikis explicitly (or span all of them) — no implicit ?wiki=. */
const WIKI_EXEMPT = ['/api/wikis', '/api/bridges', '/api/librarian', '/api/account', '/api/knowledge-products'];

api.interceptors.request.use((cfg) => {
  const token = getToken();
  if (token) cfg.headers.Authorization = `Bearer ${token}`;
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

export interface RecallNode {
  id: string; title?: string; path?: string; kind: Kind; activation: number; step: number; snippet: string;
}
export interface RecallResponse {
  query_id: string; nodes: RecallNode[]; markdown: string;
  trace: Record<string, number>[]; seeds: Record<string, number>;
}
export interface RecallDetail { id: string; text: string; outcome?: string; created_at: number; firing: { note_id: string; activation: number; step: number }[]; }
export interface RecallHistoryItem { id: string; text: string; outcome?: string; created_at: number; }
export interface UploadResult {
  reference_id: string; reference_path: string; original_filename: string;
  created: string[]; appended: string[]; errors: string[]; summary: string;
}

/* -------------------------------------------------------- desktop account */

export type MicrosoftConnectionState = 'disconnected' | 'connecting' | 'pending' | 'connected' | 'error';
export interface AccountConnection {
  server_url: string;
  microsoft: {
    status: MicrosoftConnectionState;
    display_name?: string | null;
    email?: string | null;
    error?: string | null;
  };
}
export interface DeviceLoginStart {
  transaction_id: string; user_code: string; verification_uri: string;
  expires_in: number; interval: number;
}
export interface SafeAccount {
  user_id: string; provider: string; email?: string | null; display_name?: string | null;
}
export type DeviceLoginStatus =
  | { status: 'pending' }
  | { status: 'complete'; session_token: string; account: SafeAccount };

export interface KnowledgeCitation {
  marker: string; provider: string; source_id?: string | null; title?: string | null;
  uri?: string | null; excerpt?: string | null; metadata?: Record<string, unknown>;
}
export interface KnowledgeChatMessage { role: 'user' | 'assistant'; content: string; }
export interface KnowledgeChatResponse {
  id: string; model: 'synapse-knowledge';
  choices: { index: number; message: KnowledgeChatMessage; finish_reason: string }[];
  citations?: KnowledgeCitation[];
}

export type KnowledgeProductStatus = 'active' | 'pending' | 'running' | 'error' | 'cancelled';
export interface KnowledgeProduct {
  product_id: string; destination_wiki_id: string; request: string;
  source_selectors: Record<string, unknown>; desired_views: unknown[];
  update_cadence: string; citation_policy: string; status: KnowledgeProductStatus;
  revision: number; created_at: string; updated_at: string;
}
export interface CreateKnowledgeProductBody {
  request: string; source_selectors: Record<string, unknown>; desired_views: unknown[];
  update_cadence: string; citation_policy: string;
}
export type UpdateKnowledgeProductBody = Partial<CreateKnowledgeProductBody>;

export const API_KEY_SCOPES = [
  'knowledge.read',
  'knowledge.file',
  'knowledge.maintain',
  'knowledge.locate',
  'onedrive.plan',
  'onedrive.approve',
  'onedrive.execute',
] as const;
export type ApiKeyScope = (typeof API_KEY_SCOPES)[number];
export interface ApiKeySummary {
  key_id: string; label?: string | null; scopes: ApiKeyScope[]; created_at: string; revoked_at?: string | null;
}
export interface GeneratedApiKey {
  key_id: string; token: string; label?: string | null; scopes: ApiKeyScope[];
}

/* ------------------------------------------------------------- multi-wiki */

export type SyncType = 'none' | 'local' | 'git' | 's3';
export type SyncState = 'idle' | 'syncing' | 'ok' | 'error';
export interface SyncStatus { state?: SyncState; detail?: string; last_sync_at?: number | string | null; }
export interface WikiSyncConfig {
  path?: string;        // local
  url?: string; branch?: string;   // git
  bucket?: string; prefix?: string; // s3
  push?: boolean;       // git + s3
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
  sync?: { type: SyncType } & WikiSyncConfig;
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
export interface LibrarianWorkerInfo {
  wiki_id: string;
  agent: string;
  state: 'idle' | 'working';
  task: { id: string; task_type: string; note_ids: string[]; claimed_at: number } | null;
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
  workers: LibrarianWorkerInfo[];
  active: LibrarianActiveTask[];
  recent: LibrarianRecentTask[];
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
  recall: (query: string) => api.post<RecallResponse>('/api/recall', { query }).then((r) => r.data),
  recalls: () => api.get<{ recalls: RecallHistoryItem[] }>('/api/recalls').then((r) => r.data.recalls),
  recallDetail: (id: string) => api.get<RecallDetail>(`/api/recall/${id}`).then((r) => r.data),
  setOutcome: (id: string, outcome: string) => api.post(`/api/recall/${id}/outcome`, { outcome }).then((r) => r.data),
  upload: (file: File) => {
    const fd = new FormData();
    fd.append('file', file);
    return api.post<UploadResult>('/api/upload', fd).then((r) => r.data);
  },

  /* desktop account and Microsoft device login */
  accountConnection: () => api.get<AccountConnection>('/api/account/connection').then((r) => r.data),
  startMicrosoftLogin: () => api.post<DeviceLoginStart>('/api/account/microsoft/device-login').then((r) => r.data),
  pollMicrosoftLogin: (transactionId: string) =>
    api.get<DeviceLoginStatus>(`/api/account/microsoft/device-login/${encodeURIComponent(transactionId)}`).then((r) => r.data),
  logout: () => api.post('/api/account/logout').then(() => undefined),

  /* OpenAI-compatible, read-only knowledge agent */
  knowledgeChat: (messages: KnowledgeChatMessage[]) =>
    api.post<KnowledgeChatResponse>('/v1/chat/completions', {
      model: 'synapse-knowledge', messages, stream: false,
    }).then((r) => r.data),

  /* maintained knowledge products */
  knowledgeProducts: () => api.get<KnowledgeProduct[]>('/api/knowledge-products').then((r) => r.data),
  createKnowledgeProduct: (body: CreateKnowledgeProductBody) =>
    api.post<KnowledgeProduct>('/api/knowledge-products', body).then((r) => r.data),
  updateKnowledgeProduct: (productId: string, body: UpdateKnowledgeProductBody) =>
    api.patch<KnowledgeProduct>(`/api/knowledge-products/${encodeURIComponent(productId)}`, body).then((r) => r.data),
  cancelKnowledgeProduct: (productId: string) =>
    api.post<KnowledgeProduct>(`/api/knowledge-products/${encodeURIComponent(productId)}/cancel`).then((r) => r.data),

  /* API key metadata and one-time creation response */
  apiKeys: () => api.get<ApiKeySummary[]>('/api/account/api-keys').then((r) => r.data),
  createApiKey: (body: { label: string; scopes: ApiKeyScope[] }) =>
    api.post<GeneratedApiKey>('/api/account/api-keys', body).then((r) => r.data),
  revokeApiKey: (keyId: string) =>
    api.delete(`/api/account/api-keys/${encodeURIComponent(keyId)}`).then(() => undefined),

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
};

export function mcpSnippet(): string {
  const origin = typeof window !== 'undefined' ? window.location.origin : 'http://localhost:8765';
  return JSON.stringify(
    { mcpServers: { synapse: { url: `${origin}/mcp`, headers: { Authorization: 'Bearer <session credential>' } } } },
    null,
    2,
  );
}
