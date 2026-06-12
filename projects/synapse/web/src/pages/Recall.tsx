import { useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import ReactMarkdown from 'react-markdown';
import { API, RecallResponse } from '../lib/api';
import { useWiki } from '../lib/wiki';
import SynapseGraph3D from '../components/SynapseGraph3D';
import { GraphSkeleton, SkeletonLines } from '../components/Skeletons';
import { timeAgo } from '../lib/time';

function outcomeColor(o?: string) {
  if (o === 'success') return 'var(--ok)';
  if (o === 'partial') return 'var(--gold)';
  if (o === 'failure') return 'var(--bad)';
  return 'var(--muted)';
}

/** What the right column shows before any recall has been fired this session. */
function IdlePanel() {
  const { data: history } = useQuery({ queryKey: ['recalls'], queryFn: API.recalls });
  if (history === undefined) return <SkeletonLines rows={3} />;
  const last = history[0];
  if (!last) {
    return (
      <div className="recall-idle">
        <div className="last-q">The network is quiet.</div>
        <p className="muted" style={{ margin: '6px 0 0' }}>
          Ask it anything — activation will spread from seed neurons along the synapses,
          and what fires together stays wired together.
        </p>
      </div>
    );
  }
  return (
    <div className="recall-idle">
      <div className="flabel">last recall</div>
      <div className="last-q">“{last.text}”</div>
      <div className="mono muted" style={{ fontSize: 11, marginTop: 6 }}>
        {timeAgo(last.created_at)}
        {' · '}
        <span style={{ color: outcomeColor(last.outcome) }}>{last.outcome || 'unjudged'}</span>
      </div>
      <p className="muted hint" style={{ margin: '12px 0 0', fontSize: 12 }}>
        Pathways that fired before fire faster — ask again, or ask something new.
      </p>
    </div>
  );
}

type RecallScope = 'auto' | 'local' | 'all';
const SCOPE_KEY = 'synapse_recall_scope';

function getStoredRecallScope(): RecallScope {
  try {
    const s = localStorage.getItem(SCOPE_KEY);
    return s === 'local' || s === 'all' ? s : 'auto';
  } catch {
    return 'auto';
  }
}

const SCOPE_HINTS: Record<RecallScope, string> = {
  auto: 'this cluster first — reaches across the constellation only when the local answer is weak',
  local: 'this cluster only, never escalates',
  all: 'the whole constellation at once, bridges included',
};

export default function RecallPage() {
  const qc = useQueryClient();
  const wiki = useWiki();
  const { data: graph } = useQuery({ queryKey: ['graph'], queryFn: () => API.graph() });
  const [query, setQuery] = useState('');
  const [scope, setScopeState] = useState<RecallScope>(getStoredRecallScope);
  const [res, setRes] = useState<RecallResponse | null>(null);
  const [busy, setBusy] = useState(false);
  const [step, setStep] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [outcome, setOutcome] = useState<string | null>(null);
  const timer = useRef<number | null>(null);

  const steps = res?.trace?.length ?? 0;

  const setScope = (s: RecallScope) => {
    setScopeState(s);
    try { localStorage.setItem(SCOPE_KEY, s); } catch { /* private mode */ }
  };

  async function run() {
    if (!query.trim()) return;
    setBusy(true);
    setOutcome(null);
    try {
      const r = await API.recall(query.trim(), scope);
      setRes(r);
      setStep(Math.max(0, (r.trace?.length ?? 1) - 1));
      qc.invalidateQueries({ queryKey: ['recalls'] });
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    if (!playing || steps === 0) return;
    timer.current = window.setInterval(() => {
      setStep((s) => {
        if (s >= steps - 1) {
          setPlaying(false);
          return s;
        }
        return s + 1;
      });
    }, 700);
    return () => { if (timer.current) window.clearInterval(timer.current); };
  }, [playing, steps]);

  /* bounds-checked: step can never index past the end of the trace */
  const activations = useMemo(
    () => (res && steps > 0 ? res.trace[Math.max(0, Math.min(step, res.trace.length - 1))] : {}),
    [res, step, steps],
  );

  async function mark(o: string) {
    if (!res) return;
    await API.setOutcome(res.query_id, o);
    setOutcome(o);
    qc.invalidateQueries({ queryKey: ['recalls'] });
  }

  return (
    <div className="row" style={{ height: '100%' }}>
      <div className="grow col" style={{ minWidth: 0 }}>
        <div className="card rise" style={{ animationDelay: '0.05s', flexShrink: 0 }}>
          <div className="controls">
            <input
              placeholder="Describe what you need to recall…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && run()}
            />
            <button className="primary" onClick={run} disabled={busy}>{busy ? 'Firing…' : 'Recall'}</button>
          </div>
          <div className="controls" style={{ marginTop: 10, alignItems: 'center', gap: 10 }}>
            <div className="seg" role="tablist" aria-label="recall scope">
              {(['auto', 'local', 'all'] as RecallScope[]).map((s) => (
                <button
                  type="button"
                  key={s}
                  role="tab"
                  aria-selected={scope === s}
                  className={scope === s ? 'on' : ''}
                  onClick={() => setScope(s)}
                >
                  {s === 'all' ? 'constellation' : s}
                </button>
              ))}
            </div>
            <span className="muted" style={{ fontSize: 12 }}>{SCOPE_HINTS[scope]}</span>
          </div>
          {steps > 0 && (
            <div className="controls" style={{ marginTop: 12 }}>
              <button className="ghost" onClick={() => { setPlaying(false); setStep(0); }}>⏮</button>
              <button className="ghost" onClick={() => setPlaying((p) => !p)}>{playing ? '⏸ pause' : '▶ play firing'}</button>
              <input type="range" min={0} max={steps - 1} value={Math.min(step, steps - 1)} onChange={(e) => { setPlaying(false); setStep(Number(e.target.value)); }} style={{ flex: 1 }} />
              <span className="muted mono">step {Math.min(step, steps - 1) + 1}/{steps}</span>
            </div>
          )}
        </div>
        {graph ? (
          <div className="rise graph-stage" style={{ flex: 1, minHeight: 0, animationDelay: '0.15s' }}>
            <SynapseGraph3D data={graph} activations={activations} />
          </div>
        ) : (
          <div className="rise graph-stage" style={{ flex: 1, minHeight: 0, animationDelay: '0.15s' }}>
            <GraphSkeleton label="waking the network…" />
          </div>
        )}
      </div>

      <div className="col side-col" style={{ width: 400, flexShrink: 0 }}>
        <div className="card rise" style={{ animationDelay: '0.1s' }}>
          <div className="row" style={{ alignItems: 'baseline', justifyContent: 'space-between' }}>
            <h3>Fired neurons</h3>
            {res?.scope && (
              <span
                className="pill"
                title={res.scope === 'constellation'
                  ? 'recall escalated across every cluster (bridges included)'
                  : 'recall stayed inside the active cluster'}
                style={{ color: res.scope === 'constellation' ? 'var(--gold)' : 'var(--teal)' }}
              >
                {res.scope}
              </span>
            )}
          </div>
          {!res && <IdlePanel />}
          {res?.nodes.map((n) => {
            const srcWiki = n.id.includes(':') ? n.id.split(':')[0] : wiki;
            return (
              <div className="hit" key={n.id}>
                <div><span className="a">{n.activation.toFixed(3)}</span> &nbsp; {n.title || n.path}</div>
                <div className="muted mono" style={{ fontSize: 11 }}>{n.kind} · first fired step {n.step}</div>
                <div className="muted" style={{ fontSize: 12 }}>{n.snippet}</div>
                {(n.sources?.length ?? 0) > 0 && (
                  <div className="row" style={{ flexWrap: 'wrap', gap: 6, marginTop: 7 }}>
                    {n.sources!.map((s) => (
                      <span
                        key={s.ref_id}
                        className="pill"
                        style={{ display: 'inline-flex', alignItems: 'center', gap: 6, maxWidth: '100%' }}
                        title={s.source_path || s.original_name}
                      >
                        <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                          strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"
                          style={{ flexShrink: 0, color: 'var(--muted)' }}>
                          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                          <path d="M14 2v6h6" />
                        </svg>
                        <a
                          href={s.download_url}
                          target="_blank"
                          rel="noreferrer"
                          title="download the original file"
                          style={{
                            color: 'var(--teal)', textDecoration: 'none',
                            overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: 180,
                          }}
                        >
                          {s.original_name}
                        </a>
                        {s.reference_note && (
                          <Link
                            to={`/note/${encodeURIComponent(s.reference_note)}?wiki=${encodeURIComponent(srcWiki)}`}
                            title="open the reference note"
                            style={{ color: 'var(--violet)', textDecoration: 'none', flexShrink: 0 }}
                          >
                            note ↗
                          </Link>
                        )}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
        {res && (
          <div className="card rise" style={{ animationDelay: '0.2s' }}>
            <h3>Was this useful?</h3>
            <div className="controls">
              <button onClick={() => mark('success')} disabled={outcome === 'success'}>👍 useful</button>
              <button onClick={() => mark('partial')} disabled={outcome === 'partial'}>≈ partial</button>
              <button onClick={() => mark('failure')} disabled={outcome === 'failure'}>👎 not</button>
              {outcome && <span className="muted">recorded: {outcome}</span>}
            </div>
          </div>
        )}
        {res?.markdown && (
          <div className="card rise" style={{ animationDelay: '0.3s' }}>
            <h3>Assembled knowledge</h3>
            <div className="markdown"><ReactMarkdown>{res.markdown}</ReactMarkdown></div>
          </div>
        )}
      </div>
    </div>
  );
}
