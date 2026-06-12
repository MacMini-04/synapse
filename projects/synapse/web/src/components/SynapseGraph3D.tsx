import { useEffect, useMemo, useRef, useState, useCallback } from 'react';
import type { CSSProperties, MutableRefObject } from 'react';
import { Canvas, useFrame, useThree } from '@react-three/fiber';
import { OrbitControls, Html, Billboard, useTexture } from '@react-three/drei';
import { EffectComposer, Bloom } from '@react-three/postprocessing';
import * as THREE from 'three';
import type { GraphData, GraphNode, GraphEdge } from '../lib/api';

/* ------------------------------------------------------------------ layout */

function fibonacciSphere(nodes: GraphNode[], R = 22) {
  const pos: Record<string, THREE.Vector3> = {};
  const N = nodes.length;
  const phi = Math.PI * (3 - Math.sqrt(5)); // golden angle

  for (let i = 0; i < N; i++) {
    const y = N === 1 ? 0 : 1 - (i / (N - 1)) * 2;
    const radius = Math.sqrt(Math.max(0, 1 - y * y));
    const theta = phi * i;
    const x = Math.cos(theta) * radius;
    const z = Math.sin(theta) * radius;
    const jitter = 0.08;
    pos[nodes[i].id] = new THREE.Vector3(
      (x + (Math.random() - 0.5) * jitter) * R,
      (y + (Math.random() - 0.5) * jitter) * R,
      (z + (Math.random() - 0.5) * jitter) * R,
    );
  }
  return pos;
}

export interface ClusterPlacement { id: string; center: THREE.Vector3; radius: number; count: number }
export interface GraphLayout { pos: Record<string, THREE.Vector3>; clusters: ClusterPlacement[]; sceneRadius: number }

/** Per-wiki metadata for nameplates + the pinned index-orb card. */
export interface ClusterMetaEntry {
  name: string;
  color: string;
  status?: string;
  notes?: number;
  synapses?: number;
  sync?: string;  // e.g. "git · ok", "none"
}

// Constellation mode: every wiki gets its own fibonacci sphere on a ring.
// The master cluster never takes a ring slot — it IS the center.
function buildLayout(data: GraphData, clustered: boolean): GraphLayout {
  if (!clustered) {
    const pos = fibonacciSphere(data.nodes, 22);
    // the cluster's real index note (and the legacy synthetic anchor) sit at the center
    for (const n of data.nodes) {
      if (n.kind === 'index' || n.id === '__index__') pos[n.id] = new THREE.Vector3(0, 0, 0);
    }
    return { pos, clusters: [], sceneRadius: 22 };
  }
  const groups = new Map<string, GraphNode[]>();
  for (const n of data.nodes) {
    const gid = n.wiki || 'default';
    const arr = groups.get(gid);
    if (arr) arr.push(n);
    else groups.set(gid, [n]);
  }
  const master = groups.get('master');
  groups.delete('master');
  const K = groups.size;
  const radii = new Map<string, number>();
  let maxR = 0;
  groups.forEach((ns, gid) => {
    const r = Math.min(16, 6 + Math.sqrt(ns.length) * 1.8);
    radii.set(gid, r);
    maxR = Math.max(maxR, r);
  });
  const ringR = K <= 1 ? 0 : Math.max(maxR * 2.2, (K * maxR * 2.4) / (2 * Math.PI));
  const pos: Record<string, THREE.Vector3> = {};
  const clusters: ClusterPlacement[] = [];
  let gi = 0;
  groups.forEach((ns, gid) => {
    const ang = (gi / Math.max(1, K)) * Math.PI * 2;
    const center = new THREE.Vector3(
      Math.cos(ang) * ringR,
      (gi % 2 === 0 ? 1 : -1) * maxR * 0.3,
      Math.sin(ang) * ringR,
    );
    const sub = fibonacciSphere(ns, radii.get(gid)!);
    for (const n of ns) pos[n.id] = sub[n.id].add(center);
    // the cluster's index note anchors its center
    for (const n of ns) {
      if (n.kind === 'index') pos[n.id] = center.clone();
    }
    clusters.push({ id: gid, center, radius: radii.get(gid)!, count: ns.length });
    gi += 1;
  });
  let masterR = 0;
  if (master && master.length > 0) {
    masterR = Math.min(10, 3 + Math.sqrt(master.length) * 1.4);
    const sub = fibonacciSphere(master, masterR);
    for (const n of master) pos[n.id] = sub[n.id];
    // the master index sits exactly at the origin — the constellation center
    for (const n of master) {
      if (n.kind === 'index') pos[n.id] = new THREE.Vector3(0, 0, 0);
    }
    clusters.push({ id: 'master', center: new THREE.Vector3(0, 0, 0), radius: masterR, count: master.length });
  }
  if (data.nodes.some((n) => n.id === '__index__')) {
    pos['__index__'] = new THREE.Vector3(0, 0, 0); // legacy synthetic anchor
  }
  return { pos, clusters, sceneRadius: Math.max(ringR + maxR, masterR) };
}

/* ------------------------------------------------------------------ colors */

const C = {
  note: new THREE.Color('#8a9aaa'),
  noteBorder: new THREE.Color('#aab8cc'),
  ref: new THREE.Color('#a090c0'),
  refBorder: new THREE.Color('#c0b0e0'),
  gold: new THREE.Color('#d4a843'),
  teal: new THREE.Color('#3dbaaa'),
  fire: new THREE.Color('#ffd96e'),
  link: new THREE.Color('#607080'),
  tag: new THREE.Color('#3dbaaa'),
  semantic: new THREE.Color('#6a8a5a'),
  learned: new THREE.Color('#c8a850'),
  bridge: new THREE.Color('#ffd96e'),
  index: new THREE.Color('#ffd96e'),
  center: new THREE.Color('#ffffff'),
  dim: new THREE.Color('#101418'),
};

