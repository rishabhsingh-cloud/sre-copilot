"use client";

import { useEffect, useRef, useState } from "react";
import * as d3 from "d3";
import { getPacking } from "../lib/api";

const HC: Record<string, string> = { ok: "#59a14f", warn: "#d9a441", crit: "#d64545", idle: "#9aa0a6" };
const HT: Record<string, string> = { ok: "#e8f4ec", warn: "#fbf1df", crit: "#fbe9e9", idle: "#eef0f2" };
const SIZES = ["traffic", "contents", "compute", "alarms", "fixed"];
const short = (s: string) => (s.length > 18 ? s.slice(0, 17) + "…" : s);
const fmtB = (b: number) => (b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : b >= 1e6 ? (b / 1e6).toFixed(0) + " MB" : (b / 1e3).toFixed(0) + " KB");

export default function PackView({
  highlightSlug, focusNonce, onSummary,
}: {
  highlightSlug?: string;
  focusNonce?: number;
  onSummary?: (s: Record<string, number>) => void;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const dataRef = useRef<any>(null);
  const expandedRef = useRef<Set<string>>(new Set());
  const sizeByRef = useRef("traffic");
  const posOverride = useRef<Record<string, { x: number; y: number }>>({});
  const sizeScale = useRef<Record<string, number>>({});
  const baseRef = useRef<Record<string, any>>({});
  const edgesRef = useRef<any[]>([]);
  const positionRef = useRef<(animate?: boolean) => void>(() => {});
  const zoomReady = useRef(false);
  const retryRef = useRef(0);
  const [sizeBy, setSizeBy] = useState("traffic");
  const [search, setSearch] = useState("");
  const [rk, setRk] = useState(0);
  const [sel, setSel] = useState<any>(null);

  useEffect(() => {
    getPacking().then((d) => { dataRef.current = d; onSummary?.(d.summary); setRk((k) => k + 1); }).catch(() => {});
    const ro = new ResizeObserver(() => setRk((k) => k + 1));
    if (svgRef.current) ro.observe(svgRef.current);
    return () => ro.disconnect();
  }, []);
  useEffect(() => { sizeByRef.current = sizeBy; setRk((k) => k + 1); }, [sizeBy]);
  useEffect(() => { if (highlightSlug) setSearch(highlightSlug); }, [highlightSlug, focusNonce]);
  useEffect(() => { if (dataRef.current && svgRef.current) render(); }, [rk, search]);

  function reset() { posOverride.current = {}; sizeScale.current = {}; setRk((k) => k + 1); }

  function render() {
    const data = dataRef.current;
    const rect = svgRef.current!.getBoundingClientRect();
    let W = rect.width, H = rect.height;
    if ((W < 120 || H < 120) && retryRef.current < 30) {   // svg not laid out yet — retry next frame
      retryRef.current += 1;
      requestAnimationFrame(() => setRk((k) => k + 1));
      return;
    }
    retryRef.current = 0;
    W = Math.max(W, 320); H = Math.max(H, 320);
    const svg = d3.select(svgRef.current);

    let g = svg.select<SVGGElement>("g.zoom");
    if (g.empty()) {
      svg.append("defs").html('<marker id="pk-arw" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto"><path d="M0,0 L7,3 L0,6 Z" fill="#9aa0a6"/></marker>');
      g = svg.append("g").attr("class", "zoom");
      g.append("g").attr("class", "edges");
      g.append("g").attr("class", "nodes");
    }
    if (!zoomReady.current) {
      const zoom = d3.zoom<SVGSVGElement, unknown>().scaleExtent([0.3, 6])
        .filter((ev: any) => ev.type === "wheel" || !(ev.target.closest && ev.target.closest(".node")))
        .on("zoom", (ev) => g.attr("transform", ev.transform));
      svg.call(zoom as any);
      zoomReady.current = true;
    }

    const q = search.trim().toLowerCase();
    const exp = new Set(expandedRef.current);
    if (q) data.hierarchy.children.forEach((p: any) => { if (p.children.some((s: any) => s.label.toLowerCase().includes(q))) exp.add(p.id); });

    const sb = sizeByRef.current;
    const svcVal = (s: any) => sb === "traffic" ? s.bytes + 5e6 : sb === "compute" ? s.vcpu : sb === "alarms" ? s.alarms + 0.25 : 1;
    const worst = (svc: any[]) => svc.some((s) => s.health === "crit") ? "crit" : svc.some((s) => s.health === "warn") ? "warn" : "ok";

    const pruned = {
      id: "root", type: "root", _val: 0,
      children: data.hierarchy.children.map((p: any) => {
        const open = exp.has(p.id), w = worst(p.children);
        return open
          ? { ...p, _open: true, _worst: w, _count: p.children.length, children: p.children.map((s: any) => ({ ...s, _val: svcVal(s) })) }
          : { ...p, _open: false, _worst: w, _count: p.children.length, _val: p.children.reduce((a: number, s: any) => a + svcVal(s), 0), children: null };
      }),
    };
    const root = d3.hierarchy(pruned, (d: any) => d.children).sum((d: any) => d._val || 0).sort((a: any, b: any) => (b.value || 0) - (a.value || 0));
    d3.pack<any>().size([W, H]).padding(4)(root as any);

    const base: Record<string, any> = {};
    root.descendants().filter((d: any) => d.depth > 0).forEach((d: any) => { base[d.data.id] = { x: d.x, y: d.y, r: d.r }; });
    baseRef.current = base;

    const svc2plat: Record<string, string> = {};
    data.hierarchy.children.forEach((p: any) => p.children.forEach((s: any) => { svc2plat[s.id] = p.id; }));

    // --- edges: macro (collapsed↔collapsed) + internal (within an expanded platform) ---
    const macro: Record<string, any> = {};
    const internal: Record<string, any> = {};
    data.flows.forEach((f: any) => {
      const ps = svc2plat[f.source], pt = svc2plat[f.target];
      if (!ps || !pt) return;
      if (ps === pt) {
        if (exp.has(ps)) {
          const k = [f.source, f.target].sort().join(">");
          (internal[k] = internal[k] || { key: "i:" + k, aId: f.source, bId: f.target, type: "internal", conns: 0 }).conns += f.connections;
        }
      } else if (!exp.has(ps) && !exp.has(pt)) {
        const k = ps + ">" + pt;
        (macro[k] = macro[k] || { key: "m:" + k, aId: ps, bId: pt, type: "macro", conns: 0 }).conns += f.connections;
      }
    });
    const macroArr = Object.values(macro), intArr = Object.values(internal);
    const maxM = Math.max(1, ...macroArr.map((e: any) => e.conns));
    const maxI = Math.max(1, ...intArr.map((e: any) => e.conns));
    macroArr.forEach((e: any) => { e.w = 1 + Math.round(6 * Math.log(e.conns + 1) / Math.log(maxM + 1)); });
    intArr.forEach((e: any) => { e.w = 1 + Math.round(3 * Math.log(e.conns + 1) / Math.log(maxI + 1)); });
    edgesRef.current = [...macroArr, ...intArr];

    // helpers used by position()
    const finalPos = (id: string) => { const b = baseRef.current[id]; if (!b) return null; const o = posOverride.current[id]; return { x: o ? o.x : b.x, y: o ? o.y : b.y }; };
    const finalR = (d: any) => baseRef.current[d.data.id].r * (sizeScale.current[d.data.id] || 1);

    // --- node join ---
    const nodes = root.descendants().filter((d: any) => d.depth > 0);
    const nSel = g.select("g.nodes").selectAll<SVGGElement, any>("g.node").data(nodes, (d: any) => d.data.id);
    nSel.exit().remove();
    const enter = nSel.enter().append("g").attr("class", "node").style("cursor", "grab");
    enter.append("circle");
    enter.append("text").attr("text-anchor", "middle").attr("pointer-events", "none");
    const all = enter.merge(nSel as any);

    const drag = d3.drag<SVGGElement, any>()
      .clickDistance(5)
      .on("start", (ev: any) => { ev.sourceEvent.stopPropagation(); })
      .on("drag", (ev: any, d: any) => {
        const tr = d3.zoomTransform(svgRef.current as any);
        const [mx, my] = d3.pointer(ev.sourceEvent, svgRef.current);
        posOverride.current[d.data.id] = { x: (mx - tr.x) / tr.k, y: (my - tr.y) / tr.k };
        positionRef.current(false);
      });
    all.call(drag as any);

    all.on("click", (ev: any, d: any) => {
      if (ev.defaultPrevented) return;
      ev.stopPropagation();
      if (d.data.type === "platform") {
        const s = expandedRef.current;
        s.has(d.data.id) ? s.delete(d.data.id) : s.add(d.data.id);
        setSel({ kind: "platform", id: d.data.id, label: d.data.label, count: d.data._count, worst: d.data._worst });
        setRk((k) => k + 1);
      } else {
        setSel({ kind: "service", ...d.data });
      }
    });

    // static styling (colors / text) — positions handled by position()
    all.select("circle")
      .attr("fill", (d: any) => d.data.type === "platform" ? HT[d.data._worst] : HC[d.data.health] || HC.ok)
      .attr("fill-opacity", (d: any) => d.data.type === "platform" && d.data._open ? 0.3 : 1)
      .attr("stroke", (d: any) => d.data.type === "platform" ? HC[d.data._worst] : (q && d.data.label.toLowerCase().includes(q) ? "#2b3a8c" : "#00000022"))
      .attr("stroke-width", (d: any) => d.data.type === "service" && q && d.data.label.toLowerCase().includes(q) ? 3 : (d.data.type === "platform" ? 2 : 1));
    all.select("text")
      .attr("font-size", (d: any) => d.data.type === "platform" ? 12 : 10)
      .attr("font-weight", (d: any) => d.data.type === "platform" ? 500 : 400)
      .attr("fill", (d: any) => d.data.type === "platform" ? "#3a4256" : "#555")
      .text((d: any) => d.data.type === "platform" ? (d.data._open ? d.data.label : short(d.data.label)) : short(d.data.label));

    // --- edge join ---
    const eSel = g.select("g.edges").selectAll<SVGLineElement, any>("line").data(edgesRef.current, (e: any) => e.key);
    eSel.exit().remove();
    eSel.enter().append("line")
      .merge(eSel as any)
      .attr("stroke", (e: any) => e.type === "internal" ? "#b6bccb" : "#9aa0a6")
      .attr("opacity", (e: any) => e.type === "internal" ? 0.6 : 0.5)
      .attr("stroke-width", (e: any) => e.w)
      .attr("marker-end", (e: any) => e.type === "macro" ? "url(#pk-arw)" : null);

    function position(animate = true) {
      g.select("g.nodes").selectAll<SVGGElement, any>("g.node").each(function (d: any) {
        const p = finalPos(d.data.id); if (!p) return; const r = finalR(d);
        const node = d3.select(this);
        const c = node.select("circle"), t = node.select("text");
        (animate ? c.transition().duration(400) as any : c).attr("cx", p.x).attr("cy", p.y).attr("r", r);
        const ty = d.data.type === "platform" ? (d.data._open ? p.y - r + 14 : p.y + 4) : p.y + r + 10;
        (animate ? t.transition().duration(400) as any : t)
          .attr("x", p.x).attr("y", ty)
          .attr("display", d.data.type === "service" && r < 11 ? "none" : null);
      });
      g.select("g.edges").selectAll<SVGLineElement, any>("line").each(function (e: any) {
        const a = finalPos(e.aId), b = finalPos(e.bId); if (!a || !b) return;
        const l = d3.select(this);
        (animate ? l.transition().duration(400) as any : l).attr("x1", a.x).attr("y1", a.y).attr("x2", b.x).attr("y2", b.y);
      });
    }
    positionRef.current = position;
    position(true);
  }

  return (
    <div style={{ width: "100%", height: "100%", display: "flex", flexDirection: "column" }}>
      <div style={{ display: "flex", gap: 10, alignItems: "center", padding: "8px 12px", borderBottom: "1px solid #eee", background: "#fbfbf9", flexWrap: "wrap" }}>
        <label style={{ fontSize: 13, color: "#666" }}>Size by</label>
        <select value={sizeBy} onChange={(e) => setSizeBy(e.target.value)}
          style={{ fontSize: 13, padding: "5px 8px", borderRadius: 8, border: "1px solid #d9d9d6" }}>
          {SIZES.map((s) => <option key={s} value={s}>{s[0].toUpperCase() + s.slice(1)}</option>)}
        </select>
        <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="search a service…"
          style={{ fontSize: 13, padding: "6px 10px", borderRadius: 8, border: "1px solid #d9d9d6", width: 180 }} />
        <button onClick={reset} style={{ fontSize: 12, padding: "5px 10px", borderRadius: 8, border: "1px solid #d9d9d6", background: "#fff" }}>Reset layout</button>
        <span style={{ fontSize: 12, color: "#888", marginLeft: "auto" }}>drag a circle to move it · drag canvas to pan · scroll to zoom</span>
      </div>
      <div style={{ flex: 1, minHeight: 0, display: "flex" }}>
        <svg ref={svgRef} style={{ flex: 1, minWidth: 0, background: "#fff" }} />
        {sel ? (
          <aside style={{ width: 240, borderLeft: "1px solid #e6e6e3", background: "#fff", padding: 16, overflowY: "auto" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <div style={{ fontSize: 12, color: "#888" }}>{sel.kind === "platform" ? "Platform" : "Service"}</div>
              <button onClick={() => setSel(null)} style={{ border: "none", background: "none", color: "#999", fontSize: 16 }}>×</button>
            </div>
            <div style={{ fontSize: 15, fontWeight: 500, margin: "4px 0 12px" }}>{sel.label}</div>
            {sel.kind === "service" ? (
              <>
                <Row k="health" v={sel.health} color={HC[sel.health]} />
                <Row k="role" v={sel.role} />
                <Row k="AZ" v={sel.az} />
                <Row k="instance" v={sel.itype} />
                <Row k="vCPU" v={sel.vcpu} />
                <Row k="traffic" v={fmtB(sel.bytes)} />
                <Row k="connections" v={sel.connections?.toLocaleString()} />
                <Row k="alarms firing" v={sel.alarms} color={sel.alarms ? HC.warn : undefined} />
              </>
            ) : (
              <>
                <Row k="worst health" v={sel.worst} color={HC[sel.worst]} />
                <Row k="services" v={sel.count} />
                <div style={{ fontSize: 12, color: "#999", marginTop: 8 }}>click the bubble to open / close it</div>
              </>
            )}
            <div style={{ marginTop: 14, paddingTop: 10, borderTop: "0.5px solid #f0f0ec" }}>
              <div style={{ fontSize: 12, color: "#888", marginBottom: 4 }}>circle size</div>
              <input type="range" min={0.4} max={3} step={0.1} key={sel.id}
                defaultValue={sizeScale.current[sel.id] || 1}
                onChange={(e) => { sizeScale.current[sel.id] = +e.target.value; positionRef.current(false); }}
                style={{ width: "100%" }} />
            </div>
          </aside>
        ) : null}
      </div>
    </div>
  );
}

function Row({ k, v, color }: { k: string; v: any; color?: string }) {
  return (
    <div style={{ display: "flex", justifyContent: "space-between", fontSize: 13, padding: "6px 0", borderTop: "0.5px solid #f0f0ec", gap: 10 }}>
      <span style={{ color: "#888" }}>{k}</span>
      <span style={{ color: color || "#333", textAlign: "right" }}>{v ?? "—"}</span>
    </div>
  );
}
