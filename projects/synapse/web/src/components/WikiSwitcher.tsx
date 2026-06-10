import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { API, type Wiki } from '../lib/api';
import { DEFAULT_WIKI, setWiki, useWiki } from '../lib/wiki';

export function SyncBadge({ w }: { w: Wiki }) {
  const state = w.sync_status?.state;
  if (w.sync_type === 'none' || !state || state === 'idle') return null;
  if (state === 'syncing') return <span className="sync-badge syncing" title="syncing…">⟳</span>;
  if (state === 'error') return <span className="sync-badge error" title={w.sync_status?.detail || 'sync error'}>!</span>;
  return <span className="sync-badge ok" title="in sync">✓</span>;
}

/** Compact cluster pill in the nav — color dot, name, sync state, dropdown of clusters. */
export default function WikiSwitcher() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const current = useWiki();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const { data: wikis } = useQuery({ queryKey: ['wikis'], queryFn: API.wikis, refetchInterval: 12000 });

  const cur = wikis?.find((w) => w.id === current);

  /* if the active cluster vanished (deleted elsewhere), fall back to default */
  useEffect(() => {
    if (wikis && wikis.length > 0 && current !== DEFAULT_WIKI && !wikis.some((w) => w.id === current)) {
      setWiki(DEFAULT_WIKI);
      qc.invalidateQueries();
    }
  }, [wikis, current, qc]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: PointerEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('pointerdown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('pointerdown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  function choose(id: string) {
    if (id !== current) {
      setWiki(id);
      qc.invalidateQueries(); // every cached view belongs to the old cluster
    }
    setOpen(false);
  }

  return (
    <div className="wiki-switcher" ref={ref}>
      <button
        className="wiki-pill"
        aria-haspopup="listbox"
        aria-expanded={open}
        title="switch cluster"
        onClick={() => setOpen((o) => !o)}
      >
        <span className="wiki-dot" style={{ background: cur?.color || 'var(--teal)' }} />
        <span className="wiki-name">{cur?.name || current}</span>
        {cur && <SyncBadge w={cur} />}
        <span className="caret" aria-hidden="true">▾</span>
      </button>
      {open && (
        <div className="wiki-menu" role="listbox" aria-label="clusters">
          <div className="wiki-menu-h">clusters</div>
          {!wikis && <div className="wrow static muted">reaching the server…</div>}
          {wikis?.map((w) => (
            <div
              key={w.id}
              role="option"
              aria-selected={w.id === current}
              className={`wrow ${w.id === current ? 'cur' : ''}`}
              onClick={() => choose(w.id)}
            >
              <span className="wiki-dot" style={{ background: w.color || 'var(--teal)' }} />
              <span className="wname">{w.name}</span>
              <span className="wcount">{w.stats ? `${w.stats.notes}n` : ''}</span>
              <SyncBadge w={w} />
            </div>
          ))}
          <div
            className="wiki-menu-f"
            onClick={() => {
              setOpen(false);
              navigate('/settings');
            }}
          >
            manage clusters →
          </div>
        </div>
      )}
    </div>
  );
}
