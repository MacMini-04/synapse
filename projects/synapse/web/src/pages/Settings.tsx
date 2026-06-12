import { useState, type CSSProperties, type FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { getToken, setToken } from '../lib/auth';
import { API, mcpSnippet, type CreateWikiBody, type SyncMode, type SyncType, type Wiki } from '../lib/api';
import { DEFAULT_WIKI, setWiki as activateWiki, useWiki } from '../lib/wiki';
import { setTheme, useTheme } from '../lib/theme';
import { timeAgo } from '../lib/time';
import { SkeletonLines } from '../components/Skeletons';

function origin() {
  return typeof window !== 'undefined' ? window.location.origin : 'http://localhost:8765';
}

const PALETTE = ['#3dbaaa', '#d4a843', '#9b7fd4', '#5fb88a', '#58a6ff', '#c76a5c'];

function slugify(s: string): string {
  return s
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 40);
}

/* ----------------------------------------------------------- clusters */

function SyncReadout({ w, busy }: { w: Wiki; busy: boolean }) {
  const st = w.sync_status || {};
  const state = busy ? 'syncing' : st.state;
  return (
    <div className="cluster-sync mono">
      {w.sync_type === 'none' ? (
        <span className="muted">unsynced</span>
      ) : (
        <>
          <span className={`sync-light ${state || 'idle'}`} aria-hidden="true" />
          <span className="muted">{w.sync_type}</span>
          <span className="muted dimmer">· {state === 'syncing' ? 'syncing…' : timeAgo(st.last_sync_at)}</span>
        </>
      )}
      {state === 'error' && st.detail && (
        <div className="sync-err" title={st.detail}>{st.detail}</div>
      )}
    </div>
  );
}

