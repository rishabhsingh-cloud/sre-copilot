"use client";

import { useEffect, useRef } from "react";
import { DataSet } from "vis-data";
import { Network } from "vis-network";
import { getGraph, type GraphNode } from "../lib/api";

// Live-health border colors, layered on top of Graphify's community fill.
const HB: Record<string, string | null> = {
  crit: "#d64545", warn: "#d9a441", ok: "#1f9d55", idle: "#9aa0a6", none: null,
};

export default function GraphView({
  highlightSlug, focusNonce, onSummary,
}: {
  highlightSlug?: string;
  focusNonce?: number;
  onSummary?: (s: Record<string, number> | undefined) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const net = useRef<Network | null>(null);
  const raw = useRef<GraphNode[]>([]);

  useEffect(() => {
    let alive = true;
    getGraph().then((g) => {
      if (!alive || !ref.current) return;
      raw.current = g.nodes;
      onSummary?.(g.summary);

      const nodes = new DataSet(
        g.nodes.map((n) => {
          const hb = HB[n.health || "none"];
          const base = n.color || {};
          const bad = n.health === "crit" || n.health === "warn";
          return {
            id: n.id,
            label: n.label,
            title: `${n.label}${n.selectors?.private_ip ? " · " + n.selectors.private_ip : ""}${n.health && n.health !== "none" ? " · " + n.health : ""}`,
            shape: "dot",
            size: Math.max(7, Math.min(30, n.size || 10)),
            font: { size: 11, color: "#333" },
            borderWidth: bad ? 4 : 1,
            borderWidthSelected: 6,
            color: {
              background: base.background || "#cfcfca",
              border: hb || base.border || base.background || "#9a9a95",
              highlight: { background: base.background || "#ffffff", border: hb || "#333" },
            },
          };
        })
      );
      const edges = new DataSet(
        g.edges.map((e, i) => ({
          id: i, from: e.from, to: e.to,
          color: { color: "#cbcbc6", opacity: 0.45 },
          width: e.width || 1, dashes: e.dashes || false, arrows: "to",
          smooth: { enabled: true, type: "continuous", roundness: 0.2 },
        }))
      );

      net.current = new Network(
        ref.current,
        { nodes, edges },
        {
          physics: {
            barnesHut: { gravitationalConstant: -9000, springLength: 130, springConstant: 0.03 },
            stabilization: { iterations: 250 },
          },
          interaction: { hover: true, tooltipDelay: 120, navigationButtons: false },
          nodes: { scaling: { min: 7, max: 34 } },
        }
      );
    }).catch(() => {});
    return () => { alive = false; net.current?.destroy(); net.current = null; };
  }, []);

  // Focus + select the affected platform when a diagnosis returns.
  useEffect(() => {
    if (!net.current || !highlightSlug) return;
    const s = highlightSlug.toLowerCase();
    const ids = raw.current
      .filter((n) => String(n.id).toLowerCase().includes(s) || n.label.toLowerCase().includes(s))
      .map((n) => n.id);
    if (ids.length) {
      net.current.selectNodes(ids);
      net.current.fit({ nodes: ids, animation: { duration: 700, easingFunction: "easeInOutQuad" } });
    }
  }, [highlightSlug, focusNonce]);

  return <div ref={ref} style={{ width: "100%", height: "100%" }} />;
}