function edgeColor(type: string) {
  switch (type) {
    case 'tag': return C.tag;
    case 'semantic': return C.semantic;
    case 'learned': return C.learned;
    case 'bridge': return C.bridge;
    case 'index': return C.index;
    default: return C.link;
  }
}

/* --------------------------------------------------------- motion constants */

// Idle micro-pulse: alpha-function spike envelope p = x·e^(1−x) — the shape of
// a real EPSP. Fast rise (~τ), long organic decay; hard-zero by PULSE_LIFE.
const PULSE_TAU = 0.28;
const PULSE_LIFE = 1.6;
const PULSE_NEIGHBOR_DELAY = 0.12;

function spike(dt: number): number {
  if (dt <= 0 || dt >= PULSE_LIFE) return 0;
  const x = dt / PULSE_TAU;
  let p = x * Math.exp(1 - x);
  const fade = (PULSE_LIFE - dt) / 0.35;
  if (fade < 1) p *= fade;
  return p;
}

// Heartbeat: ±6% brightness, ~4s period, phase-offset per node → shimmer.
const HEART_OMEGA = (Math.PI * 2) / 4;
const HEART_AMP = 0.06;

// Ambient signal packets gliding along edges.
const PACKET_COUNT = 16;

function usePrefersReducedMotion(): MutableRefObject<boolean> {
  const ref = useRef(false);
  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return;
    const mq = window.matchMedia('(prefers-reduced-motion: reduce)');
    ref.current = mq.matches;
    const onChange = (e: MediaQueryListEvent) => { ref.current = e.matches; };
    mq.addEventListener?.('change', onChange);
    return () => mq.removeEventListener?.('change', onChange);
  }, []);
  return ref;
}

/* --------------------------------------------------------- pinned card style */

const cardStyle: CSSProperties = {
  pointerEvents: 'auto',
  minWidth: 190,
  maxWidth: 248,
  padding: '11px 13px 12px',
  background: 'rgba(13, 15, 18, 0.78)',
  backdropFilter: 'blur(12px) saturate(1.25)',
  WebkitBackdropFilter: 'blur(12px) saturate(1.25)',
  border: '1px solid rgba(212, 168, 67, 0.38)',
  borderRadius: 10,
  boxShadow: [
    'inset 0 1px 0 rgba(255, 217, 110, 0.16)',
    '0 0 0 1px rgba(212, 168, 67, 0.06)',
    '0 0 28px rgba(212, 168, 67, 0.10)',
    '0 18px 44px rgba(0, 0, 0, 0.55)',
  ].join(', '),
  color: 'var(--ink, #e8e4dc)',
  animation: 'riseIn 0.28s cubic-bezier(0.22, 1, 0.36, 1) both',
};

const cardTitleStyle: CSSProperties = {
  fontFamily: "var(--font-display, 'Instrument Serif', serif)",
  fontSize: 16,
  lineHeight: 1.25,
  letterSpacing: '0.01em',
  overflowWrap: 'anywhere',
  paddingRight: 4,
};

const cardMetaStyle: CSSProperties = {
  marginTop: 5,
  fontFamily: "var(--font-mono, 'JetBrains Mono', monospace)",
  fontSize: 10,
  letterSpacing: '0.08em',
  textTransform: 'uppercase',
  color: 'var(--muted, #7a8290)',
};

const cardCloseStyle: CSSProperties = {
  flexShrink: 0,
  marginTop: -2,
  marginRight: -4,
  width: 20,
  height: 20,
  lineHeight: '18px',
  textAlign: 'center',
  background: 'transparent',
  border: 0,
  borderRadius: 6,
  color: 'var(--muted, #7a8290)',
  fontFamily: "var(--font-mono, 'JetBrains Mono', monospace)",
  fontSize: 13,
  cursor: 'pointer',
  padding: 0,
};

const cardOpenStyle: CSSProperties = {
  marginTop: 10,
  display: 'inline-block',
  padding: '4px 10px',
  background: 'rgba(212, 168, 67, 0.10)',
  border: '1px solid rgba(212, 168, 67, 0.42)',
  borderRadius: 6,
  color: 'var(--gold, #d4a843)',
  fontFamily: "var(--font-mono, 'JetBrains Mono', monospace)",
  fontSize: 11,
  letterSpacing: '0.05em',
  cursor: 'pointer',
};

/* ------------------------------------------------------------------ scene */

