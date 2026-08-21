import { useEffect, useRef } from 'react';
import { NavLink, Navigate, Route, Routes, useLocation } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { API } from './lib/api';
import { setTheme, useTheme } from './lib/theme';
import WikiSwitcher from './components/WikiSwitcher';
import GraphPage from './pages/Graph';
import RecallPage from './pages/Recall';
import UploadPage from './pages/Upload';
import NotesPage from './pages/Notes';
import NotePage from './pages/Note';
import SettingsPage from './pages/Settings';
import PalacePage from './pages/Palace';
import AccountPage from './pages/Account';
import KnowledgeAgentPage from './pages/KnowledgeAgent';
import KnowledgeProductsPage from './pages/KnowledgeProducts';

/** Thin teal sine sparkline that ticks continuously and spikes on recall. */
function Heartbeat({ recalls }: { recalls: number }) {
  const ref = useRef<HTMLCanvasElement>(null);
  const energy = useRef(0);
  const prev = useRef(recalls);

  useEffect(() => {
    if (recalls > prev.current) energy.current = 1;
    prev.current = recalls;
  }, [recalls]);

  useEffect(() => {
    const c = ref.current;
    if (!c) return;
    const ctx = c.getContext('2d')!;
    const dpr = window.devicePixelRatio || 1;
    const W = 132, H = 30;
    c.width = W * dpr; c.height = H * dpr; ctx.scale(dpr, dpr);
    let phase = 0;
    let raf = 0;
    const draw = () => {
      ctx.clearRect(0, 0, W, H);
      const amp = 3 + energy.current * 10;
      ctx.beginPath();
      for (let x = 0; x <= W; x++) {
        const env = 1 - Math.abs(x - W / 2) / (W / 2);
        const y = H / 2 - Math.sin(x * 0.16 + phase) * amp * (0.45 + env * 0.55);
        x === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
      }
      ctx.strokeStyle = `rgba(61,186,170,${0.45 + energy.current * 0.5})`;
      ctx.lineWidth = 1.2;
      ctx.shadowBlur = 6 + energy.current * 10;
      ctx.shadowColor = 'rgba(61,186,170,0.6)';
      ctx.stroke();
      phase += 0.09 + energy.current * 0.12;
      energy.current *= 0.94;
      raf = requestAnimationFrame(draw);
    };
    draw();
    return () => cancelAnimationFrame(raf);
  }, []);

  return <canvas ref={ref} style={{ width: 132, height: 30 }} title="network activity" />;
}

function ThemeToggle() {
  const theme = useTheme();
  const next = theme === 'dark' ? 'light' : 'dark';
  return (
    <button
      className="theme-btn"
      title={`switch to ${next} theme`}
      aria-label={`switch to ${next} theme`}
      onClick={() => setTheme(next)}
    >
      {theme === 'dark' ? (
        /* sun — invite the light */
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
          <circle cx="12" cy="12" r="4.2" />
          <path d="M12 2.6v2.4M12 19v2.4M2.6 12H5M19 12h2.4M5.2 5.2l1.7 1.7M17.1 17.1l1.7 1.7M18.8 5.2l-1.7 1.7M6.9 17.1l-1.7 1.7" />
        </svg>
      ) : (
        /* moon — back to the observatory */
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M20.2 14.4A8.3 8.3 0 0 1 9.6 3.8a8.3 8.3 0 1 0 10.6 10.6Z" />
        </svg>
      )}
    </button>
  );
}

export default function App() {
  const location = useLocation();
  const { data: stats } = useQuery({ queryKey: ['stats'], queryFn: API.stats, refetchInterval: 4000 });
  return (
    <div className="app">
      <nav className="nav">
        <div className="brand">SYN<span className="glint">APSE</span></div>
        <WikiSwitcher />
        <NavLink to="/agent">Agent</NavLink>
        <NavLink to="/products">Products</NavLink>
        <NavLink to="/palace">Palace</NavLink>
        <NavLink to="/graph">Graph</NavLink>
        <NavLink to="/recall">Recall</NavLink>
        <NavLink to="/upload">Upload</NavLink>
        <NavLink to="/notes">Notes</NavLink>
        <NavLink to="/account">Account</NavLink>
        <NavLink to="/settings">Settings</NavLink>
        <div className="spacer" />
        <div className="telemetry">
          {stats && (
            <span className="chip">
              <b>{stats.notes}</b> neurons · <b>{stats.synapses}</b> synapses · <b>{stats.references}</b> refs · <b>{stats.recalls}</b> recalls
            </span>
          )}
          <Heartbeat recalls={stats?.recalls ?? 0} />
        </div>
        <ThemeToggle />
      </nav>
      <div className="main">
        <div className="page" key={location.pathname}>
          <Routes location={location}>
            <Route path="/" element={<Navigate to="/palace" replace />} />
            <Route path="/agent" element={<KnowledgeAgentPage />} />
            <Route path="/products" element={<KnowledgeProductsPage />} />
            <Route path="/palace" element={<PalacePage />} />
            <Route path="/graph" element={<GraphPage />} />
            <Route path="/recall" element={<RecallPage />} />
            <Route path="/upload" element={<UploadPage />} />
            <Route path="/notes" element={<NotesPage />} />
            <Route path="/note/:id" element={<NotePage />} />
            <Route path="/account" element={<AccountPage />} />
            <Route path="/settings" element={<SettingsPage />} />
          </Routes>
        </div>
      </div>
    </div>
  );
}
