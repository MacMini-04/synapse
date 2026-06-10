import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { API, type NoteNeighbor } from '../lib/api';

function SynapseRow({ nb, noteId }: { nb: NoteNeighbor; noteId: string }) {
  const isOutgoing = nb.source === noteId;
  const strength = Math.min(nb.weight * 100, 100);
  const col =
    nb.type === 'tag' ? '#3dbaaa' :
    nb.type === 'semantic' ? '#6a8a5a' :
    nb.type === 'learned' ? '#d4a843' : '#607080';
  return (
    <div className="synapse-row" style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0', borderBottom: '1px solid var(--border)' }}>
      <span className="mono" style={{ fontSize: 12, color: col, minWidth: 16, textAlign: 'center' }}>
        {isOutgoing ? '→' : '←'}
      </span>
      <span className="mono" style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.08em', color: col, minWidth: 72 }}>
        {nb.type}
      </span>
      <span className="mono" style={{ fontSize: 12, color: 'var(--muted)', flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
        {isOutgoing ? nb.target : nb.source}
      </span>
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 100 }}>
        <div style={{ flex: 1, height: 3, background: 'var(--border)', borderRadius: 2, overflow: 'hidden' }}>
          <div style={{ width: `${strength}%`, height: '100%', background: col, borderRadius: 2, transition: 'width 0.6s ease' }} />
        </div>
        <span className="mono" style={{ fontSize: 11, color: 'var(--muted)', minWidth: 32, textAlign: 'right' }}>
          {nb.weight.toFixed(2)}
        </span>
      </div>
    </div>
  );
}