function GraphScene({
  data,
  layout,
  activations,
  onSelect,
  wikiColors,
  clusterMeta,
  currentWiki,
  pinnedId,
  librarianFocus,
  librarianRecent,
}: {
  data: GraphData;
  layout: GraphLayout;
  activations?: Record<string, number>;
  onSelect?: (id: string) => void;
  wikiColors?: Record<string, string>;
  clusterMeta?: Record<string, ClusterMetaEntry>;
  currentWiki?: string;
  pinnedId?: string | null;
  librarianFocus?: Record<string, number>;
  librarianRecent?: Record<string, number>;
}) {
  const { camera, gl } = useThree();
  const groupRef = useRef<THREE.Group>(null);
  const nodeMeshRef = useRef<THREE.InstancedMesh>(null);
  const halosRef = useRef<(THREE.Mesh | null)[]>([]);
  const edgeLineRef = useRef<THREE.LineSegments>(null);
  const packetsRef = useRef<THREE.Points>(null);
  const [hovered, setHovered] = useState<string | null>(null);
  const [pinned, setPinned] = useState<string | null>(null);
  const hoveredRef = useRef<string | null>(null);
  const firingRef = useRef(false);
  const nextPulseRef = useRef(0); // 0 → reschedule on next frame
  const downPos = useRef({ x: 0, y: 0 });
  const reducedMotion = usePrefersReducedMotion();
  const raycaster = useMemo(() => new THREE.Raycaster(), []);
  const mouse = useMemo(() => new THREE.Vector2(), []);

  const pos = layout.pos;
  const clusteredMode = layout.clusters.length > 0;

  // search / external selection pins the node's card in-scene
  useEffect(() => {
    if (pinnedId) setPinned(pinnedId);
  }, [pinnedId]);

  /* Index-orb sizes scale with what they anchor — a fixed-size orb dwarfs a
     three-note cluster and vanishes in a dense one. */
  const orbSizes = useMemo(() => {
    const byWiki: Record<string, number> = {};
    for (const c of layout.clusters) {
      byWiki[c.id] = Math.min(1.5, Math.max(0.7, c.radius * 0.11));
    }
    return {
      byWiki,
      master: Math.min(3.2, Math.max(1.6, layout.sceneRadius * 0.055)),
      single: Math.min(2.5, Math.max(0.9, 0.6 + Math.sqrt(data.nodes.length) * 0.16)),
    };
  }, [layout, data.nodes.length]);

  const validEdges = useMemo(() => {
    const nodeIds = new Set(data.nodes.map((n) => n.id));
    return data.edges.filter((e) => nodeIds.has(e.source) && nodeIds.has(e.target));
  }, [data]);

  /* ---- topology: index map, adjacency, per-edge typed arrays (preallocated) */
  const topo = useMemo(() => {
    const index = new Map<string, number>();
    data.nodes.forEach((n, i) => index.set(n.id, i));
    const adj: number[][] = data.nodes.map(() => []);
    const E = validEdges.length;
    const eSrc = new Int32Array(E);
    const eTgt = new Int32Array(E);
    const eCol = new Float32Array(E * 3);
    const eLen = new Float32Array(E);
    const cumW = new Float64Array(E);
    let acc = 0;
    for (let i = 0; i < E; i++) {
      const e = validEdges[i];
      const s = index.get(e.source)!;
      const t = index.get(e.target)!;
      eSrc[i] = s; eTgt[i] = t;
      adj[s].push(t); adj[t].push(s);
      const c = edgeColor(e.type);
      eCol[i * 3] = c.r; eCol[i * 3 + 1] = c.g; eCol[i * 3 + 2] = c.b;
      eLen[i] = pos[e.source].distanceTo(pos[e.target]);
      acc += Math.max(0.05, e.weight || 0.5); // weight-biased respawn lottery
      cumW[i] = acc;
    }
    return { index, adj, eSrc, eTgt, eCol, eLen, cumW, totalW: acc };
  }, [data.nodes, validEdges, layout]);

  /* ---- per-node base colors (wiki-tinted in constellation mode) */
  const baseColors = useMemo(
    () => data.nodes.map((n) => {
      if (n.kind === 'index') return C.center;
      if (wikiColors && n.wiki && wikiColors[n.wiki]) {
        const c = new THREE.Color(wikiColors[n.wiki]);
        if (n.kind === 'reference') c.lerp(new THREE.Color('#ffffff'), 0.3);
        return c;
      }
      return n.kind === 'reference' ? C.ref : C.note;
    }),
    [data.nodes, wikiColors],
  );

  /* ---- librarian activity: node index → since-timestamp */
  const focusIdx = useMemo(() => {
    const m = new Map<number, number>();
    if (librarianFocus) {
      for (const [nid, t0] of Object.entries(librarianFocus)) {
        const i = topo.index.get(nid);
        if (i !== undefined) m.set(i, t0);
      }
    }
    return m;
  }, [librarianFocus, topo]);

  const recentIdx = useMemo(() => {
    const m = new Map<number, number>();
    if (librarianRecent) {
      for (const [nid, t0] of Object.entries(librarianRecent)) {
        const i = topo.index.get(nid);
        if (i !== undefined) m.set(i, t0);
      }
    }
    return m;
  }, [librarianRecent, topo]);

  /* ---- animation state: typed arrays mutated in useFrame, never re-rendered */
  const anim = useMemo(() => {
    const N = data.nodes.length;
    const pulseT0 = new Float32Array(N).fill(-1);
    return {
      act: new Float32Array(N),    // current recall activations
      ghost: new Float32Array(N),  // last recall pattern, lingering
      pulseT0,                     // onset time per node (-1 = inactive)
      pulseP: new Float32Array(N), // current pulse intensity (for edges)
    };
  }, [data]);

  /* ---- activations → typed array; capture ghost on non-empty → empty */
  useEffect(() => {
    const keys = activations ? Object.keys(activations) : [];
    const isFiring = keys.length > 0;
    if (isFiring) {
      anim.act.fill(0);
      for (const k of keys) {
        const i = topo.index.get(k);
        if (i !== undefined) anim.act[i] = activations![k];
      }
      anim.ghost.fill(0);     // a new recall replaces any lingering ghost
      anim.pulseT0.fill(-1);  // suppress idle pulses while really firing
      anim.pulseP.fill(0);
    } else if (firingRef.current) {
      anim.ghost.set(anim.act); // keep last firing pattern as a faint ghost
      anim.act.fill(0);
      nextPulseRef.current = 0; // resume idle pulses after a breath
    }
    firingRef.current = isFiring;
  }, [activations, anim, topo]);

  /* ---- edge geometry (positions shared with the packet system) */
  const edgeBundle = useMemo(() => {
    const E = validEdges.length;
    const positions = new Float32Array(Math.max(1, E) * 6);
    const colors = new Float32Array(Math.max(1, E) * 6);
    for (let i = 0; i < E; i++) {
      const e = validEdges[i];
      const s = pos[e.source];
      const t = pos[e.target];
      const base = i * 6;
      positions[base] = s.x; positions[base + 1] = s.y; positions[base + 2] = s.z;
      positions[base + 3] = t.x; positions[base + 4] = t.y; positions[base + 5] = t.z;
      const col = edgeColor(e.type);
      colors[base] = col.r; colors[base + 1] = col.g; colors[base + 2] = col.b;
      colors[base + 3] = col.r; colors[base + 4] = col.g; colors[base + 5] = col.b;
    }
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3));
    geometry.setAttribute('color', new THREE.BufferAttribute(colors, 3));
    return { geometry, positions };
  }, [validEdges, layout]);

  /* ---- ambient packet buffers (one THREE.Points, mutated in useFrame) */
  const pk = useMemo(() => ({
    pos: new Float32Array(PACKET_COUNT * 3),
    col: new Float32Array(PACKET_COUNT * 3),
    edge: new Int32Array(PACKET_COUNT).fill(-1),
    t: new Float32Array(PACKET_COUNT),
    spd: new Float32Array(PACKET_COUNT),
    colDirty: false,
  }), [data]);

  const packetGeo = useMemo(() => {
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.BufferAttribute(pk.pos, 3));
    g.setAttribute('color', new THREE.BufferAttribute(pk.col, 3));
    return g;
  }, [pk]);

  const spawnPacket = useCallback((k: number, randomPhase: boolean) => {
    const E = validEdges.length;
    if (E === 0) { pk.edge[k] = -1; return; }
    // weight-biased pick: binary search the cumulative-weight table
    const r = Math.random() * topo.totalW;
    let lo = 0, hi = E - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (topo.cumW[mid] < r) lo = mid + 1; else hi = mid;
    }
    pk.edge[k] = lo;
    pk.t[k] = randomPhase ? Math.random() : 0;
    const w = Math.min(2.5, Math.max(0.15, validEdges[lo].weight || 0.5));
    const worldSpeed = 1.6 + w * 2.2; // units/s, clamped via w — slow, glandular
    pk.spd[k] = worldSpeed / Math.max(0.001, topo.eLen[lo]);
    const b = lo * 3, o = k * 3;
    pk.col[o] = topo.eCol[b] * 1.7;
    pk.col[o + 1] = topo.eCol[b + 1] * 1.7;
    pk.col[o + 2] = topo.eCol[b + 2] * 1.7;
    pk.colDirty = true;
  }, [validEdges, topo, pk]);

  /* ---- pointer interaction */
  const onPointerMove = useCallback((e: PointerEvent) => {
    const rect = gl.domElement.getBoundingClientRect();
    mouse.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
    mouse.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
    if (!nodeMeshRef.current) return;
    raycaster.setFromCamera(mouse, camera);
    const hits = raycaster.intersectObject(nodeMeshRef.current);
    if (hits.length > 0) {
      const idx = hits[0].instanceId ?? 0;
      const n = data.nodes[idx];
      if (n) { hoveredRef.current = n.id; setHovered(n.id); }
    } else {
      hoveredRef.current = null;
      setHovered(null);
    }
  }, [camera, data.nodes, gl.domElement, mouse, raycaster]);

  const onPointerDown = useCallback((e: PointerEvent) => {
    downPos.current.x = e.clientX;
    downPos.current.y = e.clientY;
  }, []);

  // Click pins the tooltip; clicking empty space unpins. Orbit drags ignored.
  const onClick = useCallback((e: MouseEvent) => {
    const dx = e.clientX - downPos.current.x;
    const dy = e.clientY - downPos.current.y;
    if (dx * dx + dy * dy > 36) return; // it was a drag, not a click
    setPinned(hoveredRef.current);
  }, []);

  useEffect(() => {
    const canvas = gl.domElement;
    canvas.addEventListener('pointermove', onPointerMove);
    canvas.addEventListener('pointerdown', onPointerDown);
    canvas.addEventListener('click', onClick);
    return () => {
      canvas.removeEventListener('pointermove', onPointerMove);
      canvas.removeEventListener('pointerdown', onPointerDown);
      canvas.removeEventListener('click', onClick);
    };
  }, [gl.domElement, onPointerMove, onPointerDown, onClick]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setPinned(null); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const dummy = useMemo(() => new THREE.Object3D(), []);
  const dummyColor = useMemo(() => new THREE.Color(), []);
  const scratchColor = useMemo(() => new THREE.Color(), []);

  /* ------------------------------------------------------------ main frame */
  useFrame((state, delta) => {
    const mesh = nodeMeshRef.current;
    if (!mesh) return;
    if (!mesh.instanceColor || !mesh.instanceMatrix) return;

    const N = data.nodes.length;
    const time = state.clock.elapsedTime;
    const firing = firingRef.current;
    const reduced = reducedMotion.current;
    const { act, ghost, pulseT0, pulseP } = anim;

    /* ---------- schedule idle micro-pulses (suppressed during real recall) */
    if (!firing && !reduced && N > 0) {
      if (nextPulseRef.current <= 0) {
        nextPulseRef.current = time + 1.5 + Math.random() * 2;
      } else if (time >= nextPulseRef.current) {
        let center = Math.floor(Math.random() * N);
        let attempts = 0;
        while (data.nodes[center]?.kind === 'index' && attempts < N) {
          center = (center + 1) % N;
          attempts++;
        }
        if (data.nodes[center]?.kind !== 'index') {
          pulseT0[center] = time;
          const nbrs = topo.adj[center];
          for (let k = 0; k < nbrs.length; k++) {
            // propagating spike: neighbors fire ~120ms later, slightly ragged
            pulseT0[nbrs[k]] = time + PULSE_NEIGHBOR_DELAY + Math.random() * 0.08;
          }
        }
        nextPulseRef.current = time + 3 + Math.random() * 2;
      }
    }

    const indexIdx = topo.index.get('__index__');

    for (let i = 0; i < N; i++) {
      const n = data.nodes[i];
      const isIndex = n.kind === 'index';
      const a = act[i];
      const isFired = firing && a > 0;
      const isHi = hovered === n.id || pinned === n.id;
      // index orbs: master dominates the origin; cluster indexes anchor their
      // centers; sizes are relative to the scene (see orbSizes).
      const isMasterIndex = isIndex && (n.wiki === 'master' || n.id === '__index__');
      const baseS = isIndex
        ? (clusteredMode
            ? (isMasterIndex ? orbSizes.master : (orbSizes.byWiki[n.wiki || ''] ?? 1.1))
            : orbSizes.single)
        : 0.14 + Math.min(0.18, Math.log2(2 + n.degree) * 0.06);

      /* ---------- idle micro-pulse envelope ---------- */
      let p = 0;
      const t0 = pulseT0[i];
      if (!firing && !isIndex && t0 >= 0) {
        const dt = time - t0;
        if (dt >= PULSE_LIFE) {
          pulseT0[i] = -1;
        } else {
          p = spike(dt);
        }
      }
      pulseP[i] = p;

      /* ---------- node color ---------- */
      if (isIndex) {
        dummyColor.copy(C.center).lerp(C.gold, 0.35 + 0.15 * Math.sin(time * 1.5));
      } else if (isFired) {
        dummyColor.copy(C.fire).lerp(C.gold, 1 - a);
      } else if (isHi) {
        dummyColor.copy(n.kind === 'reference' ? C.refBorder : C.fire);
      } else if (firing) {
        dummyColor.copy(C.dim);
      } else {
        dummyColor.copy(baseColors[i]);
        const g = ghost[i];
        if (g > 0) dummyColor.lerp(C.gold, 0.1 + 0.06 * g); // ~10% recall ghost
        if (p > 0) {
          scratchColor.copy(C.gold).lerp(C.fire, p); // gold → fire at peak
          dummyColor.lerp(scratchColor, Math.min(1, p));
        }
        if (!reduced) {
          // heartbeat: ±6%, 4s period, per-node phase → shimmer, not blink
          dummyColor.multiplyScalar(1 + HEART_AMP * Math.sin(time * HEART_OMEGA + i * 0.7));
        }
        const lf = focusIdx.get(i);
        if (lf !== undefined) {
          // librarian at work: warm pulsing emphasis
          dummyColor.lerp(C.fire, 0.5 + 0.25 * Math.sin(time * 3.2 + i));
        } else {
          const rf = recentIdx.get(i);
          if (rf !== undefined) {
            const fade = Math.max(0, 1 - (Date.now() - rf) / 8000);
            if (fade > 0) dummyColor.lerp(C.gold, 0.45 * fade); // librarian afterglow
          }
        }
      }
      mesh.setColorAt(i, dummyColor);

      /* ---------- node scale + position ---------- */
      let s = baseS;
      if (isIndex) {
        s = baseS + Math.sin(time * 1.5) * 0.3;
      } else if (isFired) {
        s = baseS + a * 0.35 + Math.sin(time * 8 + i) * 0.08 * a;
      } else if (!firing) {
        if (ghost[i] > 0) s *= 1 + 0.15 * ghost[i]; // ghost: slightly larger
        if (p > 0) s *= 1 + 0.3 * p;
        if (focusIdx.has(i)) s *= 1.28 + 0.07 * Math.sin(time * 3.2 + i);
      }
      dummy.position.copy(pos[n.id]);
      dummy.scale.set(s, s, s);
      dummy.updateMatrix();
      mesh.setMatrixAt(i, dummy.matrix);

      /* ---------- individual halo rings ---------- */
      const halo = halosRef.current[i];
      if (halo) {
        halo.position.copy(pos[n.id]);
        halo.quaternion.copy(camera.quaternion);
        const haloMat = halo.material as THREE.MeshBasicMaterial;
        if (isIndex) {
          const ringS = baseS * (1.6 + 0.2 * Math.sin(time * 2));
          halo.scale.set(ringS, ringS, ringS);
          haloMat.opacity = 0.45 + 0.15 * Math.sin(time * 2);
          halo.visible = true;
        } else if (isFired) {
          const ringS = baseS * (1.8 + a * 4 + Math.sin(time * 6 + i * 1.3) * 0.3);
          halo.scale.set(ringS, ringS, ringS);
          haloMat.opacity = 0.55;
          halo.visible = true;
        } else if (p > 0.02) {
          // pulse halo: ring expands outward while the spike decays
          const prog = (time - t0) / PULSE_LIFE;
          const ringS = baseS * (1.4 + prog * 3.4);
          halo.scale.set(ringS, ringS, ringS);
          haloMat.opacity = 0.5 * p;
          halo.visible = true;
        } else if (!firing && focusIdx.has(i)) {
          // librarian at work: persistent breathing ring
          const ringS = baseS * (2.5 + 0.35 * Math.sin(time * 2.6 + i));
          halo.scale.set(ringS, ringS, ringS);
          haloMat.opacity = 0.5 + 0.15 * Math.sin(time * 3.2 + i);
          halo.visible = true;
        } else if (isHi && !firing) {
          const ringS = baseS * 2.2;
          halo.scale.set(ringS, ringS, ringS);
          haloMat.opacity = 0.55;
          halo.visible = true;
        } else {
          halo.visible = false;
        }
      }
    }

    mesh.instanceMatrix.needsUpdate = true;
    mesh.instanceColor.needsUpdate = true;

    /* ---------- edge colors: recall co-firing, pulse propagation ---------- */
    const lines = edgeLineRef.current;
    if (lines && validEdges.length > 0) {
      const cattr = lines.geometry.attributes.color as THREE.BufferAttribute | undefined;
      if (cattr) {
        const arr = cattr.array as Float32Array;
        const { eSrc, eTgt, eCol } = topo;
        for (let i = 0; i < validEdges.length; i++) {
          const base = i * 6;
          const b3 = i * 3;
          if (firing) {
            const both = act[eSrc[i]] > 0 && act[eTgt[i]] > 0;
            if (both) {
              const pulse = 1 + Math.sin(time * 5 + i) * 0.25;
              scratchColor.setRGB(eCol[b3] * pulse, eCol[b3 + 1] * pulse, eCol[b3 + 2] * pulse);
            } else {
              scratchColor.copy(C.dim);
            }
          } else {
            scratchColor.setRGB(eCol[b3], eCol[b3 + 1], eCol[b3 + 2]);
            const pb = Math.min(pulseP[eSrc[i]], pulseP[eTgt[i]]);
            if (pb > 0.01) scratchColor.lerp(C.fire, Math.min(1, pb * 0.85));
          }
          for (let j = 0; j < 6; j += 3) {
            arr[base + j] += (scratchColor.r - arr[base + j]) * 0.1;
            arr[base + j + 1] += (scratchColor.g - arr[base + j + 1]) * 0.1;
            arr[base + j + 2] += (scratchColor.b - arr[base + j + 2]) * 0.1;
          }
        }
        cattr.needsUpdate = true;
      }
    }

    /* ---------- ambient signal packets ---------- */
    const pts = packetsRef.current;
    if (pts) {
      if (reduced || validEdges.length === 0) {
        pts.visible = false;
      } else {
        pts.visible = true;
        const ep = edgeBundle.positions;
        for (let k = 0; k < PACKET_COUNT; k++) {
          if (pk.edge[k] < 0) spawnPacket(k, true);
          pk.t[k] += delta * pk.spd[k];
          if (pk.t[k] >= 1) spawnPacket(k, false); // arrive → respawn elsewhere
          const e = pk.edge[k];
          if (e < 0) continue;
          const b = e * 6, o = k * 3, tt = pk.t[k];
          pk.pos[o] = ep[b] + (ep[b + 3] - ep[b]) * tt;
          pk.pos[o + 1] = ep[b + 1] + (ep[b + 4] - ep[b + 1]) * tt;
          pk.pos[o + 2] = ep[b + 2] + (ep[b + 5] - ep[b + 2]) * tt;
        }
        (packetGeo.attributes.position as THREE.BufferAttribute).needsUpdate = true;
        if (pk.colDirty) {
          (packetGeo.attributes.color as THREE.BufferAttribute).needsUpdate = true;
          pk.colDirty = false;
        }
        // recede politely while a recall is showing
        const mat = pts.material as THREE.PointsMaterial;
        mat.opacity += ((firing ? 0.12 : 0.85) - mat.opacity) * 0.05;
      }
    }
  });

  useFrame((_, delta) => {
    if (groupRef.current && !hovered && !pinned && !reducedMotion.current) {
      groupRef.current.rotation.y += delta * 0.03;
    }
  });

  const hoveredNode = hovered && hovered !== pinned
    ? data.nodes[topo.index.get(hovered) ?? -1]
    : undefined;
  const pinnedNode = pinned ? data.nodes[topo.index.get(pinned) ?? -1] : undefined;

  const refsInGraph = useMemo(() => data.nodes.filter((n) => n.kind === 'reference'), [data.nodes]);

  return (
    <group ref={groupRef}>
      <pointLight position={[0, 0, 0]} intensity={1.2} color="#ffd96e" distance={40} />
      <PointsField count={600} spread={Math.max(60, layout.sceneRadius * 2.7)} reducedMotion={reducedMotion} />

      {validEdges.length > 0 && (
        <lineSegments geometry={edgeBundle.geometry} ref={edgeLineRef}>
          <lineBasicMaterial vertexColors transparent opacity={0.75} />
        </lineSegments>
      )}

      {/* ambient signal packets — one Points, buffers mutated in useFrame */}
      <points ref={packetsRef} geometry={packetGeo} frustumCulled={false} visible={false}>
        <pointsMaterial
          size={0.5}
          vertexColors
          transparent
          opacity={0}
          sizeAttenuation
          depthWrite={false}
          blending={THREE.AdditiveBlending}
        />
      </points>

      {/* firing/pulse halos — individual billboard rings */}
      {data.nodes.map((n, i) => (
        <mesh
          key={`halo-${n.id}`}
          ref={(el) => { halosRef.current[i] = el; }}
          visible={false}
        >
          <ringGeometry args={[0.55, 0.85, 48]} />
          <meshBasicMaterial
            color="#ffd96e"
            transparent
            opacity={0.55}
            side={THREE.DoubleSide}
            blending={THREE.AdditiveBlending}
            depthWrite={false}
          />
        </mesh>
      ))}

      <instancedMesh ref={nodeMeshRef} args={[undefined, undefined, data.nodes.length]}>
        <sphereGeometry args={[1, 20, 20]} />
        <meshBasicMaterial />
      </instancedMesh>

      {/* image thumbnails for uploaded pictures */}
      {refsInGraph.filter((n) => n.image_url && pos[n.id]).map((n) => {
        const baseScale = 0.14 + Math.min(0.18, Math.log2(2 + n.degree) * 0.06);
        return (
          <FileImage
            key={`img-${n.id}`}
            url={n.image_url}
            position={pos[n.id]}
            baseScale={baseScale}
          />
        );
      })}

      {/* librarian motes — one orbits each note being worked on */}
      {Array.from(focusIdx.keys()).map((i) => {
        const n = data.nodes[i];
        const p = n ? pos[n.id] : undefined;
        return p ? <LibrarianMote key={`mote-${n.id}`} center={p} /> : null;
      })}

      {/* constellation mode: floating cluster nameplates */}
      {layout.clusters.length > 1 && layout.clusters.map((cl) => {
        const meta = clusterMeta?.[cl.id];
        return (
          <Html
            key={`cl-${cl.id}`}
            position={[cl.center.x, cl.center.y + cl.radius + 2.4, cl.center.z]}
            center
            style={{ pointerEvents: 'none' }}
            zIndexRange={[30, 5]}
          >
            <div style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
              <div style={{
                fontFamily: "var(--font-mono, 'JetBrains Mono', monospace)",
                fontSize: 11,
                letterSpacing: '0.16em',
                textTransform: 'uppercase',
                color: meta?.color || '#7a8290',
                textShadow: '0 0 12px rgba(0,0,0,0.9)',
              }}>
                {meta?.name || cl.id}
              </div>
              {meta?.status && (
                <div style={{
                  fontFamily: "var(--font-mono, 'JetBrains Mono', monospace)",
                  fontSize: 10,
                  color: '#ffd96e',
                  marginTop: 2,
                  opacity: 0.9,
                }}>
                  ✦ {meta.status}
                </div>
              )}
            </div>
          </Html>
        );
      })}

      {/* transient hover label (still shows while another node is pinned) */}
      {hoveredNode && pos[hoveredNode.id] && (
        <Html position={pos[hoveredNode.id]} center style={{ pointerEvents: 'none', transform: 'translateY(-20px)' }}>
          <div className="node-label">{(hoveredNode.label || hoveredNode.id).slice(0, 28)}</div>
        </Html>
      )}

      {/* pinned tooltip — glass card, gold glint */}
      {pinnedNode && pos[pinnedNode.id] && (
        <Html
          position={pos[pinnedNode.id]}
          style={{ pointerEvents: 'none' }}
          zIndexRange={pinnedNode.kind === 'index' ? [50, 15] : [40, 10]}
        >
          <div style={{ transform: 'translate(16px, -50%)' }}>
            <div style={cardStyle}>
              <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 8 }}>
                <div style={cardTitleStyle}>{pinnedNode.label || pinnedNode.id}</div>
                <button
                  style={cardCloseStyle}
                  onClick={() => setPinned(null)}
                  aria-label="Close"
                  title="Close (Esc)"
                >
                  ×
                </button>
              </div>
              {pinnedNode.kind === 'index' ? (
                (() => {
                  const wm = clusterMeta?.[pinnedNode.wiki || currentWiki || ''];
                  const clusterRefs = refsInGraph.filter((r) => !pinnedNode.wiki || r.wiki === pinnedNode.wiki);
                  return (
                    <>
                      <div style={cardMetaStyle}>
                        {wm
                          ? `${wm.notes ?? 0} neurons · ${wm.synapses ?? 0} synapses · sync ${wm.sync || 'none'}`
                          : `${clusterRefs.length} file${clusterRefs.length === 1 ? '' : 's'} in cluster`}
                      </div>
                      <div style={{ marginTop: 8, maxHeight: 160, overflowY: 'auto' }}>
                        {clusterRefs.map((r) => (
                          <div
                            key={r.id}
                            style={{
                              padding: '3px 0',
                              fontSize: 12,
                              color: '#c9d0d8',
                              cursor: 'pointer',
                              borderBottom: '1px solid rgba(255,255,255,0.06)',
                            }}
                            onClick={() => onSelect?.(r.id)}
                          >
                            {r.label || r.id}
                          </div>
                        ))}
                      </div>
                      {onSelect && pinnedNode.id !== '__index__' && (
                        <button style={cardOpenStyle} onClick={() => onSelect(pinnedNode.id)}>
                          open index ↗
                        </button>
                      )}
                    </>
                  );
                })()
              ) : (
                <>
                  <div style={cardMetaStyle}>
                    {pinnedNode.kind} · {pinnedNode.degree} link{pinnedNode.degree === 1 ? '' : 's'}
                  </div>
                  {onSelect && (
                    <button style={cardOpenStyle} onClick={() => onSelect(pinnedNode.id)}>
                      open ↗
                    </button>
                  )}
                </>
              )}
            </div>
          </div>
        </Html>
      )}
    </group>
  );
}

