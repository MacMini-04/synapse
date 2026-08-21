import { useState, type FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { API, type CreateKnowledgeProductBody } from '../lib/api';
import { errorMessage } from '../lib/errors';

function sourceScope(selectors: Record<string, unknown>): string {
  const source = typeof selectors.source === 'string' ? selectors.source : 'connected sources';
  const folders = Array.isArray(selectors.folders) ? selectors.folders.filter((value): value is string => typeof value === 'string') : [];
  return folders.length ? `${source} · ${folders.join(', ')}` : source;
}

export default function KnowledgeProductsPage() {
  const queryClient = useQueryClient();
  const [request, setRequest] = useState('');
  const [source, setSource] = useState('email');
  const [folder, setFolder] = useState('Inbox');
  const [cadence, setCadence] = useState('hourly');
  const [citationPolicy, setCitationPolicy] = useState('source-link-required');
  const [formError, setFormError] = useState<string | null>(null);

  const products = useQuery({
    queryKey: ['knowledge-products'],
    queryFn: API.knowledgeProducts,
    retry: false,
  });

  const create = useMutation({
    mutationFn: (body: CreateKnowledgeProductBody) => API.createKnowledgeProduct(body),
    onSuccess: () => {
      setRequest('');
      setFormError(null);
      queryClient.invalidateQueries({ queryKey: ['knowledge-products'] });
    },
    onError: (error) => setFormError(errorMessage(error, 'Could not create the knowledge product.')),
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!request.trim() || create.isPending) return;
    setFormError(null);
    create.mutate({
      request: request.trim(),
      source_selectors: source === 'email' ? { source, folders: [folder] } : { source },
      desired_views: [{ name: 'summary' }],
      update_cadence: cadence,
      citation_policy: citationPolicy,
    });
  }

  return (
    <section className="workspace-page products-page">
      <header className="workspace-header">
        <div>
          <div className="eyebrow">Maintained outputs</div>
          <h1>Knowledge Products</h1>
          <p>Create durable, source-scoped requests that maintain their own destination wiki.</p>
        </div>
      </header>

      <form className="section-block product-form" onSubmit={submit}>
        <div className="section-heading"><h2>New request</h2></div>
        <div className="field">
          <label className="flabel" htmlFor="product-request">What should Synapse maintain?</label>
          <input
            id="product-request"
            value={request}
            onChange={(event) => setRequest(event.target.value)}
            placeholder="active deals from my inbox"
          />
        </div>
        <div className="form-row compact-fields">
          <div className="field">
            <label className="flabel" htmlFor="product-source">Source scope</label>
            <select id="product-source" value={source} onChange={(event) => setSource(event.target.value)}>
              <option value="email">Microsoft email</option>
              <option value="onedrive">OneDrive files</option>
              <option value="all">All connected sources</option>
            </select>
          </div>
          {source === 'email' && (
            <div className="field">
              <label className="flabel" htmlFor="product-folder">Mail folder</label>
              <select id="product-folder" value={folder} onChange={(event) => setFolder(event.target.value)}>
                <option>Inbox</option><option>Archive</option><option>Sent Items</option>
              </select>
            </div>
          )}
          <div className="field">
            <label className="flabel" htmlFor="product-cadence">Update cadence</label>
            <select id="product-cadence" value={cadence} onChange={(event) => setCadence(event.target.value)}>
              <option value="hourly">Hourly</option><option value="daily">Daily</option><option value="manual">Manual</option>
            </select>
          </div>
          <div className="field">
            <label className="flabel" htmlFor="citation-policy">Citation policy</label>
            <select id="citation-policy" value={citationPolicy} onChange={(event) => setCitationPolicy(event.target.value)}>
              <option value="source-link-required">Source link required</option>
              <option value="source-id-required">Source ID required</option>
            </select>
          </div>
        </div>
        {formError && <div className="inline-error" role="alert">{formError}</div>}
        <div><button className="primary" type="submit" disabled={!request.trim() || create.isPending}>{create.isPending ? 'Creating…' : 'Create product'}</button></div>
      </form>

      <div className="section-block">
        <div className="section-heading"><h2>Requests</h2><span className="count-label">{products.data?.length ?? 0}</span></div>
        {products.isLoading && <div className="state-line">Loading knowledge products…</div>}
        {products.isError && (
          <div className="inline-error" role="alert">
            <span>{errorMessage(products.error, 'Could not load knowledge products.')}</span>
            <button className="ghost" onClick={() => products.refetch()}>Retry</button>
          </div>
        )}
        {products.isSuccess && products.data.length === 0 && (
          <div className="empty-state"><strong>No knowledge products.</strong><span>Create a maintained request above.</span></div>
        )}
        {products.data && products.data.length > 0 && (
          <div className="product-table-wrap">
            <table className="product-table">
              <thead><tr><th>Request</th><th>Status</th><th>Source scope</th><th>Wiki ID</th><th>Citation policy</th></tr></thead>
              <tbody>
                {products.data.map((product) => (
                  <tr key={product.product_id}>
                    <td><strong>{product.request}</strong><small>{product.update_cadence} · revision {product.revision}</small></td>
                    <td><span className={`status-dot ${product.status}`}>{product.status}</span></td>
                    <td>{sourceScope(product.source_selectors)}</td>
                    <td><code>{product.destination_wiki_id}</code></td>
                    <td><code>{product.citation_policy}</code></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </section>
  );
}
