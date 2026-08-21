import { useState, type FormEvent } from 'react';
import { useMutation } from '@tanstack/react-query';
import ReactMarkdown from 'react-markdown';
import { API, type KnowledgeChatMessage, type KnowledgeCitation } from '../lib/api';
import { errorMessage } from '../lib/errors';

interface ChatEntry extends KnowledgeChatMessage {
  id: string;
  citations?: KnowledgeCitation[];
}

function sourceHref(uri?: string | null): string | null {
  if (!uri) return null;
  try {
    const parsed = new URL(uri);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? uri : null;
  } catch {
    return null;
  }
}

export default function KnowledgeAgentPage() {
  const [entries, setEntries] = useState<ChatEntry[]>([]);
  const [draft, setDraft] = useState('');
  const [localError, setLocalError] = useState<string | null>(null);

  const chat = useMutation({
    mutationFn: API.knowledgeChat,
    onSuccess: (response) => {
      const answer = response.choices[0]?.message;
      if (!answer) {
        setLocalError('The endpoint returned no agent answer.');
        return;
      }
      setEntries((current) => [...current, {
        ...answer,
        id: response.id,
        citations: response.citations ?? [],
      }]);
    },
    onError: (error) => setLocalError(errorMessage(error, 'The Knowledge Agent request failed.')),
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    const content = draft.trim();
    if (!content || chat.isPending) return;
    const user: ChatEntry = { id: crypto.randomUUID(), role: 'user', content };
    const next = [...entries, user];
    setEntries(next);
    setDraft('');
    setLocalError(null);
    chat.mutate(next.map(({ role, content: text }) => ({ role, content: text })));
  }

  return (
    <section className="workspace-page chat-page">
      <header className="workspace-header">
        <div>
          <div className="eyebrow">synapse-knowledge</div>
          <h1>Knowledge Agent</h1>
          <p>Ask read-only questions across your connected knowledge sources. Answers retain source attribution.</p>
        </div>
        <code className="endpoint-label">POST /v1/chat/completions</code>
      </header>

      <div className="chat-log" aria-live="polite">
        {entries.length === 0 && !chat.isPending && (
          <div className="empty-state">
            <strong>No conversation yet.</strong>
            <span>Try “What active deals are mentioned in my inbox?”</span>
          </div>
        )}
        {entries.map((entry) => (
          <article className={`chat-entry ${entry.role}`} key={entry.id}>
            <div className="message-label">{entry.role === 'assistant' ? 'Knowledge Agent' : 'You'}</div>
            <div className="message-body"><ReactMarkdown>{entry.content}</ReactMarkdown></div>
            {entry.role === 'assistant' && entry.citations && entry.citations.length > 0 && (
              <div className="source-panel">
                <div className="flabel">Sources</div>
                <ol>
                  {entry.citations.map((citation, index) => {
                    const href = sourceHref(citation.uri);
                    const title = citation.title || citation.source_id || citation.provider;
                    return (
                      <li key={`${citation.marker}-${citation.source_id || index}`}>
                        <span className="source-marker">{citation.marker || `[${index + 1}]`}</span>
                        {href ? <a href={href} target="_blank" rel="noreferrer">{title}</a> : <span>{title}</span>}
                        <small>{citation.provider}{citation.excerpt ? ` · ${citation.excerpt}` : ''}</small>
                      </li>
                    );
                  })}
                </ol>
              </div>
            )}
          </article>
        ))}
        {chat.isPending && <div className="state-line agent-working">Knowledge Agent is retrieving sources…</div>}
      </div>

      {localError && (
        <div className="local-ui-error" role="alert">
          <strong>Local UI error</strong>
          <span>{localError}</span>
          <button type="button" className="ghost" onClick={() => setLocalError(null)}>Dismiss</button>
        </div>
      )}

      <form className="chat-composer" onSubmit={submit}>
        <label className="flabel" htmlFor="knowledge-question">Message</label>
        <textarea
          id="knowledge-question"
          rows={3}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          placeholder="Ask a question about your connected knowledge…"
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey) {
              event.preventDefault();
              event.currentTarget.form?.requestSubmit();
            }
          }}
        />
        <div className="composer-actions">
          <span>Enter to send · Shift+Enter for a new line</span>
          <button className="primary" type="submit" disabled={!draft.trim() || chat.isPending}>Send</button>
        </div>
      </form>
    </section>
  );
}
