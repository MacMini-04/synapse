import { useEffect, useRef } from 'react';
import cytoscape from 'cytoscape';
import fcose from 'cytoscape-fcose';
import type { GraphData } from '../lib/api';

cytoscape.use(fcose);

// Observatory Nocturne palette
const C = {
  bg: '#0a0c10',
  noteFill: '#1c232e',
  noteBorder: '#8c95a4',
  refFill: '#1a1726',
  ref: '#9c7cd6',
  fire: '#ffd27a',
  accent: '#e8b85f',
  ink: '#ece7da',
  link: '#5a6473',
  tag: '#6fa8c7',
  semantic: '#b9a06e',
  learned: '#e8b85f',
};

interface Props {
  data: GraphData;
  activations?: Record<string, number>; // recall firing overlay
  onSelect?: (id: string) => void;
}

export default function NeuralGraph({ data, activations, onSelect }: Props) {
  const ref = useRef<HTMLDivElement>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);
  const firingActive = useRef(false);

  useEffect(() => {
    if (!ref.current) return;
    const elements = [
      ...data.nodes.map((n) => ({
        data: { id: n.id, label: n.label, kind: n.kind, degree: n.degree },
      })),
      ...data.edges.map((e) => ({
        data: { id: `${e.source}->${e.target}#${e.type}`, source: e.source, target: e.target, weight: e.weight, etype: e.type },
      })),
    ];

    const sizeFor = (el: any) => 16 + Math.min(30, (el.data('degree') || 0) * 3.2);

    const cy = cytoscape({
      container: ref.current,
      elements,
      style: [
        {
          selector: 'node',
          style: {
            'background-color': C.noteFill,
            'border-width': 1.5,
            'border-color': C.noteBorder,
            shape: 'ellipse',
            width: sizeFor,
            height: sizeFor,
            label: 'data(label)',
            color: C.ink,
            'font-family': 'IBM Plex Mono, monospace',
            'font-size': 9,
            'text-valign': 'bottom',
            'text-margin-y': 5,
            'text-opacity': 0.55,
            'text-outline-width': 2,
            'text-outline-color': C.bg,
            // candle halo — reliable in core via underlay
            'underlay-color': C.accent,
            'underlay-opacity': 0.1,
            'underlay-padding': 3,
            'underlay-shape': 'ellipse',
            'transition-property':
              'background-color, border-color, border-width, underlay-color, underlay-opacity, underlay-padding, opacity, text-opacity',
            'transition-duration': 600,
            'transition-timing-function': 'ease-out',
          } as any,
        },
        {
          selector: 'node[kind = "reference"]',
          style: {
            shape: 'round-rectangle',
            'background-color': C.refFill,
            'border-color': C.ref,
            'underlay-color': C.ref,
          },
        },
        {
          selector: 'edge',
          style: {
            'curve-style': 'bezier',
            width: (el: any) => 0.8 + Math.min(3, (el.data('weight') || 1)),
            'line-color': C.link,
            'target-arrow-color': C.link,
            'target-arrow-shape': 'triangle',
            'arrow-scale': 0.55,
            opacity: 0.45,
            'transition-property': 'opacity, line-color, width',
            'transition-duration': 400,
          } as any,
        },
        { selector: 'edge[etype = "link"]', style: { 'line-color': C.link, 'target-arrow-color': C.link } },
        { selector: 'edge[etype = "tag"]', style: { 'line-color': C.tag, 'target-arrow-color': C.tag, 'line-style': 'dashed', opacity: 0.4 } },
        { selector: 'edge[etype = "semantic"]', style: { 'line-color': C.semantic, 'target-arrow-color': C.semantic, opacity: 0.5 } },
        {
          selector: 'edge[etype = "learned"]',
          style: {
            'line-color': C.learned,
            'target-arrow-color': C.learned,
            width: (el: any) => 2 + Math.min(2.5, (el.data('weight') || 1)),
            opacity: 0.8,
          },
        },
        {
          selector: 'node.fired',
          style: {
            'background-color': C.fire,
            'border-color': C.accent,
            'border-width': 2.5,
            'underlay-color': C.fire,
            'underlay-opacity': 0.55,
            color: C.fire,
            'text-opacity': 1,
            'z-index': 20,
          } as any,
        },
        { selector: '.dim', style: { opacity: 0.16 } },
        { selector: 'edge.dim', style: { opacity: 0.05 } },
      ],
      layout: { name: 'preset' },
      wheelSensitivity: 0.2,
      minZoom: 0.2,
      maxZoom: 3,
    });

    // Run layout once the container has real dimensions, then fit to view.
    const runLayout = () => {
      const l = cy.layout({
        name: 'fcose',
        animate: false,
        nodeSeparation: 140,
        idealEdgeLength: 95,
        padding: 50,
      } as any);
      l.one('layoutstop', () => cy.fit(undefined, 60));
      l.run();
    };
    const t = setTimeout(runLayout, 60);

    const ro = new ResizeObserver(() => cy.fit(undefined, 60));
    if (ref.current) ro.observe(ref.current);

    if (onSelect) cy.on('tap', 'node', (e) => onSelect(e.target.id()));

    // hover spotlight — focusing through observatory glass (only when not firing)
    cy.on('mouseover', 'node', (e) => {
      if (firingActive.current) return;
      const n = e.target;
      cy.elements().addClass('dim');
      n.removeClass('dim');
      n.neighborhood().removeClass('dim');
    });
    cy.on('mouseout', 'node', () => {
      if (firingActive.current) return;
      cy.elements().removeClass('dim');
    });

    cyRef.current = cy;
    return () => {
      clearTimeout(t);
      ro.disconnect();
      cy.destroy();
    };
  }, [data]);

  // firing overlay + afterglow (transitions handle the warm→cool cooldown)
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    const keys = activations ? Object.keys(activations) : [];
    firingActive.current = keys.length > 0;
    cy.batch(() => {
      cy.elements().removeClass('dim');
      cy.nodes().removeClass('fired').removeStyle('underlay-padding');
      if (keys.length) {
        const fired = new Set(keys);
        cy.nodes().addClass('dim');
        cy.edges().addClass('dim');
        for (const id of keys) {
          const n = cy.getElementById(id);
          if (n && n.nonempty()) {
            n.removeClass('dim').addClass('fired');
            n.style('underlay-padding', 4 + Math.round((activations![id] || 0) * 26));
          }
        }
        // illuminate the synapses the signal actually crossed
        cy.edges().forEach((e) => {
          if (fired.has(e.data('source')) && fired.has(e.data('target'))) e.removeClass('dim');
        });
      }
    });
  }, [activations]);

  return (
    <div className="graph-wrap">
      <div className="graph" ref={ref} />
      <div className="eyepiece" />
    </div>
  );
}
