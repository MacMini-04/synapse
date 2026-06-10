/** Human relative time. Accepts unix seconds, unix milliseconds, or an ISO string. */
export function timeAgo(ts?: number | string | null): string {
  if (ts == null || ts === '' || ts === 0) return 'never';
  const ms = typeof ts === 'string' ? Date.parse(ts) : ts > 1e12 ? ts : ts * 1000;
  if (!Number.isFinite(ms)) return 'never';
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 45) return 'just now';
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  if (s < 7 * 86400) return `${Math.round(s / 86400)}d ago`;
  return new Date(ms).toLocaleDateString();
}
