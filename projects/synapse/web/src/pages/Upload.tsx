import { useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { API, UploadResult } from '../lib/api';

export default function UploadPage() {
  const qc = useQueryClient();
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<UploadResult[]>([]);
  const input = useRef<HTMLInputElement>(null);

  async function handleFiles(files: FileList | null) {
    if (!files || !files.length) return;
    setError(null);
    for (const file of Array.from(files)) {
      setBusy(true);
      try {
        const r = await API.upload(file);
        setResults((prev) => [r, ...prev]);
      } catch (e: any) {
        setError(e?.response?.data?.detail || e.message || 'upload failed');
      } finally {
        setBusy(false);
      }
    }
    qc.invalidateQueries({ queryKey: ['graph'] });
    qc.invalidateQueries({ queryKey: ['stats'] });
    qc.invalidateQueries({ queryKey: ['notes'] });
  }

  return (
    <div className="col" style={{ maxWidth: 780 }}>
      <div className="hero rise" style={{ animationDelay: '0.05s' }}>ingest into the <em>network</em></div>
      <div className="card rise" style={{ animationDelay: '0.1s' }}>
        <div
          className={`dropzone ${drag ? 'drag' : ''}`}
          onDragOver={(e) => { e.preventDefault(); setDrag(true); }}
          onDragLeave={() => setDrag(false)}
          onDrop={(e) => { e.preventDefault(); setDrag(false); handleFiles(e.dataTransfer.files); }}
          onClick={() => input.current?.click()}
        >
          {busy ? 'Ingesting… the cortex is reading and wiring notes.' : 'Drop any file here, or click to choose. PDFs, images, Office docs, text, code — all accepted.'}
          <input ref={input} type="file" multiple style={{ display: 'none' }} onChange={(e) => handleFiles(e.target.files)} />
        </div>
        {error && <div style={{ color: 'var(--bad)', marginTop: 12 }}>{error}</div>}
      </div>

      {results.map((r, i) => (
        <div className="card rise" key={r.reference_id} style={{ animationDelay: `${0.15 + i * 0.08}s` }}>
          <h3>{r.original_filename}</h3>
          <div className="muted">{r.summary}</div>
          <div style={{ marginTop: 10 }}>
            {r.created.map((p) => <span className="pill" key={p} style={{ color: 'var(--ok)' }}>+ {p}</span>)}
            {r.appended.map((p) => <span className="pill" key={p} style={{ color: 'var(--info)' }}>↻ {p}</span>)}
          </div>
          <div className="muted" style={{ fontSize: 12, marginTop: 8 }}>
            reference node: <a href="#" onClick={(e) => e.preventDefault()}>{r.reference_path}</a>
          </div>
          {r.errors.length > 0 && <div style={{ color: 'var(--bad)', marginTop: 8 }}>{r.errors.join('; ')}</div>}
        </div>
      ))}
    </div>
  );
}
