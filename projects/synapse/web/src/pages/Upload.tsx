import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import { API, UploadResult } from '../lib/api';
import { useWiki } from '../lib/wiki';

/** Mirror of the server's note_id_for: sha1("note:" + vault-relative path). */
async function noteIdForPath(relPath: string): Promise<string> {
  const buf = await crypto.subtle.digest('SHA-1', new TextEncoder().encode(`note:${relPath}`));
  return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, '0')).join('');
}

export default function UploadPage() {
  const qc = useQueryClient();
  const wiki = useWiki();
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<UploadResult[]>([]);
  const [refIds, setRefIds] = useState<Record<string, string>>({}); // reference_path -> note id
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let alive = true;
    (async () => {
      const missing = results.filter((r) => !refIds[r.reference_path]);
      if (!missing.length) return;
      const entries = await Promise.all(
        missing.map(async (r) => [r.reference_path, await noteIdForPath(r.reference_path)] as const),
      );
      if (alive) setRefIds((prev) => ({ ...prev, ...Object.fromEntries(entries) }));
    })();
    return () => { alive = false; };
  }, [results, refIds]);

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

      {results.map((r, i) => {
        const noNotes = r.created.length === 0 && r.appended.length === 0;
        const placeholderSummary = !r.summary || r.summary === '(no plan returned)';
        return (
          <div className="card rise" key={r.reference_id} style={{ animationDelay: `${0.15 + i * 0.08}s` }}>
            <h3>{r.original_filename}</h3>
            {!placeholderSummary && <div className="muted">{r.summary}</div>}
            {noNotes && (
              <div style={{ color: 'var(--gold)', fontSize: 13, marginTop: placeholderSummary ? 0 : 8 }}>
                No notes were derived yet — the original is stored as a reference and a
                librarian task was queued; notes appear when an agent completes it
                (watch the Activity panel on the Graph page).
              </div>
            )}
            <div style={{ marginTop: 10 }}>
              {r.created.map((p) => <span className="pill" key={p} style={{ color: 'var(--ok)' }}>+ {p}</span>)}
              {r.appended.map((p) => <span className="pill" key={p} style={{ color: 'var(--info)' }}>↻ {p}</span>)}
            </div>
            <div className="muted" style={{ fontSize: 12, marginTop: 8 }}>
              reference node:{' '}
              {refIds[r.reference_path] ? (
                <Link
                  to={`/note/${refIds[r.reference_path]}?wiki=${encodeURIComponent(wiki)}`}
                  style={{ color: 'var(--teal)', textDecoration: 'none' }}
                >
                  {r.reference_path} ↗
                </Link>
              ) : (
                r.reference_path
              )}
            </div>
            {r.errors.length > 0 && <div style={{ color: 'var(--bad)', marginTop: 8 }}>{r.errors.join('; ')}</div>}
          </div>
        );
      })}
    </div>
  );
}
