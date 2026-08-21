import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { API, type DeviceLoginStart, type MicrosoftConnectionState } from '../lib/api';
import { setToken } from '../lib/auth';
import { errorMessage } from '../lib/errors';

const SERVER_URL = 'http://huntms-01:8765';
const SCOPES = ['User.Read', 'Mail.Read', 'Files.ReadWrite', 'offline_access'];

export default function AccountPage() {
  const queryClient = useQueryClient();
  const [flow, setFlow] = useState<DeviceLoginStart | null>(null);
  const [localState, setLocalState] = useState<MicrosoftConnectionState | null>(null);
  const [loginError, setLoginError] = useState<string | null>(null);

  const connection = useQuery({
    queryKey: ['account-connection'],
    queryFn: API.accountConnection,
    refetchInterval: 15_000,
    retry: false,
  });

  const start = useMutation({
    mutationFn: API.startMicrosoftLogin,
    onMutate: () => { setLocalState('connecting'); setLoginError(null); },
    onSuccess: (started) => { setFlow(started); setLocalState('pending'); },
    onError: (error) => { setLocalState('error'); setLoginError(errorMessage(error, 'Could not start Microsoft sign-in.')); },
  });

  const poll = useQuery({
    queryKey: ['microsoft-device-login', flow?.transaction_id],
    queryFn: () => API.pollMicrosoftLogin(flow!.transaction_id),
    enabled: Boolean(flow),
    retry: false,
    refetchInterval: (query) => query.state.data?.status === 'complete' ? false : Math.max((flow?.interval ?? 5) * 1000, 3000),
  });

  useEffect(() => {
    if (poll.data?.status === 'complete') {
      setToken(poll.data.session_token);
      setLocalState('connected');
      setFlow(null);
      queryClient.invalidateQueries({ queryKey: ['account-connection'] });
    }
  }, [poll.data, queryClient]);

  useEffect(() => {
    if (poll.error) {
      setLocalState('error');
      setLoginError(errorMessage(poll.error, 'Microsoft sign-in could not be completed.'));
      setFlow(null);
    }
  }, [poll.error]);

  const status = localState ?? connection.data?.microsoft.status ?? 'disconnected';
  const serverUrl = connection.data?.server_url || SERVER_URL;

  return (
    <section className="workspace-page account-page">
      <header className="workspace-header">
        <div>
          <div className="eyebrow">Connection / account</div>
          <h1>Desktop connection</h1>
          <p>Connect this desktop to the Synapse service and your Microsoft personal account.</p>
        </div>
      </header>

      <div className="section-block">
        <div className="section-heading"><h2>Synapse server</h2><span className="status-dot connected">available target</span></div>
        <dl className="detail-list">
          <div><dt>Server URL</dt><dd><code>{serverUrl}</code></dd></div>
          <div><dt>Host</dt><dd>huntms-01</dd></div>
        </dl>
        {connection.isLoading && <div className="state-line">Checking server connection…</div>}
        {connection.isError && (
          <div className="inline-error" role="alert">
            Server status is unavailable. The desktop target remains configured as <code>{SERVER_URL}</code>.
          </div>
        )}
      </div>

      <div className="section-block">
        <div className="section-heading">
          <h2>Microsoft account</h2>
          <span className={`status-dot ${status}`}>{status}</span>
        </div>
        {status === 'connected' && (
          <p className="state-line success">
            Connected{connection.data?.microsoft.display_name ? ` as ${connection.data.microsoft.display_name}` : ''}
            {connection.data?.microsoft.email ? ` (${connection.data.microsoft.email})` : ''}.
          </p>
        )}
        {status === 'disconnected' && <p className="state-line">No Microsoft account is connected.</p>}
        {status === 'connecting' && <p className="state-line">Requesting a Microsoft device-login code…</p>}
        {status === 'pending' && <p className="state-line">Waiting for authorization in your browser.</p>}
        {status === 'error' && <div className="inline-error" role="alert">{loginError || connection.data?.microsoft.error || 'Microsoft connection failed.'}</div>}

        {flow && (
          <div className="device-flow" aria-live="polite">
            <div>
              <span className="flabel">Device-login code</span>
              <strong className="device-code">{flow.user_code}</strong>
            </div>
            <div>
              <span className="flabel">Verification link</span>
              <a href={flow.verification_uri} target="_blank" rel="noreferrer">{flow.verification_uri}</a>
            </div>
            <small>Code expires in about {Math.ceil(flow.expires_in / 60)} minutes. Synapse polls every {flow.interval} seconds.</small>
          </div>
        )}

        <div className="permission-block">
          <span className="flabel">Requested permissions</span>
          <div className="scope-list">{SCOPES.map((scope) => <code key={scope}>{scope}</code>)}</div>
          <p>Microsoft tokens remain in the server-side token vault. Access and refresh tokens are never shown in this UI.</p>
        </div>

        <button className="primary" disabled={start.isPending || status === 'pending'} onClick={() => start.mutate()}>
          {status === 'connected' ? 'Reconnect Microsoft' : status === 'pending' ? 'Waiting for Microsoft…' : 'Connect Microsoft'}
        </button>
      </div>
    </section>
  );
}
