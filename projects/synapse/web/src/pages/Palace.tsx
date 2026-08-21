import { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { API, type NoteSummary } from '../lib/api';
import { useWiki } from '../lib/wiki';
import { SkeletonList } from '../components/Skeletons';

type Room = {
  id: string;
  label: string;
  notes: NoteSummary[];
  references: number;
};

const ROOM_LABELS: Record<string, string> = {
  concepts: 'Concepts',
  entities: 'Entities',
  comparisons: 'Comparisons',
  queries: 'Queries',
  refs: 'Source archive',
  raw: 'Provenance',
  root: 'Unfiled',
};

function roomFor(path: string): string {
  const clean = path.replace(/^\/+/, '');
  const first = clean.includes('/') ? clean.split('/')[0] : 'root';
  return first || 'root';
}

function labelFor(room: string): string {
  return ROOM_LABELS[room] || room.replace(/[-_]/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

export default function PalacePage() {
  const navigate = useNavigate();
  const wiki = useWiki();
  const [selectedRoom, setSelectedRoom] = useState<string>('all');
  const [query, setQuery] = useState('');
  const { data: notes, isLoading } = useQuery({ queryKey: ['notes', wiki], queryFn: API.notes });
  const { data: wikis } = useQuery({ queryKey: ['wikis'], queryFn: API.wikis });

  useEffect(() => {
    setSelectedRoom('all');
  }, [wiki]);

  const rooms = useMemo<Room[]>(() => {
    const grouped = new Map<string, NoteSummary[]>();
    for (const note of notes || []) {
      const room = roomFor(note.path);
      grouped.set(room, [...(grouped.get(room) || []), note]);
    }
    return [...grouped.entries()]
      .map(([id, roomNotes]) => ({
        id,
        label: labelFor(id),
        notes: roomNotes.sort((a, b) => (a.title || a.path).localeCompare(b.title || b.path)),
        references: roomNotes.filter((note) => note.kind === 'reference').length,
      }))
      .sort((a, b) => b.notes.length - a.notes.length || a.label.localeCompare(b.label));
  }, [notes]);

  const visible = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase();
    const pool = selectedRoom === 'all'
      ? rooms.flatMap((room) => room.notes)
      : rooms.find((room) => room.id === selectedRoom)?.notes || [];
    if (!needle) return pool;
    return pool.filter((note) =>
      [note.title, note.path, ...note.tags].filter(Boolean).join(' ').toLocaleLowerCase().includes(needle),
    );
  }, [query, rooms, selectedRoom]);

  const currentWiki = wikis?.find((candidate) => candidate.id === wiki);
  const references = notes?.filter((note) => note.kind === 'reference').length || 0;
  const knowledge = (notes?.length || 0) - references;

  return (
    <div className="palace-page col">
      <header className="palace-hero rise">
        <div>
          <div className="palace-eyebrow">knowledge palace · active wing</div>
          <div className="hero">{currentWiki?.name || wiki}, <em>organized for recall</em></div>
          <p>
            Synapse stores curated knowledge in the vault. Rooms scope retrieval; source drawers retain
            verbatim provenance without replacing the authoritative source system.
          </p>
        </div>
        <div className="palace-metrics" aria-label="wing metrics">
          <div><strong>{rooms.length}</strong><span>rooms</span></div>
          <div><strong>{knowledge}</strong><span>knowledge</span></div>
          <div><strong>{references}</strong><span>sources</span></div>
        </div>
      </header>

      <div className="palace-shell rise" style={{ animationDelay: '0.08s' }}>
        <aside className="palace-rooms">
          <div className="palace-section-label">Rooms</div>
          <button className={selectedRoom === 'all' ? 'active' : ''} onClick={() => setSelectedRoom('all')}>
            <span className="room-mark all" />
            <span>All rooms</span>
            <b>{notes?.length || 0}</b>
          </button>
          {rooms.map((room) => (
            <button key={room.id} className={selectedRoom === room.id ? 'active' : ''} onClick={() => setSelectedRoom(room.id)}>
              <span className={`room-mark ${room.id === 'refs' || room.id === 'raw' ? 'source' : ''}`} />
              <span>{room.label}</span>
              <b>{room.notes.length}</b>
            </button>
          ))}
          <div className="palace-boundary">
            <span className="boundary-light" />
            <div><b>Source boundary</b><small>Originals remain in their systems.</small></div>
          </div>
        </aside>

        <main className="palace-drawers">
          <div className="palace-toolbar">
            <div>
              <div className="palace-section-label">Drawers</div>
              <strong>{selectedRoom === 'all' ? 'Entire wing' : labelFor(selectedRoom)}</strong>
            </div>
            <input
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="Search titles, paths, and tags…"
              aria-label="search palace"
            />
          </div>

          {isLoading ? <SkeletonList rows={8} /> : visible.length === 0 ? (
            <div className="palace-empty">No drawers match this room and search.</div>
          ) : (
            <div className="drawer-grid">
              {visible.map((note) => (
                <button
                  className="drawer"
                  key={note.id}
                  onClick={() => navigate(`/note/${note.id}?wiki=${encodeURIComponent(wiki)}`)}
                >
                  <div className="drawer-topline">
                    <span className={`drawer-kind ${note.kind}`}>{note.kind === 'reference' ? 'source' : 'knowledge'}</span>
                    <span className="drawer-degree">{note.degree} links</span>
                  </div>
                  <strong>{note.title || note.path.split('/').pop()}</strong>
                  <code>{note.path}</code>
                  <div className="drawer-tags">
                    {note.tags.slice(0, 4).map((tag) => <span key={tag}>#{tag}</span>)}
                  </div>
                </button>
              ))}
            </div>
          )}
        </main>
      </div>
    </div>
  );
}