function ClustersCard() {
  const qc = useQueryClient();
  const active = useWiki();
  const { data: wikis, isLoading } = useQuery({ queryKey: ['wikis'], queryFn: API.wikis, refetchInterval: 8000 });
  const [confirmId, setConfirmId] = useState<string | null>(null);

  const sync = useMutation({
    mutationFn: (id: string) => API.syncWiki(id),
    onSettled: () => qc.invalidateQueries({ queryKey: ['wikis'] }),
  });
  const del = useMutation({
    mutationFn: (id: string) => API.deleteWiki(id),
    onSuccess: (_r, id) => {
      if (id === active) activateWiki(DEFAULT_WIKI);
      setConfirmId(null);
      qc.invalidateQueries();
    },
  });

  function activate(id: string) {
    if (id === active) return;
    activateWiki(id);
    qc.invalidateQueries();
  }

  function armDelete(id: string) {
    setConfirmId(id);
    window.setTimeout(() => setConfirmId((c) => (c === id ? null : c)), 4000);
  }

  return (
    <div className="card rise" style={{ animationDelay: '0.1s' }}>
      <h3>Clusters</h3>
      <p className="muted" style={{ marginTop: 0 }}>
        Each cluster is an isolated network — its own neurons, synapses and learned weights.
        The active cluster is what every page (and agent call without <code>?wiki=</code>) sees.
      </p>
      {isLoading && <SkeletonLines rows={3} />}
      <div className="col" style={{ gap: 10 }}>
        {wikis?.map((w) => {
          const busy = (sync.isPending && sync.variables === w.id) || w.sync_status?.state === 'syncing';
          return (
            <div
              className={`cluster-row ${w.id === active ? 'active' : ''}`}
              key={w.id}
              style={{ '--cluster-color': w.color || '#3dbaaa' } as CSSProperties}
            >
              <div className="cluster-id">
                <div className="cluster-name">
                  {w.name}
                  {w.id === active && <span className="active-tag">active</span>}
                </div>
                <div className="mono muted" style={{ fontSize: 11 }}>{w.id}</div>
              </div>
              <div className="cluster-stats mono">
                <b>{w.stats?.notes ?? 0}</b> neurons <span className="dimmer">·</span> <b>{w.stats?.synapses ?? 0}</b> synapses
              </div>
              <SyncReadout w={w} busy={busy} />
              <div className="controls cluster-actions">
                {w.id !== active && (
                  <button className="ghost" onClick={() => activate(w.id)}>switch</button>
                )}
                {w.sync_type !== 'none' && (
                  <button className="ghost" disabled={busy} onClick={() => sync.mutate(w.id)}>
                    {busy ? 'syncing…' : 'sync now'}
                  </button>
                )}
                {w.id !== DEFAULT_WIKI &&
                  (confirmId === w.id ? (
                    <button className="danger" disabled={del.isPending} onClick={() => del.mutate(w.id)}>
                      confirm delete
                    </button>
                  ) : (
                    <button className="ghost dim" onClick={() => armDelete(w.id)}>delete</button>
                  ))}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function CreateClusterCard() {
  const qc = useQueryClient();
  const [name, setName] = useState('');
  const [id, setId] = useState('');
  const [idTouched, setIdTouched] = useState(false);
  const [color, setColor] = useState(PALETTE[0]);
  const [syncType, setSyncType] = useState<SyncType>('none');
  const [mode, setMode] = useState<SyncMode>('vault');
  const [include, setInclude] = useState('');
  const [exclude, setExclude] = useState('');
  const [path, setPath] = useState('');
  const [url, setUrl] = useState('');
  const [branch, setBranch] = useState('');
  const [bucket, setBucket] = useState('');
  const [prefix, setPrefix] = useState('');
  const [push, setPush] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const slug = idTouched ? slugify(id) : slugify(name);
  const sourceMode = syncType !== 'none' && mode === 'source';

  const create = useMutation({
    mutationFn: (body: CreateWikiBody) => API.createWiki(body),
    onSuccess: () => {
      setName(''); setId(''); setIdTouched(false);
      setPath(''); setUrl(''); setBranch(''); setBucket(''); setPrefix('');
      setPush(false); setSyncType('none'); setMode('vault');
      setInclude(''); setExclude(''); setError(null);
      qc.invalidateQueries({ queryKey: ['wikis'] });
    },
    onError: (e: unknown) => {
      const err = e as { response?: { status?: number; data?: { detail?: string } }; message?: string };
      setError(
        err.response?.status === 409
          ? `a cluster with id "${slug}" already exists`
          : err.response?.data?.detail || err.message || 'failed to create cluster',
      );
    },
  });

  const ready =
    name.trim().length > 0 &&
    slug.length > 0 &&
    (syncType !== 'local' || path.trim().length > 0) &&
    (syncType !== 'git' || url.trim().length > 0) &&
    (syncType !== 's3' || bucket.trim().length > 0);

  /** comma-separated text → trimmed glob array */
  function csv(s: string): string[] {
    return s.split(',').map((x) => x.trim()).filter(Boolean);
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!ready || create.isPending) return;
    setError(null);
    const body: CreateWikiBody = { id: slug, name: name.trim(), color };
    if (syncType === 'local') body.sync = { type: 'local', path: path.trim() };
    else if (syncType === 'git') body.sync = { type: 'git', url: url.trim(), branch: branch.trim() || undefined, push: sourceMode ? false : push };
    else if (syncType === 's3') body.sync = { type: 's3', bucket: bucket.trim(), prefix: prefix.trim() || undefined, push: sourceMode ? false : push };
    else body.sync = { type: 'none' };
    if (sourceMode && body.sync.type !== 'none') {
      body.sync.mode = 'source';
      const inc = csv(include);
      const exc = csv(exclude);
      if (inc.length > 0) body.sync.include = inc;
      if (exc.length > 0) body.sync.exclude = exc;
    }
    create.mutate(body);
  }

  return (
    <form className="card rise" style={{ animationDelay: '0.15s' }} onSubmit={submit}>
      <h3>New cluster</h3>
      <div className="form-row">
        <div className="field" style={{ flex: 2 }}>
          <label className="flabel" htmlFor="cl-name">name</label>
          <input id="cl-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Field Research" />
        </div>
        <div className="field">
          <label className="flabel" htmlFor="cl-id">id</label>
          <input
            id="cl-id"
            className="mono"
            value={idTouched ? id : slug}
            onChange={(e) => { setId(e.target.value); setIdTouched(true); }}
            placeholder="auto-slug"
          />
        </div>
        <div className="field" style={{ flex: '0 0 auto' }}>
          <span className="flabel">color</span>
          <div className="swatches">
            {PALETTE.map((c) => (
              <button
                type="button"
                key={c}
                className={`swatch ${color === c ? 'on' : ''}`}
                style={{ background: c }}
                aria-label={`cluster color ${c}`}
                aria-pressed={color === c}
                onClick={() => setColor(c)}
              />
            ))}
          </div>
        </div>
      </div>

      <div className="field" style={{ marginTop: 14 }}>
        <span className="flabel">sync source</span>
        <div className="seg" role="tablist" aria-label="sync source">
          {(['none', 'local', 'git', 's3'] as SyncType[]).map((t) => (
            <button type="button" key={t} className={syncType === t ? 'on' : ''} onClick={() => setSyncType(t)}>
              {t}
            </button>
          ))}
        </div>
        <div className="muted" style={{ fontSize: 12, marginTop: 2 }}>
          {syncType === 'none' && 'A standalone cluster — lives only on this server.'}
          {syncType === 'local' && 'Index a folder in place; changes on disk are picked up live.'}
          {syncType === 'git' && 'Clone a repo; pulls on a schedule, optionally commits & pushes back (vault mode).'}
          {syncType === 's3' && 'Mirror an S3 bucket/prefix, optionally pushing local changes up (vault mode).'}
        </div>
      </div>

      {syncType !== 'none' && (
        <div className="field" style={{ marginTop: 12 }}>
          <span className="flabel">cluster mode</span>
          <div className="seg" role="tablist" aria-label="cluster mode">
            {(['vault', 'source'] as SyncMode[]).map((m) => (
              <button type="button" key={m} className={mode === m ? 'on' : ''} onClick={() => setMode(m)}>
                {m}
              </button>
            ))}
          </div>
          <div className="muted" style={{ fontSize: 12, marginTop: 2 }}>
            {mode === 'vault'
              ? 'The source is a markdown vault — its files are the notes themselves.'
              : 'The source holds raw files (code, PDFs, anything): each becomes a stored reference plus an agent-extracted file note, kept in live sync. Pull-only.'}
          </div>
        </div>
      )}

      {sourceMode && (
        <div className="form-row" style={{ marginTop: 12 }}>
          <div className="field" style={{ flex: 1 }}>
            <label className="flabel" htmlFor="cl-include">include globs (comma-separated)</label>
            <input id="cl-include" className="mono" value={include} onChange={(e) => setInclude(e.target.value)} placeholder="src/**, docs/**" />
          </div>
          <div className="field" style={{ flex: 1 }}>
            <label className="flabel" htmlFor="cl-exclude">exclude globs (comma-separated)</label>
            <input id="cl-exclude" className="mono" value={exclude} onChange={(e) => setExclude(e.target.value)} placeholder="**/*.lock, vendor/**" />
          </div>
        </div>
      )}

      {syncType === 'local' && (
        <div className="field" style={{ marginTop: 12 }}>
          <label className="flabel" htmlFor="cl-path">folder path</label>
          <input id="cl-path" className="mono" value={path} onChange={(e) => setPath(e.target.value)} placeholder="/Users/you/notes" />
        </div>
      )}
      {syncType === 'git' && (
        <div className="form-row" style={{ marginTop: 12 }}>
          <div className="field" style={{ flex: 2 }}>
            <label className="flabel" htmlFor="cl-url">repo url</label>
            <input id="cl-url" className="mono" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="git@github.com:you/wiki.git" />
          </div>
          <div className="field">
            <label className="flabel" htmlFor="cl-branch">branch</label>
            <input id="cl-branch" className="mono" value={branch} onChange={(e) => setBranch(e.target.value)} placeholder="main" />
          </div>
          {!sourceMode && (
            <label className="check">
              <input type="checkbox" checked={push} onChange={(e) => setPush(e.target.checked)} />
              push back
            </label>
          )}
        </div>
      )}
      {syncType === 's3' && (
        <div className="form-row" style={{ marginTop: 12 }}>
          <div className="field" style={{ flex: 2 }}>
            <label className="flabel" htmlFor="cl-bucket">bucket</label>
            <input id="cl-bucket" className="mono" value={bucket} onChange={(e) => setBucket(e.target.value)} placeholder="my-wiki-bucket" />
          </div>
          <div className="field">
            <label className="flabel" htmlFor="cl-prefix">prefix</label>
            <input id="cl-prefix" className="mono" value={prefix} onChange={(e) => setPrefix(e.target.value)} placeholder="notes/" />
          </div>
          {!sourceMode && (
            <label className="check">
              <input type="checkbox" checked={push} onChange={(e) => setPush(e.target.checked)} />
              push back
            </label>
          )}
        </div>
      )}

      <div className="controls" style={{ marginTop: 16, flexWrap: 'wrap' }}>
        <button className="primary" type="submit" disabled={!ready || create.isPending}>
          {create.isPending ? 'creating…' : 'Create cluster'}
        </button>
        {slug && (
          <span className="muted mono" style={{ fontSize: 11 }}>
            {syncType === 'local' ? path || '…' : `data/wikis/${slug}`}
          </span>
        )}
        {error && <span style={{ color: 'var(--bad)', fontSize: 12 }}>{error}</span>}
      </div>
    </form>
  );
}

/* ----------------------------------------------------------- librarian */

function LibrarianCard({ token }: { token: string }) {
  const o = origin();
  const wiki = useWiki();
  const qc = useQueryClient();
  const [openTask, setOpenTask] = useState<string | null>(null);
  const { data } = useQuery({
    queryKey: ['librarian-queue', wiki],
    queryFn: () => API.librarianQueue(wiki),
    refetchInterval: 6000,
  });
  const retry = useMutation({
    mutationFn: (t: { wiki_id: string; task_type: string; payload: unknown }) =>
      API.createLibrarianTask(t),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['librarian-queue', wiki] }),
  });
  const { data: activity } = useQuery({
    queryKey: ['librarian-activity'],
    queryFn: API.librarianActivity,
    refetchInterval: 4000,
  });
  const { data: help } = useQuery({
    queryKey: ['librarian-help'],
    queryFn: API.getLibrarianHelp,
    staleTime: 5 * 60 * 1000,
  });
  const counts = data?.counts;
  const tasks = data?.tasks?.slice(0, 6) ?? [];
  const taskTypes = help && help.task_types ? Object.keys(help.task_types) : [];

  const curl = [
    '# 1. Claim the oldest pending task (long-poll up to 30s; abandoned claims re-queue)',
    `curl "${o}/api/librarian/tasks?agent=my-librarian&wait=30" \\`,
    `  -H "Authorization: Bearer ${token || '<token>'}"`,
    '',
    '# 2. Do the work, then post the typed result back — the server validates & applies it',
    `curl -X POST "${o}/api/librarian/complete/<task_id>" \\`,
    `  -H "Authorization: Bearer ${token || '<token>'}" \\`,
    `  -H "Content-Type: application/json" \\`,
    `  -d '{"result": {"summary": "One-paragraph summary of the note."}}'`,
    '',
    '# Bad result? 422 + reason; the task stays claimed — fix it and re-post.',
    `# Per-type payload/result schemas + worked examples: GET ${o}/api/librarian/help`,
  ].join('\n');

  return (
    <div className="card rise" style={{ animationDelay: '0.2s' }}>
      <h3>Librarian</h3>
      <p className="muted" style={{ marginTop: 0 }}>
        All librarian work is done by external agents over HTTP: claim a task with a GET, post the
        finished work back, and the server validates and applies it. No built-in workers — anything
        that can curl can be a librarian.
      </p>
      <div className="queue-counts">
        {(['pending', 'claimed', 'done', 'failed'] as const).map((k) => (
          <div className={`qc ${k}`} key={k}>
            <div className="n">{counts ? counts[k] ?? 0 : '—'}</div>
            <div className="l">{k}</div>
          </div>
        ))}
      </div>
      {activity && Array.isArray(activity.agents) && activity.agents.length > 0 && (
        <div style={{ marginTop: 12 }}>
          <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 6 }}>
            active agents
          </div>
          {activity.agents.map((a) => (
            <div key={a.task_id} className="row" style={{ alignItems: 'center', gap: 8, padding: '4px 0' }}>
              <span style={{
                width: 7, height: 7, borderRadius: '50%', flexShrink: 0,
                background: 'var(--gold)', boxShadow: '0 0 8px var(--gold)',
              }} />
              <span className="mono" style={{ fontSize: 12 }}>{a.agent}</span>
              <span className="mono muted" style={{ fontSize: 11 }}>
                {a.task_type}… · {a.wiki_id} · {timeAgo(a.claimed_at)}
              </span>
            </div>
          ))}
        </div>
      )}
      {tasks.length > 0 && (
        <div style={{ marginTop: 14 }}>
          {tasks.map((t) => (
            <div key={t.id}>
              <div
                className="task-row"
                style={{ cursor: 'pointer' }}
                title="click to inspect"
                onClick={() => setOpenTask(openTask === t.id ? null : t.id)}
              >
                <span className={`status-pill ${t.status}`}>{t.status}</span>
                <span className="task-type mono">{t.task_type}</span>
                <span className="task-err muted" title={t.error || undefined}>{t.error || ''}</span>
                <span className="muted mono" style={{ fontSize: 11, flexShrink: 0 }}>
                  {timeAgo(t.completed_at || t.created_at)}
                </span>
              </div>
              {openTask === t.id && (
                <div
                  style={{
                    margin: '2px 0 8px', padding: '10px 12px', borderRadius: 8,
                    border: '1px solid var(--border)', background: 'rgba(255,255,255,0.02)',
                  }}
                >
                  <div className="mono muted" style={{ fontSize: 10, marginBottom: 4 }}>
                    {t.id} · {t.wiki_id}{t.claimed_by ? ` · claimed by ${t.claimed_by}` : ''}
                  </div>
                  <div className="markdown">
                    <pre style={{ margin: 0, fontSize: 11 }}>{JSON.stringify(t.payload ?? {}, null, 2)}</pre>
                  </div>
                  {t.error && (
                    <div style={{ color: 'var(--bad)', fontSize: 12, marginTop: 6 }}>{t.error}</div>
                  )}
                  {t.status === 'failed' && (
                    <button
                      className="ghost"
                      style={{ marginTop: 8 }}
                      disabled={retry.isPending}
                      onClick={(e) => {
                        e.stopPropagation();
                        retry.mutate({ wiki_id: t.wiki_id, task_type: t.task_type, payload: t.payload ?? {} });
                      }}
                    >
                      {retry.isPending ? 'requeuing…' : '↻ retry — requeue this task'}
                    </button>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      {/* agent contract — everything a cold agent needs */}
      <div style={{ marginTop: 16, padding: '12px 14px', border: '1px solid var(--border)', borderRadius: 10, background: 'var(--panel)' }}>
        <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 6 }}>
          agent contract
        </div>
        <div className="mono" style={{ fontSize: 12, marginBottom: 4 }}>{o}/api/librarian/help</div>
        <div className="muted" style={{ fontSize: 12, marginBottom: 8 }}>
          {token
            ? 'Auth: send the API token as a bearer header (the one saved on this page works).'
            : 'Auth: no token set — the API is open; set server.auth_token to lock it down.'}
        </div>
        {taskTypes.length > 0 && (
          <div className="row" style={{ flexWrap: 'wrap', gap: 4, marginBottom: 8 }}>
            {taskTypes.map((t) => (
              <span className="pill mono" key={t} style={{ fontSize: 10 }}>{t}</span>
            ))}
          </div>
        )}
        <div className="markdown"><pre>{curl}</pre></div>
        <button type="button" style={{ marginTop: 10 }} onClick={() => navigator.clipboard?.writeText(curl)}>
          Copy agent examples
        </button>
      </div>
    </div>
  );
}

/* ----------------------------------------------------------- appearance */

function AppearanceCard() {
  const theme = useTheme();
  return (
    <div className="card rise" style={{ animationDelay: '0.25s' }}>
      <h3>Appearance</h3>
      <div className="controls" style={{ flexWrap: 'wrap' }}>
        <div className="seg">
          <button className={theme === 'dark' ? 'on' : ''} onClick={() => setTheme('dark')}>◆ dark</button>
          <button className={theme === 'light' ? 'on' : ''} onClick={() => setTheme('light')}>◇ light</button>
        </div>
        <span className="muted" style={{ fontSize: 12 }}>
          {theme === 'dark' ? 'the observatory at night.' : 'the observatory by day — warm paper, same instruments.'}
        </span>
      </div>
    </div>
  );
}

/* ----------------------------------------------------------- page */

export default function SettingsPage() {
  const [token, setTok] = useState(getToken());
  const [saved, setSaved] = useState(false);
  const o = origin();

  function save() {
    setToken(token);
    setSaved(true);
    setTimeout(() => setSaved(false), 1500);
  }

  const httpExamples = [
    '# Retrieve (fire the network) — JSON',
    `curl "${o}/api/recall?q=spreading%20activation&token=${token}"`,
    '',
    '# Retrieve as ready-to-paste markdown',
    `curl "${o}/api/recall?q=how%20does%20recall%20work&format=markdown" \\\n`,
    `  -H "Authorization: Bearer ${token}"`,
    '',
    '# Teach the network a recall was useful (Hebbian)',
    `curl -X POST "${o}/api/recall/<query_id>/outcome" \\\n`,
    `  -H "Authorization: Bearer ${token}" \\\n`,
    `  -H "Content-Type: application/json" -d '{"outcome":"success"}'`,
    '',
    '# Ingest text straight into the graph (needs ANTHROPIC_API_KEY on the server)',
    `curl -X POST "${o}/api/ingest" \\\n`,
    `  -H "Authorization: Bearer ${token}" \\\n`,
    `  -H "Content-Type: application/json" \\\n`,
    `  -d '{"filename":"snippet.md","text":"...knowledge to remember..."}'`,
    '',
    '# Address a specific cluster from any endpoint',
    `curl "${o}/api/recall?q=…&wiki=research&token=${token}"`,
  ].join('\n');

  return (
    <div className="col settings-col" style={{ maxWidth: 880 }}>
      <div className="hero rise" style={{ animationDelay: '0.05s' }}>the <em>control room</em></div>

      <ClustersCard />
      <CreateClusterCard />
      <LibrarianCard token={token} />
      <AppearanceCard />

      <div className="card rise" style={{ animationDelay: '0.3s' }}>
        <h3>API token</h3>
        <p className="muted" style={{ marginTop: 0 }}>
          Must match <code>server.auth_token</code> in the backend config. Sent as a bearer header,
          an <code>X-Synapse-Token</code> header, or a <code>?token=</code> query param.
        </p>
        <div className="controls">
          <input value={token} onChange={(e) => setTok(e.target.value)} />
          <button className="primary" onClick={save}>Save</button>
          {saved && <span className="muted">saved ✓</span>}
        </div>
      </div>

      <div className="card rise" style={{ animationDelay: '0.35s' }}>
        <h3>Agent access — HTTP</h3>
        <p className="muted" style={{ marginTop: 0 }}>
          Any agent can read from and write to the wiki over plain HTTP — no MCP required. CORS is open,
          so browser-based agents work too.
        </p>
        <div className="markdown"><pre>{httpExamples}</pre></div>
        <button style={{ marginTop: 12 }} onClick={() => navigator.clipboard?.writeText(httpExamples)}>Copy HTTP examples</button>
      </div>

      <div className="card rise" style={{ animationDelay: '0.4s' }}>
        <h3>Agent access — MCP</h3>
        <p className="muted" style={{ marginTop: 0 }}>
          Add this to your Claude Code MCP config so an agent can <code>recall</code> and <code>reinforce</code> as tools:
        </p>
        <div className="markdown"><pre>{mcpSnippet()}</pre></div>
        <button style={{ marginTop: 12 }} onClick={() => navigator.clipboard?.writeText(mcpSnippet())}>Copy MCP config</button>
        <p className="muted" style={{ marginTop: 14, fontSize: 13 }}>
          Tools: <code>recall</code>, <code>reinforce</code>, <code>ingest_text</code>, <code>add_note</code>, <code>get_note</code>, <code>stats</code> — all accept an optional <code>wiki</code> argument.
        </p>
      </div>
    </div>
  );
}
