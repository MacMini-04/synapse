import { useCallback, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { API, type LibrarianActivity, type SynapseEvent } from '../lib/api';
import { useWiki } from '../lib/wiki';
import SynapseGraph3D, { type ClusterMetaEntry } from '../components/SynapseGraph3D';
import ActivityPanel from '../components/ActivityPanel';
import { GraphSkeleton } from '../components/Skeletons';

const SCOPE_KEY = 'synapse_graph_scope';
type Scope = 'cluster' | 'constellation';

function getStoredScope(): Scope {
  try {
    return localStorage.getItem(SCOPE_KEY) === 'constellation' ? 'constellation' : 'cluster';
  } catch {
    return 'cluster';
  }
}

const VERBS: Record<string, string> = {
  summarize: 'summarizing', tag: 'tagging', link: 'linking',
  ingest: 'ingesting', digest: 'digesting', extract: 'extracting',
  enrich_index: 'enriching', bridge: 'bridging', curate: 'curating',
};

/* ------------------------------------------------ event-keyed afterglow */

/** Event kinds whose notes get the gold afterglow (spec §5.5). */
const GLOW_KINDS = new Set(['task_completed', 'note_created', 'note_updated']);
/** Entries outlive the 8s color fade inside SynapseGraph3D, then drop. */
const GLOW_MS = 9000;

/** Note ids touched by one event — straight from the server-stamped meta
 *  (`note_id` on note events, `note_ids` on task_completed; Steps 1–4). */
function glowNoteIds(e: SynapseEvent): string[] {
  if (!GLOW_KINDS.has(e.kind)) return [];
  const meta = (e.meta || {}) as { note_id?: unknown; note_ids?: unknown };
  const ids: string[] = [];
  if (Array.isArray(meta.note_ids)) {
    for (const x of meta.note_ids) if (typeof x === 'string') ids.push(x);
  }
  if (typeof meta.note_id === 'string') ids.push(meta.note_id);
  return ids;
}

/** Map the agents' claimed tasks onto scene node ids + per-cluster status lines.
 *  (The afterglow is event-driven — see the `glow` state in GraphPage.) */
function deriveActivity(
  activity: LibrarianActivity | undefined,
  constellation: boolean,
  wiki: string,
) {
  const focus: Record<string, number> = {};
  const statusByWiki: Record<string, string> = {};
  // guard: a mid-deploy backend can answer with the SPA fallback (an HTML string)
  if (!activity || !Array.isArray(activity.active)) {
    return { focus, statusByWiki };
  }
  const toNode = (w: string, n: string) => (constellation ? `${w}:${n}` : n);
  for (const t of activity.active) {
    statusByWiki[t.wiki_id] = `${VERBS[t.task_type] || t.task_type}…`;
    if (!constellation && t.wiki_id !== wiki) continue;
    for (const nid of t.note_ids) focus[toNode(t.wiki_id, nid)] = t.claimed_at;
  }
  return { focus, statusByWiki };
}

export default function GraphPage() {
  const navigate = useNavigate();
  const wiki = useWiki();
  const [scope, setScopeState] = useState<Scope>(getStoredScope);
  const [search, setSearch] = useState('');
  const [searchPin, setSearchPin] = useState<string | null>(null);
  const constellation = scope === 'constellation';
  const setScope = (s: Scope) => {
    setScopeState(s);
    try { localStorage.setItem(SCOPE_KEY, s); } catch { /* private mode */ }
  };

  const { data, isLoading } = useQuery({
    queryKey: ['graph', scope, constellation ? '__all__' : wiki],
    queryFn: () => API.graph(constellation ? '__all__' : undefined),
    refetchInterval: 8000,
  });
  const { data: wikis } = useQuery({ queryKey: ['wikis'], queryFn: API.wikis, refetchInterval: 12000 });
  const { data: activity } = useQuery({
    queryKey: ['librarian-activity'],
    queryFn: API.librarianActivity,
    refetchInterval: 2000,
  });

  /* ---- afterglow state: "{wiki}|{note}" → when WE first saw the event.
     ActivityPanel owns the app's single /api/events poll and lifts each new
     batch up here; stamping the client clock (not e.ts) keeps the 8s fade in
     SynapseGraph3D immune to server clock skew, like the old seen-map did. */
  const [glow, setGlow] = useState<Record<string, number>>({});
  const handleEvents = useCallback((batch: SynapseEvent[]) => {
    const now = Date.now();
    setGlow((prev) => {
      const next: Record<string, number> = {};
      let changed = false;
      for (const [key, t0] of Object.entries(prev)) {
        if (now - t0 <= GLOW_MS) next[key] = t0;
        else changed = true; // expired — fell out of the fade window
      }
      for (const e of batch) {
        for (const nid of glowNoteIds(e)) {
          const key = `${e.wiki_id}|${nid}`;
          if (next[key] === undefined) {
            next[key] = now;
            changed = true;
          }
        }
      }
      return changed ? next : prev;
    });
  }, []);

  const { focus, statusByWiki } = useMemo(
    () => deriveActivity(activity, constellation, wiki),
    [activity, constellation, wiki],
  );

  // event-keyed afterglow → node ids for the current scope
  const recent = useMemo(() => {
    const m: Record<string, number> = {};
    for (const [key, t0] of Object.entries(glow)) {
      const cut = key.indexOf('|');
      const w = key.slice(0, cut);
      const nid = key.slice(cut + 1);
      if (constellation) m[`${w}:${nid}`] = t0;
      else if (w === wiki) m[nid] = t0;
    }
    return m;
  }, [glow, constellation, wiki]);

  // header chip: how many distinct agents hold a claimed task right now
  const agentCount = activity && Array.isArray(activity.agents)
    ? new Set(activity.agents.map((a) => a.agent)).size
    : 0;

  const wikiColors = useMemo(() => {
    const m: Record<string, string> = {};
    wikis?.forEach((w) => { m[w.id] = w.color; });
    return m;
  }, [wikis]);

  const clusterMeta = useMemo(() => {
    const m: Record<string, ClusterMetaEntry> = {};
    wikis?.forEach((w) => {
      m[w.id] = {
        name: w.name,
        color: w.color,
        status: statusByWiki[w.id],
        notes: w.stats?.notes,
        synapses: w.stats?.synapses,
        sync: w.sync_type === 'none' ? 'none' : `${w.sync_type} · ${w.sync_status?.state || 'idle'}`,
      };
    });
    return m;
  }, [wikis, statusByWiki]);

  const handleSelect = (id: string) => {
    if (id === '__index__') return; // legacy synthetic anchor — no note behind it
    if (constellation) {
      const n = data?.nodes.find((nn) => nn.id === id);
      if (n?.note_id && n.wiki) navigate(`/note/${n.note_id}?wiki=${encodeURIComponent(n.wiki)}`);
    } else {
      navigate(`/note/${id}?wiki=${encodeURIComponent(wiki)}`);
    }
  };

  // find a neuron by name — top matches, pins its card in the scene
  const matches = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q || !data) return [];
    return data.nodes
      .filter((n) => n.id !== '__index__' && (n.label || n.id).toLowerCase().includes(q))
      .slice(0, 8);
  }, [search, data]);

  return (
    <div className="col" style={{ height: '100%' }}>
      <div className="row graph-head" style={{ alignItems: 'flex-end', justifyContent: 'space-between', flexShrink: 0 }}>
        <div className="hero rise" style={{ animationDelay: '0.05s' }}>
          {constellation ? <>the constellation, <em>every cluster</em></> : <>the network, <em>at rest</em></>}
        </div>
        <div className="row rise" style={{ alignItems: 'center', gap: 12, animationDelay: '0.15s' }}>
          {agentCount > 0 && (
            <span className="librarian-chip" title="agents holding claimed librarian tasks">
              <i className="pulse-dot" /> {agentCount} agent{agentCount === 1 ? '' : 's'} working
            </span>
          )}
          <div className="graph-search">
            <input
              placeholder="find a neuron…"
              value={search}
              onChange={(e) => { setSearch(e.target.value); setSearchPin(null); }}
              onKeyDown={(e) => {
                if (e.key === 'Escape') setSearch('');
                if (e.key === 'Enter' && matches[0]) { setSearchPin(matches[0].id); setSearch(''); }
              }}
              aria-label="find a neuron by name"
            />
            {matches.length > 0 && (
              <div className="results" role="listbox">
                {matches.map((n) => (
                  <button key={n.id} onClick={() => { setSearchPin(n.id); setSearch(''); }}>
                    {n.label || n.id}
                    <span className="kindtag">
                      {n.kind}{constellation && n.wiki ? ` · ${n.wiki}` : ''}
                    </span>
                  </button>
                ))}
              </div>
            )}
          </div>
          <div className="scope-toggle" role="tablist" aria-label="graph scope">
            <button role="tab" aria-selected={!constellation} className={!constellation ? 'on' : ''} onClick={() => setScope('cluster')}>
              cluster
            </button>
            <button role="tab" aria-selected={constellation} className={constellation ? 'on' : ''} onClick={() => setScope('constellation')}>
              constellation
            </button>
          </div>
          <div className="legend">
            {constellation ? (
              <>
                <span><i className="dot" style={{ background: '#c9d0d8', boxShadow: '0 0 0 1.5px #7a8290' }} /> neuron</span>
                <span><i className="bar" style={{ borderColor: '#ffd96e', borderTopWidth: 3 }} /> bridge</span>
                <span><i className="dot" style={{ background: '#ffd96e', boxShadow: '0 0 6px #ffd96e' }} /> librarian</span>
                <span><i className="dot" style={{ background: '#ffffff', boxShadow: '0 0 8px #ffd96e' }} /> assembly</span>
              </>
            ) : (
              <>
                <span><i className="dot" style={{ background: '#c9d0d8', boxShadow: '0 0 0 1.5px #7a8290' }} /> neuron</span>
                <span><i className="dot" style={{ background: '#9b7fd4', boxShadow: '0 0 0 1.5px #7b62b0', borderRadius: 3 }} /> reference</span>
                <span><i className="bar" style={{ borderColor: '#3a4452' }} /> link</span>
                <span><i className="bar" style={{ borderColor: '#3dbaaa', borderTopStyle: 'dashed' }} /> tag</span>
                <span><i className="bar" style={{ borderColor: '#6a7a5a' }} /> semantic</span>
                <span><i className="bar" style={{ borderColor: '#d4a843', borderTopWidth: 3 }} /> learned</span>
                <span><i className="dot" style={{ background: '#ffffff', boxShadow: '0 0 8px #ffd96e' }} /> index</span>
              </>
            )}
          </div>
        </div>
      </div>
      <div className="row" style={{ flex: 1, minHeight: 0, gap: 16, alignItems: 'stretch' }}>
        {isLoading || !data ? (
          <div className="rise graph-stage" style={{ flex: 1, minWidth: 0, minHeight: 0, animationDelay: '0.15s' }}>
            <GraphSkeleton label={constellation ? 'charting the constellation…' : 'calibrating the instrument…'} />
          </div>
        ) : (
          <div className="rise graph-stage" style={{ flex: 1, minWidth: 0, minHeight: 0, animationDelay: '0.25s' }}>
            <SynapseGraph3D
              key={scope}
              data={data}
              onSelect={handleSelect}
              clustered={constellation}
              wikiColors={constellation ? wikiColors : undefined}
              clusterMeta={clusterMeta}
              currentWiki={wiki}
              pinnedId={searchPin}
              librarianFocus={focus}
              librarianRecent={recent}
            />
          </div>
        )}
        <ActivityPanel wikis={wikis} onEvents={handleEvents} />
      </div>
    </div>
  );
}
