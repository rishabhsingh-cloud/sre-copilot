"use client";

import { useEffect, useRef } from "react";
import cytoscape from "cytoscape";
import fcose from "cytoscape-fcose";
import expandCollapse from "cytoscape-expand-collapse";
import { getArchitecture } from "../lib/api";

let registered = false;
if (!registered) { cytoscape.use(fcose); cytoscape.use(expandCollapse); registered = true; }

const HB: Record<string, string> = { crit: "#d64545", warn: "#d9a441", ok: "#59a14f", idle: "#9aa0a6" };
const LAYOUT = { name: "fcose", quality: "default", animate: false, randomize: true,
  nodeDimensionsIncludeLabels: true, padding: 18, nestingFactor: 1.1, gravity: 0.3, packComponents: true };

// Make each merged box-to-box line thicker when the traffic it represents is heavier.
function scaleMetaEdges(c: any) {
  try {
    c.edges(".cy-expand-collapse-meta-edge").forEach((me: any) => {
      const kids = me.data("collapsedEdges");
      let sum = 0;
      if (kids && kids.forEach) kids.forEach((k: any) => { sum += k.data("weight") || 1; });
      me.style("width", Math.max(2, Math.min(12, sum || 2)));
    });
  } catch { /* best-effort: leave default width */ }
}

export default function ArchView({
  highlightSlug, focusNonce, onSummary,
}: {
  highlightSlug?: string;
  focusNonce?: number;
  onSummary?: (s: Record<string, number>) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const cy = useRef<cytoscape.Core | null>(null);
  const api = useRef<any>(null);

  useEffect(() => {
    let alive = true;
    getArchitecture().then((a) => {
      if (!alive || !ref.current) return;
      onSummary?.(a.summary);
      const c = cytoscape({
        container: ref.current,
        elements: a.elements,
        wheelSensitivity: 0.2,
        style: [
          { selector: "node", style: { label: "data(label)", "font-size": 10, color: "#333" } },
          { selector: 'node[level="env"]', style: {
              shape: "round-rectangle", "background-color": "#eef1f8", "background-opacity": 0.55,
              "border-width": 2, "border-color": "#7d88a3", "text-valign": "top", "text-halign": "center",
              "font-size": 15, "font-weight": "bold", color: "#3a4256", padding: 16 } },
          { selector: 'node[level="platform"]', style: {
              shape: "round-rectangle", "background-color": "#ffffff", "background-opacity": 0.7,
              "border-width": 1.5, "border-color": "#b6bccb", "text-valign": "top", "text-halign": "center",
              "font-size": 12, "font-weight": "bold", color: "#4a5163", padding: 12 } },
          { selector: 'node[level="role"]', style: {
              shape: "round-rectangle", "background-color": "#fafafa", "background-opacity": 0.5,
              "border-width": 1, "border-style": "dashed", "border-color": "#cfd3dc",
              "text-valign": "top", "text-halign": "center", "font-size": 10, color: "#8890a0", padding: 8 } },
          { selector: 'node[level="service"]', style: {
              shape: "round-rectangle", width: 14, height: 14, "background-color": "#59a14f",
              "border-width": 1, "border-color": "#00000022", "font-size": 9, "text-wrap": "wrap",
              "text-max-width": "90px", "text-valign": "bottom", "text-margin-y": 2 } },
          { selector: 'node[health="crit"]', style: { "background-color": HB.crit, width: 18, height: 18 } },
          { selector: 'node[health="warn"]', style: { "background-color": HB.warn, width: 17, height: 17 } },
          { selector: 'node[health="idle"]', style: { "background-color": HB.idle } },
          { selector: "edge", style: {
              width: (e: any) => e.data("weight") || 1.5,
              "line-color": (e: any) => (e.data("real") ? "#6b7fd0" : "#c3c3bd"),
              "target-arrow-color": (e: any) => (e.data("real") ? "#6b7fd0" : "#c3c3bd"),
              "target-arrow-shape": "triangle", "curve-style": "bezier", opacity: 0.55 } },
          { selector: "edge.cy-expand-collapse-meta-edge", style: {
              "line-color": "#6b7fd0", "target-arrow-color": "#6b7fd0", width: 2, opacity: 0.7 } },
          { selector: ".hl", style: { "border-width": 3, "border-color": "#2b3a8c" } },
          { selector: ".dim", style: { opacity: 0.22 } },
        ] as any,
        layout: LAYOUT as any,
      });
      cy.current = c;
      api.current = (c as any).expandCollapse({
        layoutBy: LAYOUT, fisheye: false, animate: false, undoable: false,
        cueEnabled: true, expandCollapseCuePosition: "top-left",
        groupEdgesOfSameTypeOnCollapse: true,  // one merged line per box pair
      });
      // Guardicore default: collapse platforms so you see Environment > Platform bubbles,
      // with a single aggregated line per pair; expand a platform to drill into services.
      api.current.collapse(c.nodes('[level="platform"]'));
      scaleMetaEdges(c);
    }).catch(() => {});
    return () => { alive = false; cy.current?.destroy(); cy.current = null; api.current = null; };
  }, []);

  useEffect(() => {
    const c = cy.current;
    if (!c || !highlightSlug) return;
    const s = highlightSlug.toLowerCase();
    api.current?.expandAll();
    c.elements().removeClass("hl dim");
    const match = c.nodes(`[level="service"]`).filter((n) =>
      String(n.data("id")).toLowerCase().includes(s) || String(n.data("label")).toLowerCase().includes(s));
    if (match.length) {
      const focus = match.union(match.ancestors()).union(match.connectedEdges());
      c.elements().difference(focus).addClass("dim");
      match.addClass("hl");
      c.animate({ fit: { eles: match.union(match.ancestors()), padding: 40 }, duration: 600 });
    }
  }, [highlightSlug, focusNonce]);

  return <div ref={ref} style={{ width: "100%", height: "100%" }} />;
}
