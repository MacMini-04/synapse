import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { Link } from 'react-router-dom';
import { API, type SynapseEvent, type Wiki } from '../lib/api';
import { timeAgo } from '../lib/time';

const COLLAPSE_KEY = 'synapse_activity_collapsed';
const MAX_FEED = 300;     // ring buffer — old entries fall off the top
const BACKFILL_SHOWN = 50; // history shown on first load (cursor starts at 0)

/** The note an event is about, from the server-stamped meta — clickable. */
function eventNoteId(e: SynapseEvent): string | null {
  const meta = (e.meta || {}) as { note_id?: unknown; note_ids?: unknown };
  if (typeof meta.note_id === 'string') return meta.note_id;
  if (Array.isArray(meta.note_ids) && typeof meta.note_ids[0] === 'string') return meta.note_ids[0];
  return null;
}

/** kind → filter-chip group */
const KIND_GROUPS: Record<string, string[]> = {
  files: ['file_ingested', 'file_updated', 'file_removed'],
  notes: ['note_created', 'note_updated', 'note_deleted'],
  tasks: ['task_queued', 'task_claimed', 'task_completed', 'task_failed'],
  sync: ['sync_started', 'sync_finished'],
  curation: ['index_updated', 'bridge_created', 'wiki_created', 'wiki_deleted', 'digest_written', 'curation_written'],
};

/** Verb colors, matching the palette in index.css:
 *  ingested/created/queued → teal, removed/deleted/failed → coral (--bad),
 *  updated/claimed → amber (--gold), completed/finished/written → green (--ok). */
function kindColor(kind: string): string {
  if (/(ingested|created|queued|started)$/.test(kind)) return 'var(--teal)';
  if (/(removed|deleted|failed)$/.test(kind)) return 'var(--bad)';
  if (/(updated|claimed)$/.test(kind)) return 'var(--gold)';
  if (/(completed|finished|written)$/.test(kind)) return 'var(--ok)';
  return 'var(--muted)';
}

function chipStyle(on: boolean): CSSProperties {
  return {
    fontFamily: 'var(--font-mono)',
    fontSize: 10,
    letterSpacing: '0.05em',
    padding: '2px 8px',
    borderRadius: 999,
    cursor: 'pointer',
    border: `1px solid ${on ? 'var(--gold)' : 'var(--border)'}`,
    background: on ? 'rgba(212, 168, 67, 0.12)' : 'transparent',
    color: on ? 'var(--gold)' : 'var(--muted)',
  };
}

function getCollapsed(): boolean {
  try {
    return localStorage.getItem(COLLAPSE_KEY) === '1';
  } catch {
    return false;
  }
}

/** Right-side live feed of /api/events on the Graph page.
 *  2s cursor poll (since_id kept in a ref), client-side wiki/kind filtering so the
 *  cursor stays monotonic no matter which chips are active. This is the app's ONLY
 *  /api/events poller: each batch of new events is also lifted to the parent via
 *  `onEvents`, where GraphPage keys the fire-glow/afterglow off it (spec §5.5). */