/* --------------------------------------------------------------- librarian */

// A tiny glowing sphere orbiting the note a librarian is working on.
function LibrarianMote({ center }: { center: THREE.Vector3 }) {
  const ref = useRef<THREE.Mesh>(null);
  const phase = useMemo(() => Math.random() * Math.PI * 2, []);
  useFrame(({ clock }) => {
    if (!ref.current) return;
    const t = clock.elapsedTime * 2.2 + phase;
    ref.current.position.set(
      center.x + Math.cos(t) * 1.5,
      center.y + Math.sin(t * 1.7) * 0.6,
      center.z + Math.sin(t) * 1.5,
    );
  });
  return (
    <mesh ref={ref}>
      <sphereGeometry args={[0.22, 12, 12]} />
      <meshBasicMaterial
        color="#ffd96e"
        transparent
        opacity={0.95}
        blending={THREE.AdditiveBlending}
        depthWrite={false}
      />
    </mesh>
  );
}

/* --------------------------------------------------------------- file image */

// Billboard thumbnail for image references.
function FileImage({ url, position, baseScale }: { url: string; position: THREE.Vector3; baseScale: number }) {
  const texture = useTexture(url);
  const img = texture.image as HTMLImageElement | undefined;
  const aspect = img ? img.width / img.height : 1;
  const h = baseScale * 6;
  const w = h * aspect;
  return (
    <Billboard position={[position.x, position.y + baseScale * 2.5, position.z]}>
      <mesh>
        <planeGeometry args={[w, h]} />
        <meshBasicMaterial map={texture} transparent side={THREE.DoubleSide} depthWrite={false} />
      </mesh>
    </Billboard>
  );
}

