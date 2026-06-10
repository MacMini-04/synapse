import { useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { API, type LibrarianActivity, type Wiki } from '../lib/api';
import { useWiki } from '../lib/wiki';
import SynapseGraph3D from '../components/SynapseGraph3D';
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
  ingest: 'ingesting', digest: 'digesting',
};

/** Map librarian activity onto scene node ids + per-cluster status lines. */
function deriveActivity(
  activity: LibrarianActivity | undefined,
  constellation: boolean,
  wiki: string,
  seen: Map<string, number>,
  wikis?: Wiki[],
) {
  const focus: Record<string, number> = {};
  const recent: Record<string, number> = {};
  const statusByWiki: Record<string, string> = {};
  let chip: string | null = null;
  // guard: a mid-deploy backend can answer with the SPA fallback (an HTML string)
  if (!activity || !Array.isArray(activity.active) || !Array.isArray(activity.recent)) {
    return { focus, recent, statusByWiki, chip };
  }
  const toNode = (w: string, n: string) => (constellation ? `${w}:${n}` : n);
  for (const t of activity.active) {
    statusByWiki[t.wiki_id] = `${VERBS[t.task_type] || t.task_type}…`;
    if (!constellation && t.wiki_id !== wiki) continue;
    for (const nid of t.note_ids) focus[toNode(t.wiki_id, nid)] = t.claimed_at;
    if (!chip) {
      const wName = wikis?.find((w) => w.id === t.wiki_id)?.name || t.wiki_id;
      chip = `librarian ${VERBS[t.task_type] || t.task_type} in ${wName}`;
    }
  }
  // afterglow fades from when WE first saw the completion, not server time
  const now = Date.now();
  for (const t of activity.recent) {
    if (!constellation && t.wiki_id !== wiki) continue;
    if (!seen.has(t.task_id)) seen.set(t.task_id, now);
    const t0 = seen.get(t.task_id)!;
    if (now - t0 > 9000) continue;
    for (const nid of t.note_ids) recent[toNode(t.wiki_id, nid)] = t0;
  }
  if (seen.size > 500) seen.clear();
  return { focus, recent, statusByWiki, chip };
}

export default function GraphPage() {
  const navigate = useNavigate();
  const wiki = useWiki();
  const [scope, setScopeState] = useState<Scope>(getStoredScope);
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

  const seenRecent = useRef(new Map<string, number>());
  const { focus, recent, statusByWiki, chip } = useMemo(
    () => deriveActivity(activity, constellation, wiki, seenRecent.current, wikis),
    [activity, constellation, wiki, wikis],
  );

  const wikiColors = useMemo(() => {
    const m: Record<string, string> = {};
    wikis?.forEach((w) => { m[w.id] = w.color; });
    return m;
  }, [wikis]);

  const clusterMeta = useMemo(() => {
    const m: Record<string, { name: string; color: string; status?: string }> = {};
    wikis?.forEach((w) => { m[w.id] = { name: w.name, color: w.color, status: statusByWiki[w.id] }; });
    return m;
  }, [wikis, statusByWiki]);

  const handleSelect = (id: string) => {
    if (constellation) {
      const n = data?.nodes.find((nn) => nn.id === id);
      if (n?.note_id && n.wiki) navigate(`/note/${n.note_id}?wiki=${encodeURIComponent(n.wiki)}`);
    } else {
      navigate(`/note/${id}`);
    }
  };

  return (
    <div className="col" style={{ height: '100%' }}>
      <div className="row graph-head" style={{ alignItems: 'flex-end', justifyContent: 'space-between', flexShrink: 0 }}>
        <div className="hero rise" style={{ animationDelay: '0.05s' }}>
          {constellation ? <>the constellation, <em>every cluster</em></> : <>the network, <em>at rest</em></>}
        </div>
        <div className="row rise" style={{ alignItems: 'center', gap: 12, animationDelay: '0.15s' }}>
          {chip && (
            <span className="librarian-chip" title="a librarian is working">
              <i className="pulse-dot" /> {chip}
            </span>
          )}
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
      {isLoading || !data ? (
        <div className="rise graph-stage" style={{ flex: 1, minHeight: 0, animationDelay: '0.15s' }}>
          <GraphSkeleton label={constellation ? 'charting the constellation…' : 'calibrating the instrument…'} />
        </div>
      ) : (
        <div className="rise graph-stage" style={{ flex: 1, minHeight: 0, animationDelay: '0.25s' }}>
          <SynapseGraph3D
            key={scope}
            data={data}
            onSelect={handleSelect}
            clustered={constellation}
            wikiColors={constellation ? wikiColors : undefined}
            clusterMeta={constellation ? clusterMeta : undefined}
            librarianFocus={focus}
            librarianRecent={recent}
          />
        </div>
      )}
    </div>
  );
}
