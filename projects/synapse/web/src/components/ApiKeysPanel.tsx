import { useState, type FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { API, API_KEY_SCOPES, type ApiKeyScope, type GeneratedApiKey } from '../lib/api';
import { errorMessage } from '../lib/errors';

export default function ApiKeysPanel() {
  const queryClient = useQueryClient();
  const [label, setLabel] = useState('Knowledge Agent');
  const [scopes, setScopes] = useState<ApiKeyScope[]>(['knowledge.read']);
  const [revealed, setRevealed] = useState<GeneratedApiKey | null>(null);

  const keys = useQuery({ queryKey: ['api-keys'], queryFn: API.apiKeys, retry: false });
  const create = useMutation({
    mutationFn: API.createApiKey,
    onSuccess: (created) => {
      setRevealed(created);
      queryClient.invalidateQueries({ queryKey: ['api-keys'] });
    },
  });

  function toggleScope(scope: ApiKeyScope) {
    setScopes((current) => current.includes(scope) ? current.filter((item) => item !== scope) : [...current, scope]);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!label.trim() || scopes.length === 0 || create.isPending) return;
    setRevealed(null);
    create.reset();
    create.mutate({ label: label.trim(), scopes });
  }

  function dismissSecret() {
    setRevealed(null);
    create.reset();
  }

  return (
    <div className="card rise api-key-panel" style={{ animationDelay: '0.3s' }}>
      <h3>API keys</h3>
      <p className="muted" style={{ marginTop: 0 }}>
        Create scoped credentials for external clients. The secret is returned once and is never stored by this UI.
      </p>

      {keys.isLoading && <div className="state-line">Loading API key metadata…</div>}
      {keys.isError && <div className="inline-error" role="alert">{errorMessage(keys.error, 'Could not load API keys.')}</div>}
      {keys.isSuccess && keys.data.length === 0 && <div className="empty-state compact"><span>No API keys have been created.</span></div>}
      {keys.data && keys.data.length > 0 && (
        <div className="key-list">
          {keys.data.map((key) => (
            <div className="key-row" key={key.key_id}>
              <div><strong>{key.label || 'Unnamed key'}</strong><code>{key.key_id}</code></div>
              <div className="scope-list">{key.scopes.map((scope) => <code key={scope}>{scope}</code>)}</div>
              <small>{key.revoked_at ? 'revoked' : `created ${new Date(key.created_at).toLocaleDateString()}`}</small>
            </div>
          ))}
        </div>
      )}

      <form className="key-create" onSubmit={submit}>
        <div className="field">
          <label className="flabel" htmlFor="api-key-label">Key label</label>
          <input id="api-key-label" value={label} onChange={(event) => setLabel(event.target.value)} />
        </div>
        <fieldset>
          <legend className="flabel">Scopes</legend>
          {API_KEY_SCOPES.map((scope) => (
            <label className="check" key={scope}>
              <input type="checkbox" checked={scopes.includes(scope)} onChange={() => toggleScope(scope)} />
              <code>{scope}</code>
            </label>
          ))}
        </fieldset>
        <div className="one-time-warning"><strong>One-time display.</strong> Copy the new key before dismissing it. It cannot be shown again.</div>
        {create.isError && <div className="inline-error" role="alert">{errorMessage(create.error, 'Could not create API key.')}</div>}
        <button className="primary" type="submit" disabled={!label.trim() || scopes.length === 0 || create.isPending}>
          {create.isPending ? 'Creating…' : 'Create API key'}
        </button>
      </form>

      {revealed && (
        <div className="secret-reveal" role="status">
          <strong>Copy this key now</strong>
          <code>{revealed.token}</code>
          <div className="controls">
            <button type="button" onClick={() => navigator.clipboard?.writeText(revealed.token)}>Copy key</button>
            <button type="button" className="primary" onClick={dismissSecret}>I have saved it — dismiss</button>
          </div>
          <small>Dismissal clears the secret from UI state. Only key ID and scopes remain visible.</small>
        </div>
      )}
    </div>
  );
}
