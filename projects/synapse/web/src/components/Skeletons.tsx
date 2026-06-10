/**
 * Loading states with a pulse — a synapse mark that breathes while the
 * network wakes, and shimmer bones for list panels.
 */

const SATS = [-90, -18, 54, 126, 198].map((deg) => {
  const a = (deg * Math.PI) / 180;
  return { x: 60 + Math.cos(a) * 36, y: 60 + Math.sin(a) * 36 };
});

/** Concentric rings + a small node-and-edges constellation, centered in a graph frame. */
export function GraphSkeleton({ label = 'waking the network…' }: { label?: string }) {
  return (
    <div className="graph skel-stage" role="status" aria-label="loading graph">
      <svg className="synapse-mark" viewBox="0 0 120 120" width="132" height="132" aria-hidden="true">
        <circle className="ring r1" cx="60" cy="60" r="18" />
        <circle className="ring r2" cx="60" cy="60" r="18" />
        <circle className="ring r3" cx="60" cy="60" r="18" />
        {SATS.map((p, i) => (
          <line key={`w${i}`} className="wire" x1="60" y1="60" x2={p.x} y2={p.y} />
        ))}
        {SATS.map((p, i) => (
          <circle
            key={`s${i}`}
            className="sat"
            cx={p.x}
            cy={p.y}
            r={i % 2 ? 2.4 : 3.2}
            style={{ animationDelay: `${i * 0.28}s` }}
          />
        ))}
        <circle className="core" cx="60" cy="60" r="5" />
      </svg>
      <div className="skel-label mono">{label}</div>
    </div>
  );
}

/** Plain shimmer bars — for text-shaped placeholders inside cards. */
export function SkeletonLines({ rows = 4 }: { rows?: number }) {
  return (
    <div aria-hidden="true" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      {Array.from({ length: rows }, (_, i) => (
        <div
          key={i}
          className="skel"
          style={{ height: 13, width: `${86 - ((i * 17) % 38)}%`, animationDelay: `${i * 0.07}s` }}
        />
      ))}
    </div>
  );
}

/** Two-line item bones matching the Notes/Recall list rows. */
export function SkeletonList({ rows = 7 }: { rows?: number }) {
  return (
    <div className="list" aria-hidden="true">
      {Array.from({ length: rows }, (_, i) => (
        <div className="item" key={i} style={{ cursor: 'default' }}>
          <div
            className="skel"
            style={{ height: 13, width: `${80 - ((i * 19) % 34)}%`, marginBottom: 7, animationDelay: `${i * 0.06}s` }}
          />
          <div
            className="skel"
            style={{ height: 10, width: `${52 - ((i * 13) % 24)}%`, animationDelay: `${i * 0.06 + 0.04}s` }}
          />
        </div>
      ))}
    </div>
  );
}