/* ------------------------------------------------------------------ particles */

function PointsField({ count, spread = 60, reducedMotion }: { count: number; spread?: number; reducedMotion?: MutableRefObject<boolean> }) {
  const ref = useRef<THREE.Points>(null);
  const positions = useMemo(() => {
    const arr = new Float32Array(count * 3);
    for (let i = 0; i < count; i++) {
      arr[i * 3] = (Math.random() - 0.5) * spread;
      arr[i * 3 + 1] = (Math.random() - 0.5) * spread;
      arr[i * 3 + 2] = (Math.random() - 0.5) * spread;
    }
    return arr;
  }, [count, spread]);

  useFrame((state) => {
    if (!ref.current || reducedMotion?.current) return;
    ref.current.rotation.y = state.clock.elapsedTime * 0.008;
    ref.current.rotation.x = Math.sin(state.clock.elapsedTime * 0.004) * 0.1;
  });

  return (
    <points ref={ref}>
      <bufferGeometry>
        <bufferAttribute attach="attributes-position" count={count} array={positions} itemSize={3} />
      </bufferGeometry>
      <pointsMaterial size={0.1} color="#4a5868" transparent opacity={0.6} sizeAttenuation />
    </points>
  );
}

/* ------------------------------------------------------------------ export */

export default function SynapseGraph3D({
  data,
  activations,
  onSelect,
  clustered = false,
  wikiColors,
  clusterMeta,
  currentWiki,
  pinnedId,
  librarianFocus,
  librarianRecent,
}: {
  data: GraphData;
  activations?: Record<string, number>;
  onSelect?: (id: string) => void;
  clustered?: boolean;
  wikiColors?: Record<string, string>;
  clusterMeta?: Record<string, ClusterMetaEntry>;
  currentWiki?: string;
  pinnedId?: string | null;
  librarianFocus?: Record<string, number>;
  librarianRecent?: Record<string, number>;
}) {
  const layout = useMemo(() => buildLayout(data, clustered), [data, clustered]);
  const camDist = Math.max(40, layout.sceneRadius * 2.3);
  return (
    <div className="graph-wrap" style={{ width: '100%', height: '100%' }}>
      <div className="graph" style={{ width: '100%', height: '100%' }}>
        <Canvas
          camera={{
            position: [0, layout.sceneRadius * 0.35, camDist],
            fov: 50,
            near: 0.1,
            far: Math.max(200, camDist * 3),
          }}
          gl={{ antialias: true, alpha: true }}
          style={{ background: 'transparent' }}
        >
          <color attach="background" args={['#07080a']} />
          <fog attach="fog" args={['#07080a', camDist * 1.25, camDist * 2.75]} />
          <ambientLight intensity={0.6} />
          <pointLight position={[10, 10, 10]} intensity={0.8} color="#d4a843" />
          <pointLight position={[-10, -8, -6]} intensity={0.5} color="#3dbaaa" />
          <GraphScene
            data={data}
            layout={layout}
            activations={activations}
            onSelect={onSelect}
            wikiColors={wikiColors}
            clusterMeta={clusterMeta}
            currentWiki={currentWiki}
            pinnedId={pinnedId}
            librarianFocus={librarianFocus}
            librarianRecent={librarianRecent}
          />
          <OrbitControls
            enablePan
            enableZoom
            enableRotate
            autoRotate={false}
            minDistance={15}
            maxDistance={Math.max(80, camDist * 1.6)}
            dampingFactor={0.06}
            enableDamping
          />
          <EffectComposer>
            <Bloom intensity={0.5} luminanceThreshold={0.2} luminanceSmoothing={0.65} mipmapBlur />
          </EffectComposer>
        </Canvas>
      </div>
    </div>
  );
}