/* safe markdown renderer — returns React elements, no innerHTML */
function MarkdownBody({ text }: { text: string }) {
  const blocks: React.ReactNode[] = [];
  const lines = text.split('\n');
  let i = 0;
  let key = 0;
  const push = (el: React.ReactNode) => { blocks.push(<div key={key++}>{el}</div>); };

  const inline = (s: string) => {
    const parts: React.ReactNode[] = [];
    const re = /(\*\*.*?\*\*|\*.*?\*|`[^`]+`)/g;
    let last = 0;
    let m: RegExpExecArray | null;
    while ((m = re.exec(s))) {
      if (m.index > last) parts.push(<span key={key++}>{s.slice(last, m.index)}</span>);
      const raw = m[0];
      if (raw.startsWith('**') && raw.endsWith('**')) {
        parts.push(<strong key={key++}>{raw.slice(2, -2)}</strong>);
      } else if (raw.startsWith('*') && raw.endsWith('*')) {
        parts.push(<em key={key++}>{raw.slice(1, -1)}</em>);
      } else if (raw.startsWith('`') && raw.endsWith('`')) {
        parts.push(<code key={key++} style={{ fontFamily: 'var(--font-mono)', fontSize: 12, background: 'var(--panel-2)', padding: '1px 4px', borderRadius: 4 }}>{raw.slice(1, -1)}</code>);
      }
      last = re.lastIndex;
    }
    if (last < s.length) parts.push(<span key={key++}>{s.slice(last)}</span>);
    return parts;
  };

  while (i < lines.length) {
    const line = lines[i];
    if (/^#{1,6}\s+/.test(line)) {
      const title = line.replace(/^#{1,6}\s+/, '');
      push(<h2 style={{ fontFamily: 'var(--font-display)', fontWeight: 400, fontSize: 20, margin: '16px 0 8px', color: 'var(--ink)' }}>{inline(title)}</h2>);
      i++;
    } else if (/^\s*-\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*-\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*-\s+/, ''));
        i++;
      }
      push(
        <ul style={{ margin: '4px 0 12px', paddingLeft: 20 }}>
          {items.map((it) => (
            <li key={key++} style={{ marginBottom: 4 }}>{inline(it)}</li>
          ))}
        </ul>
      );
    } else if (line.trim() === '') {
      i++;
    } else {
      const paras: string[] = [line];
      i++;
      while (i < lines.length && lines[i].trim() !== '' && !/^#{1,6}\s+/.test(lines[i]) && !/^\s*-\s+/.test(lines[i])) {
        paras.push(lines[i]);
        i++;
      }
      push(<p style={{ margin: '0 0 10px', lineHeight: 1.6 }}>{inline(paras.join(' '))}</p>);
    }
  }

  return <div className="markdown" style={{ background: 'transparent', border: 0, padding: 0, maxHeight: 'none' }}>{blocks}</div>;
}

export default function NotePage() {
  const { id } = useParams<{ id: string }>();
  const [search] = useSearchParams();
  const wikiParam = search.get('wiki') || undefined;
  const navigate = useNavigate();
  const { data: note, isLoading } = useQuery({
    queryKey: ['note', id, wikiParam],
    queryFn: () => API.note(id!, wikiParam),
    enabled: !!id,
  });

  if (isLoading || !note) {
    return (
      <div className="col" style={{ height: '100%', alignItems: 'center', justifyContent: 'center' }}>
        <div className="card muted rise">Loading neuron…</div>
      </div>
    );
  }

  const outgoing = note.neighbors.filter((n) => n.source === note.id);
  const incoming = note.neighbors.filter((n) => n.target === note.id);

  return (
    <div className="col" style={{ height: '100%', gap: 16 }}>
      {/* header */}
      <div className="row rise" style={{ animationDelay: '0.05s', alignItems: 'flex-start', gap: 16 }}>
        <button className="ghost" onClick={() => navigate(-1)} style={{ padding: '8px 12px', fontSize: 12 }}>
          ← back
        </button>
        <div className="grow">
          <div className="hero" style={{ fontSize: 28, marginBottom: 4 }}>
            {note.title || 'Untitled'}
          </div>
          <div className="mono muted" style={{ fontSize: 12 }}>{note.path}</div>
        </div>
        <div className="controls">
          {wikiParam && (
            <span className="pill" style={{ color: 'var(--teal)' }}>{wikiParam}</span>
          )}
          {note.tags.map((t) => (
            <span className="pill" key={t}>#{t}</span>
          ))}
          {note.source_ref && (
            <span className="pill" style={{ color: 'var(--violet)' }}>ref: {note.source_ref}</span>
          )}
          <span className="pill" style={{ color: note.kind === 'reference' ? 'var(--violet)' : 'var(--muted)' }}>
            {note.kind}
          </span>
        </div>
      </div>

      {/* content */}
      <div className="row" style={{ flex: 1, minHeight: 0, alignItems: 'stretch' }}>
        <div className="col grow" style={{ minWidth: 0 }}>
          <div className="card rise" style={{ animationDelay: '0.1s', flex: 1, overflow: 'auto' }}>
            <MarkdownBody text={note.content} />
          </div>
        </div>

        {/* sidebar */}
        <div className="col" style={{ width: 360, flexShrink: 0, gap: 16 }}>
          {/* synapses */}
          <div className="card rise" style={{ animationDelay: '0.15s' }}>
            <h3>Synapses ({note.neighbors.length})</h3>
            {outgoing.length > 0 && (
              <div style={{ marginBottom: 8 }}>
                <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 4 }}>Outgoing</div>
                {outgoing.map((nb, i) => (
                  <SynapseRow key={`o-${i}`} nb={nb} noteId={note.id} />
                ))}
              </div>
            )}
            {incoming.length > 0 && (
              <div>
                <div className="mono muted" style={{ fontSize: 10, textTransform: 'uppercase', letterSpacing: '0.1em', marginBottom: 4 }}>Incoming</div>
                {incoming.map((nb, i) => (
                  <SynapseRow key={`i-${i}`} nb={nb} noteId={note.id} />
                ))}
              </div>
            )}
          </div>

          {/* actions */}
          <div className="card rise" style={{ animationDelay: '0.2s' }}>
            <h3>Actions</h3>
            <div className="col" style={{ gap: 8 }}>
              <button className="ghost" style={{ width: '100%' }} onClick={() => navigate('/notes')}>Edit in Notes</button>
              <button className="ghost" style={{ width: '100%' }} onClick={() => navigate(`/recall?seed=${encodeURIComponent(note.title || note.path)}`)}>
                Recall from here
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

