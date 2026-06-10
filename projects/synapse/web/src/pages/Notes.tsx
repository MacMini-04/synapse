import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { API } from '../lib/api';
import { SkeletonList } from '../components/Skeletons';

export default function NotesPage() {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const { data: notes } = useQuery({ queryKey: ['notes'], queryFn: API.notes });
  const [selId, setSelId] = useState<string | null>(null);
  const { data: note } = useQuery({ queryKey: ['note', selId], queryFn: () => API.note(selId!), enabled: !!selId });
  const [draft, setDraft] = useState<string>('');
  const [dirty, setDirty] = useState(false);

  function select(id: string) {
    setSelId(id);
    setDirty(false);
  }
  useEffect(() => {
    if (note && !dirty && draft !== note.content) {
      setDraft(note.content);
    }
  }, [note, dirty, draft]);

  async function save() {
    if (!selId) return;
    await API.updateNote(selId, draft);
    setDirty(false);
    qc.invalidateQueries({ queryKey: ['note', selId] });
    qc.invalidateQueries({ queryKey: ['graph'] });
  }
  async function remove() {
    if (!selId) return;
    await API.deleteNote(selId);
    setSelId(null);
    qc.invalidateQueries({ queryKey: ['notes'] });
    qc.invalidateQueries({ queryKey: ['graph'] });
  }

  return (
    <div className="row" style={{ height: '100%' }}>
      <div className="card rise" style={{ width: 340, flexShrink: 0, animationDelay: '0.05s' }}>
        <h3>Neurons {notes ? `(${notes.length})` : ''}</h3>
        {!notes ? (
          <SkeletonList rows={8} />
        ) : (
          <div className="list">
            {notes.map((n) => (
              <div className={`item ${selId === n.id ? 'sel' : ''}`} key={n.id} onClick={() => select(n.id)}>
                <div className="t">{n.title || n.path} {n.kind === 'reference' && <span className="pill" style={{ color: 'var(--violet)' }}>ref</span>}</div>
                <div className="p">{n.path} · deg {n.degree}</div>
              </div>
            ))}
          </div>
        )}
      </div>
      <div className="grow col" style={{ minWidth: 0 }}>
        {!note ? (
          <div className="card muted rise" style={{ animationDelay: '0.1s' }}>Select a neuron to view or edit.</div>
        ) : (
          <>
            <div className="card rise" style={{ animationDelay: '0.1s' }}>
              <div className="controls" style={{ justifyContent: 'space-between' }}>
                <div>
                  <strong style={{ fontSize: 15 }}>{note.title || note.path}</strong>
                  <div className="muted mono" style={{ fontSize: 12 }}>{note.path}</div>
                </div>
                <div className="controls">
                  <button className="ghost" onClick={() => navigate(`/note/${note.id}`)}>Open →</button>
                  <button className="primary" onClick={save} disabled={!dirty}>Save</button>
                  <button onClick={remove}>Delete</button>
                </div>
              </div>
              <div style={{ marginTop: 10 }}>
                {note.tags.map((t) => <span className="pill" key={t}>#{t}</span>)}
                {note.source_ref && <span className="pill" style={{ color: 'var(--violet)' }}>source: {note.source_ref}</span>}
              </div>
              <textarea
                style={{ marginTop: 12, minHeight: 360 }}
                value={draft}
                onChange={(e) => { setDraft(e.target.value); setDirty(true); }}
              />
            </div>
            <div className="card rise" style={{ animationDelay: '0.2s' }}>
              <h3>Synapses ({note.neighbors.length})</h3>
              {note.neighbors.map((nb, i) => (
                <div key={i} className="muted mono" style={{ fontSize: 12 }}>
                  {nb.source === note.id ? '→' : '←'} {nb.type} · w={nb.weight.toFixed(2)}
                </div>
              ))}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