export default function ActivityPanel({
  wikis,
  onEvents,
}: {
  wikis?: Wiki[];
  /** called once per poll tick with the NEW events only (cursor-deduped, all wikis) */
  onEvents?: (batch: SynapseEvent[]) => void;
}) {
  const [events, setEvents] = useState<SynapseEvent[]>([]);
  const [wikiFilter, setWikiFilter] = useState<string | null>(null);
  const [kindFilter, setKindFilter] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<boolean>(getCollapsed);
  const lastId = useRef(0);            // cursor: highest event id we have seen
  const feedRef = useRef<HTMLDivElement>(null);
  const hoverRef = useRef(false);      // pause autoscroll while the pointer is in the feed
  const onEventsRef = useRef(onEvents); // the poll effect mounts once — always call the latest
  onEventsRef.current = onEvents;

  /* ---- 2s cursor poll: only fetch what we have not seen yet. The first
     batch is history (cursor starts at 0): show only the newest slice and
     never lift it to onEvents — old events must not glow on page load. */
  useEffect(() => {
    let alive = true;
    let backfilled = false;
    const tick = async () => {
      try {
        const r = await API.getEvents({ since_id: lastId.current, limit: 200 });
        // guard: a mid-deploy backend can answer with the SPA fallback (an HTML string)
        if (!alive || !r || !Array.isArray(r.events)) return;
        for (const e of r.events) if (typeof e.id === 'number' && e.id > lastId.current) lastId.current = e.id;
        if (typeof r.last_id === 'number' && r.last_id > lastId.current) lastId.current = r.last_id;
        const isBackfill = !backfilled;
        backfilled = true;
        if (r.events.length > 0) {
          const batch = isBackfill ? r.events.slice(-BACKFILL_SHOWN) : r.events;
          setEvents((prev) => [...prev, ...batch].slice(-MAX_FEED));
          if (!isBackfill) onEventsRef.current?.(r.events);
        }
      } catch {
        /* server unreachable / restarting — try again on the next tick */
      }
    };
    tick();
    const t = window.setInterval(tick, 2000);
    return () => { alive = false; window.clearInterval(t); };
  }, []);

  const visible = events.filter(
    (e) =>
      (!wikiFilter || e.wiki_id === wikiFilter) &&
      (!kindFilter || (KIND_GROUPS[kindFilter] || []).includes(e.kind)),
  );

  /* ---- autoscroll to the newest entry unless the user is reading (hover pauses) */
  useEffect(() => {
    const el = feedRef.current;
    if (el && !hoverRef.current) el.scrollTop = el.scrollHeight;
  }, [visible.length, collapsed]);

  function toggle() {
    setCollapsed((c) => {
      const next = !c;
      try { localStorage.setItem(COLLAPSE_KEY, next ? '1' : '0'); } catch { /* private mode */ }
      return next;
    });
  }

  if (collapsed) {
    return (
      <aside
        className="card"
        style={{ width: 34, flexShrink: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', padding: '10px 4px', gap: 10 }}
      >
        <button
          onClick={toggle}
          title="expand activity"
          aria-label="expand activity panel"
          style={{ background: 'transparent', border: 0, color: 'var(--gold)', cursor: 'pointer', fontSize: 13, padding: 2 }}
        >
          ◂
        </button>
        <span
          className="mono muted"
          style={{ writingMode: 'vertical-rl', fontSize: 10, letterSpacing: '0.18em', textTransform: 'uppercase' }}
        >
          activity
        </span>
      </aside>
    );
  }

  return (
    <aside
      className="card"
      style={{ width: 300, flexShrink: 0, display: 'flex', flexDirection: 'column', minHeight: 0, padding: 14, gap: 10 }}
    >
      <div className="row" style={{ alignItems: 'center', justifyContent: 'space-between' }}>
        <h3 style={{ margin: 0 }}>Activity</h3>
        <button
          onClick={toggle}
          title="collapse activity"
          aria-label="collapse activity panel"
          style={{ background: 'transparent', border: 0, color: 'var(--muted)', cursor: 'pointer', fontSize: 13, padding: 2 }}
        >
          ▸
        </button>
      </div>

      {/* filter chips — cluster */}
      <div className="row" style={{ flexWrap: 'wrap', gap: 4 }}>
        <button style={chipStyle(wikiFilter === null)} onClick={() => setWikiFilter(null)}>all clusters</button>
        {wikis?.map((w) => (
          <button
            key={w.id}
            style={chipStyle(wikiFilter === w.id)}
            onClick={() => setWikiFilter(wikiFilter === w.id ? null : w.id)}
          >
            {w.id}
          </button>
        ))}
      </div>

      {/* filter chips — kind group */}
      <div className="row" style={{ flexWrap: 'wrap', gap: 4 }}>
        <button style={chipStyle(kindFilter === null)} onClick={() => setKindFilter(null)}>all kinds</button>
        {Object.keys(KIND_GROUPS).map((g) => (
          <button
            key={g}
            style={chipStyle(kindFilter === g)}
            onClick={() => setKindFilter(kindFilter === g ? null : g)}
          >
            {g}
          </button>
        ))}
      </div>

      {/* the feed */}
      <div
        ref={feedRef}
        onMouseEnter={() => { hoverRef.current = true; }}
        onMouseLeave={() => { hoverRef.current = false; }}
        style={{ flex: 1, minHeight: 0, overflowY: 'auto', paddingRight: 4 }}
      >
        {visible.length === 0 && (
          <div className="muted" style={{ fontSize: 12, padding: '12px 0' }}>
            Nothing yet — events appear here as the constellation works.
          </div>
        )}
        {visible.map((e) => {
          const noteId = eventNoteId(e);
          const line = (
            <div style={{ fontSize: 12, lineHeight: 1.45, overflowWrap: 'anywhere' }}>{e.line}</div>
          );
          return (
            <div key={e.id} style={{ padding: '6px 0', borderBottom: '1px solid var(--border)' }}>
              <div className="row" style={{ alignItems: 'baseline', gap: 6 }}>
                <span
                  className="mono"
                  style={{ fontSize: 10, letterSpacing: '0.06em', textTransform: 'uppercase', color: kindColor(e.kind), flexShrink: 0 }}
                >
                  {e.kind.replace(/_/g, ' ')}
                </span>
                <span className="mono muted" style={{ fontSize: 10, marginLeft: 'auto', flexShrink: 0 }}>
                  {timeAgo(e.ts)}
                </span>
              </div>
              {noteId ? (
                <Link
                  to={`/note/${encodeURIComponent(noteId)}?wiki=${encodeURIComponent(e.wiki_id)}`}
                  className="event-link"
                  title="open the note this event touched"
                  style={{ color: 'inherit', textDecoration: 'none', display: 'block' }}
                >
                  {line}
                </Link>
              ) : (
                line
              )}
              <div className="mono muted" style={{ fontSize: 10 }}>
                {e.wiki_id}
                {e.actor && e.actor !== 'server' ? ` · ${e.actor}` : ''}
              </div>
            </div>
          );
        })}
      </div>
    </aside>
  );
}
