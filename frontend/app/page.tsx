"use client";

import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { chatStream, report as reportApi, resetChat, listChats, getHistory, type Diagnosis, type Report, type ChatSummary } from "../lib/api";

// Minimal, dependency-free inline Markdown: **bold**, `code`, and ![alt](url) images
// (so chart images from the charts MCP render in chat). Newlines/bullets are preserved
// by the bubble's white-space: pre-wrap.
function renderInline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  const re = /!\[([^\]]*)\]\((https?:\/\/[^)\s]+)\)|\*\*([^*]+)\*\*|`([^`]+)`/g;
  let last = 0, m: RegExpExecArray | null, k = 0;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    if (m[2] !== undefined) out.push(
      // eslint-disable-next-line @next/next/no-img-element
      <img key={k++} src={m[2]} alt={m[1] || "chart"}
        style={{ maxWidth: "100%", borderRadius: 8, border: "1px solid #ecece8", display: "block", margin: "8px 0" }} />);
    else if (m[3] !== undefined) out.push(<strong key={k++}>{m[3]}</strong>);
    else out.push(<code key={k++} style={{ background: "#ecece8", borderRadius: 4, padding: "1px 4px", fontSize: 13 }}>{m[4]}</code>);
    last = re.lastIndex;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

const HEALTH: Record<string, string> = { ok: "#1f9d55", warn: "#d9a441", crit: "#d64545", idle: "#9aa0a6" };
const SEVERITY: Record<string, { bg: string; text: string; label: string }> = {
  ok: { bg: "#e7f5ec", text: "#0f5132", label: "healthy" },
  watch: { bg: "#eef1fb", text: "#2b3a8c", label: "watch" },
  warning: { bg: "#fdf3e0", text: "#7a5b12", label: "warning" },
  critical: { bg: "#fbe9e9", text: "#7a1f1f", label: "critical" },
};
const EXAMPLES = ["Is anything down right now?", "Why is CommonAPI alerting?", "Is the GST platform healthy?"];
const STORE_KEY = "sre.chat.v1";

function timeAgo(iso: string): string {
  const t = new Date(iso).getTime();
  if (!t) return "";
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

// Derive a single highlight token from a diagnosis. Map node names are hyphenated
// topology names (ApiRouter-1-Prod, ARAP-App-1-Prod, Elasticsearch-Node-1-Prod) and
// the map highlights any node whose name CONTAINS this lowercased substring.
function highlightTerm(diag: Diagnosis): string {
  const firstWord = (s: string) =>
    (s || "").replace(/\(.*?\)/g, " ").trim().split(/[\s/,]+/)[0].toLowerCase();
  // Prefer the agent-supplied infra node token (matches the map's node names).
  if (diag.highlight && diag.highlight.length && diag.highlight[0].trim())
    return diag.highlight[0].trim().toLowerCase();
  if (diag.service_id && diag.service_id.trim()) return diag.service_id.trim().toLowerCase();
  const path = diag.path || [];
  const focal = path.find((p) => p.health === "crit") || path.find((p) => p.health === "warn") || path[0];
  return focal ? firstWord(focal.label) : "";
}

type Msg =
  | { role: "user"; text: string }
  | { role: "assistant"; kind: "text"; text: string }
  | { role: "assistant"; kind: "diagnosis"; diagnosis: Diagnosis }
  | { role: "assistant"; kind: "report"; report: Report };

const REPORT_TYPE_LABELS: Record<Report["report_type"], string> = {
  incident: "Incident / RCA", health: "Fleet Health", cost: "Cost / FinOps", "deep-dive": "Deep Dive",
};

function ReportCard({ report }: { report: Report }) {
  const label = REPORT_TYPE_LABELS[report.report_type] || "Report";
  const btn: CSSProperties = {
    fontSize: 13, fontWeight: 600, padding: "7px 14px", borderRadius: 8,
    textDecoration: "none", display: "inline-block",
  };
  return (
    <div>
      <span style={{ background: "#eef1fb", color: "#2b3a8c", fontSize: 12, fontWeight: 600, padding: "3px 10px", borderRadius: 999 }}>{label}</span>
      <p style={{ fontSize: 15, fontWeight: 600, lineHeight: 1.5, margin: "10px 0 4px" }}>{report.title}</p>
      <p style={{ fontSize: 13, color: "#666", margin: "0 0 12px" }}>
        Interactive report ready — charts support hover and zoom. Use your browser's Print for a PDF copy.
      </p>
      <div style={{ display: "flex", gap: 8 }}>
        <a href={report.url} target="_blank" rel="noreferrer"
          style={{ ...btn, background: "#2b3a8c", color: "#fff", border: "1px solid #2b3a8c" }}>Open report</a>
        <a href={`${report.url}?download=1`}
          style={{ ...btn, background: "#fff", color: "#2b3a8c", border: "1px solid #c9cfe8" }}>Download</a>
      </div>
    </div>
  );
}

function DiagnosisCard({ diag }: { diag: Diagnosis }) {
  const sev = SEVERITY[diag.severity] || SEVERITY.watch;
  return (
    <div>
      <span style={{ background: sev.bg, color: sev.text, fontSize: 12, fontWeight: 600, padding: "3px 10px", borderRadius: 999 }}>{sev.label}</span>
      <p style={{ fontSize: 15, lineHeight: 1.6, marginTop: 12 }}>{diag.summary}</p>

      {diag.path?.length ? (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center", margin: "12px 0" }}>
          {diag.path.map((p, i) => (
            <span key={i} style={{ display: "flex", alignItems: "center", gap: 6 }}>
              <span style={{ fontSize: 12, padding: "4px 9px", borderRadius: 8, border: `1.5px solid ${HEALTH[p.health] || "#ccc"}`, color: "#333" }}>{p.label}</span>
              {i < diag.path.length - 1 ? <span style={{ color: "#bbb" }}>›</span> : null}
            </span>
          ))}
        </div>
      ) : null}

      {diag.checked?.length ? (
        <>
          <div style={{ fontSize: 12, color: "#888", margin: "16px 0 4px" }}>What I checked</div>
          {diag.checked.map((c, i) => (
            <div key={i} style={{ display: "flex", gap: 8, padding: "6px 0", borderTop: "1px solid #f0f0ec" }}>
              <span style={{ color: "#1f9d55" }}>✓</span>
              <div><div style={{ fontSize: 14 }}>{c.title}</div>{c.detail ? <div style={{ fontSize: 13, color: "#666" }}>{c.detail}</div> : null}</div>
            </div>
          ))}
        </>
      ) : null}

      {diag.recommended?.length ? (
        <>
          <div style={{ fontSize: 12, color: "#888", margin: "16px 0 4px" }}>Recommended</div>
          {diag.recommended.map((r, i) => (
            <div key={i} style={{ display: "flex", gap: 8, padding: "6px 0", borderTop: "1px solid #f0f0ec" }}>
              <span style={{ color: "#2b3a8c" }}>→</span><div style={{ fontSize: 14 }}>{r}</div>
            </div>
          ))}
        </>
      ) : null}
    </div>
  );
}

// ---- Live investigation activity feed ---------------------------------------------
// Streamed while the agent works (tool calls, thinking snippets, subagent progress);
// transient by design — NEVER stored in `messages` (which persists to localStorage).

type ActivityItem = { kind: "thinking" | "tool" | "agent"; label: string; detail?: string; progress?: boolean };

function fmtTokens(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

function FeedRow({ it, live }: { it: ActivityItem; live?: boolean }) {
  const thinking = it.kind === "thinking";
  // Tool labels are "Source · action" — bold the source instead of using an icon.
  const dot = !thinking ? it.label.indexOf("·") : -1;
  const source = dot > 0 ? it.label.slice(0, dot).trim() : null;
  const action = dot > 0 ? it.label.slice(dot + 1).trim() : it.label;
  return (
    <div style={{ display: "flex", gap: 8, padding: "6px 0", borderTop: "1px solid #f0f0ec", animation: "sre-fade-in .3s ease both" }}>
      <div style={{ minWidth: 0, flex: 1 }}>
        <div className={live ? "sre-shimmer" : undefined}
          style={{ fontSize: 13, fontStyle: thinking ? "italic" : undefined,
                   color: live ? undefined : thinking ? "#888" : "#333" }}>
          {source ? <><strong>{source}</strong> · {action}</> : thinking ? action : <strong>{action}</strong>}
        </div>
        {it.detail ? (
          <div style={{ fontSize: 12, color: "#999", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{it.detail}</div>
        ) : null}
      </div>
    </div>
  );
}

function ActivityFeed({ items }: { items: ActivityItem[] }) {
  const [secs, setSecs] = useState(0);
  const listRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => { const t = setInterval(() => setSecs((s) => s + 1), 1000); return () => clearInterval(t); }, []);
  useEffect(() => { listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: "smooth" }); }, [items.length]);
  const mm = Math.floor(secs / 60), ss = String(secs % 60).padStart(2, "0");
  return (
    <div style={{ margin: "10px 0", background: "#f7f7f4", border: "1px solid #ecece8", borderRadius: "12px 12px 12px 2px", padding: "12px 14px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <span style={{ width: 8, height: 8, borderRadius: 999, background: "#2b3a8c", animation: "sre-pulse 1.2s ease-in-out infinite", flexShrink: 0 }} />
        <span className="sre-shimmer" style={{ fontSize: 13, fontWeight: 600 }}>Investigating…</span>
        <span style={{ marginLeft: "auto", fontSize: 12, color: "#999", fontVariantNumeric: "tabular-nums" }}>{mm}:{ss}</span>
      </div>
      {items.length ? (
        <div ref={listRef} style={{ marginTop: 8, maxHeight: 220, overflowY: "auto" }}>
          {items.map((it, i) => <FeedRow key={i} it={it} live={i === items.length - 1} />)}
        </div>
      ) : null}
    </div>
  );
}

// After the answer lands, the feed collapses to one expandable line above it.
function CollapsedActivity({ items, secs }: { items: ActivityItem[]; secs: number }) {
  const [open, setOpen] = useState(false);
  const steps = items.filter((i) => i.kind !== "thinking").length;
  return (
    <div style={{ margin: "2px 0 6px" }}>
      <button onClick={() => setOpen((o) => !o)}
        style={{ fontSize: 12, color: "#888", background: "none", border: "none", cursor: "pointer", padding: "2px 0", display: "flex", alignItems: "center", gap: 6 }}>
        <span style={{ color: "#1f9d55" }}>✓</span>
        <span>Investigated · {steps} {steps === 1 ? "check" : "checks"} · {secs}s</span>
        <span style={{ fontSize: 10 }}>{open ? "▾" : "▸"}</span>
      </button>
      {open ? (
        <div style={{ background: "#f7f7f4", border: "1px solid #ecece8", borderRadius: 10, padding: "6px 12px", marginTop: 4, maxHeight: 260, overflowY: "auto" }}>
          {items.map((it, i) => <FeedRow key={i} it={it} />)}
        </div>
      ) : null}
    </div>
  );
}

export default function Page() {
  const [q, setQ] = useState("");
  const [messages, setMessages] = useState<Msg[]>([]);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [hydrated, setHydrated] = useState(false);
  const [chats, setChats] = useState<ChatSummary[]>([]);
  const [histOpen, setHistOpen] = useState(true);
  const [mapView, setMapView] = useState<"network" | "l7" | "aws">("network");
  // Live investigation feed: transient per-run state, kept OUT of `messages`
  // (which persists to localStorage). `lastRun` powers the collapsed summary line.
  const [activity, setActivity] = useState<ActivityItem[]>([]);
  const [lastRun, setLastRun] = useState<{ items: ActivityItem[]; secs: number } | null>(null);
  const activityRef = useRef<ActivityItem[]>([]);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<HTMLIFrameElement | null>(null);

  // Tell the map (iframe) to highlight a service by name (empty string clears it).
  function highlightOnMap(term: string) {
    // value = first token → glows the whole family via the map's substring highlight;
    // focus = full term → the map word-matches it to the exact node and zooms (flyTo).
    const t = (term || "").trim();
    const value = t.split(/\s+/)[0] || "";
    mapRef.current?.contentWindow?.postMessage({ type: "sre-highlight", value, focus: t }, "*");
  }

  // Load persisted transcript + session id once, on the client.
  useEffect(() => {
    try {
      const raw = localStorage.getItem(STORE_KEY);
      if (raw) {
        const d = JSON.parse(raw);
        setMessages(Array.isArray(d.messages) ? d.messages : []);
        setSessionId(d.sessionId ?? null);
      }
      const ho = localStorage.getItem("sre.hist.open");
      if (ho !== null) setHistOpen(ho === "1");
    } catch { /* ignore corrupt storage */ }
    setHydrated(true);
  }, []);

  // Remember the sidebar collapsed/expanded preference.
  useEffect(() => {
    if (!hydrated) return;
    try { localStorage.setItem("sre.hist.open", histOpen ? "1" : "0"); } catch { /* quota */ }
  }, [histOpen, hydrated]);

  // Persist on every change (after hydration so we never clobber stored state with []).
  useEffect(() => {
    if (!hydrated) return;
    try { localStorage.setItem(STORE_KEY, JSON.stringify({ messages, sessionId })); } catch { /* quota */ }
  }, [messages, sessionId, hydrated]);

  useEffect(() => { bottomRef.current?.scrollIntoView({ behavior: "smooth" }); }, [messages, loading, activity]);

  const refreshChats = () => { listChats().then(setChats).catch(() => {}); };
  useEffect(() => { refreshChats(); }, []);

  // Open a past conversation: load its transcript, resume its session, re-highlight the map.
  async function openChat(id: string) {
    if (loading || id === sessionId) return;
    try {
      const msgs = (await getHistory(id)) as Msg[];
      setMessages(msgs);
      setSessionId(id);
      setErr("");
      setLastRun(null);   // feed summaries are per-live-run, not part of history
      const lastDiag = [...msgs].reverse().find(
        (m) => m.role === "assistant" && (m as { kind?: string }).kind === "diagnosis"
      ) as Extract<Msg, { kind: "diagnosis" }> | undefined;
      highlightOnMap(lastDiag ? highlightTerm(lastDiag.diagnosis) : "");
    } catch {
      setErr("Couldn't load that conversation.");
    }
  }

  async function deleteChat(id: string, e: { stopPropagation: () => void }) {
    e.stopPropagation();
    await resetChat(id);
    if (id === sessionId) { setMessages([]); setSessionId(null); highlightOnMap(""); }
    refreshChats();
  }

  async function send(question: string) {
    const qq = question.trim();
    if (!qq || loading) return;
    // "/report <request>" routes to the deterministic report-writer endpoint.
    const isReport = /^\/report\b/i.test(qq);
    const body = isReport ? qq.replace(/^\/report\s*/i, "").trim() : qq;
    if (isReport && !body) { setErr("Usage: /report <what to report on>, e.g. /report weekly fleet health"); return; }
    setQ("");
    setErr("");
    setMessages((m) => [...m, { role: "user", text: qq }]);
    setLoading(true);
    setLastRun(null);
    activityRef.current = [];
    setActivity([]);
    const started = Date.now();
    try {
      const { session_id, reply } = await (isReport
        ? reportApi(body, sessionId)
        : chatStream(qq, sessionId, (ev) => {
            const item: ActivityItem =
              ev.type === "thinking" ? { kind: "thinking", label: ev.text }
              : ev.type === "reasoning" ? { kind: "thinking", label: `Reasoning… ~${fmtTokens(ev.tokens)} tokens`, progress: true }
              : ev.type === "agent" ? { kind: "agent", label: ev.label, detail: ev.detail }
              : { kind: "tool", label: ev.label, detail: ev.detail };
            const prev = activityRef.current;
            // Reasoning ticks update one row in place instead of appending.
            activityRef.current =
              item.progress && prev.length && prev[prev.length - 1].progress
                ? [...prev.slice(0, -1), item]
                : [...prev, item];
            setActivity(activityRef.current);
          }));
      if (activityRef.current.length)
        setLastRun({
          items: activityRef.current.map((it) =>
            it.progress ? { ...it, label: it.label.replace("Reasoning…", "Reasoned"), progress: false } : it),
          secs: Math.max(1, Math.round((Date.now() - started) / 1000)),
        });
      setSessionId(session_id);
      setMessages((m) => [...m,
        reply.kind === "diagnosis" ? { role: "assistant", kind: "diagnosis", diagnosis: reply.diagnosis }
        : reply.kind === "report" ? { role: "assistant", kind: "report", report: reply.report }
        : { role: "assistant", kind: "text", text: reply.text }]);
      if (reply.kind === "diagnosis") highlightOnMap(highlightTerm(reply.diagnosis));
      refreshChats();   // reflect the new/updated conversation in the history sidebar
    } catch {
      setErr("The agent request failed — check the backend logs and your ANTHROPIC_API_KEY.");
    } finally {
      setLoading(false);
      setActivity([]);
      activityRef.current = [];
    }
  }

  // Start a fresh conversation. Does NOT delete the current one — it stays in history.
  function newChat() {
    setMessages([]);
    setSessionId(null);
    setErr("");
    setLastRun(null);
    highlightOnMap("");
    refreshChats();
  }

  const empty = messages.length === 0;

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100vh" }}>
      <header style={{ display: "flex", justifyContent: "space-between", alignItems: "center",
        padding: "14px 20px", borderBottom: "1px solid #e6e6e3", background: "#fff" }}>
        <div style={{ fontWeight: 600, fontSize: 16 }}>SRE Copilot</div>
        <div style={{ fontSize: 13, color: "#1f9d55" }}>● live · ap-south-1</div>
      </header>

      <div style={{ display: "flex", flex: 1, minHeight: 0 }}>
        {histOpen ? (
        <aside style={{ width: 230, borderRight: "1px solid #e6e6e3", background: "#fafafa", display: "flex", flexDirection: "column", minHeight: 0 }}>
          <div style={{ display: "flex", gap: 6, padding: 12, borderBottom: "1px solid #f0f0ec" }}>
            <button onClick={newChat}
              style={{ flex: 1, fontSize: 13, fontWeight: 600, padding: "8px 10px", borderRadius: 8, border: "1px solid #d9d9d6", background: "#fff", color: "#333", cursor: "pointer" }}>
              + New chat
            </button>
            <button onClick={() => setHistOpen(false)} title="Collapse history"
              style={{ padding: "0 10px", borderRadius: 8, border: "1px solid #d9d9d6", background: "#fff", color: "#888", cursor: "pointer", fontSize: 14 }}>
              «
            </button>
          </div>
          <div style={{ flex: 1, overflowY: "auto", minHeight: 0 }}>
            {chats.length === 0 ? (
              <div style={{ fontSize: 12, color: "#999", padding: 14, lineHeight: 1.5 }}>No past chats yet.</div>
            ) : chats.map((c) => {
              const active = c.session_id === sessionId;
              return (
                <div key={c.session_id} onClick={() => openChat(c.session_id)} title={c.title}
                  style={{ position: "relative", padding: "10px 12px", cursor: "pointer",
                    borderBottom: "1px solid #f0f0ec", background: active ? "#eef1fb" : "transparent" }}>
                  <div style={{ fontSize: 13, color: "#222", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", paddingRight: 16 }}>
                    {c.title || "Untitled"}
                  </div>
                  <div style={{ fontSize: 11, color: "#999", marginTop: 2 }}>{timeAgo(c.updated_at)} · {c.messages} msg</div>
                  <button title="Delete" onClick={(e) => deleteChat(c.session_id, e)}
                    style={{ position: "absolute", top: 7, right: 6, border: "none", background: "transparent", color: "#c4c4c0", cursor: "pointer", fontSize: 15, lineHeight: 1 }}>
                    ×
                  </button>
                </div>
              );
            })}
          </div>
          <div style={{ fontSize: 11, color: "#aaa", padding: "8px 12px", borderTop: "1px solid #f0f0ec" }}>History · durable</div>
        </aside>
        ) : (
          <div style={{ width: 40, borderRight: "1px solid #e6e6e3", background: "#fafafa", display: "flex", flexDirection: "column", alignItems: "center", gap: 12, paddingTop: 12 }}>
            <button onClick={() => setHistOpen(true)} title="Show chat history"
              style={{ padding: "6px 8px", borderRadius: 8, border: "1px solid #d9d9d6", background: "#fff", color: "#555", cursor: "pointer", fontSize: 14 }}>
              »
            </button>
            <div style={{ writingMode: "vertical-rl", fontSize: 11, color: "#aaa", letterSpacing: 1 }}>History</div>
          </div>
        )}

        <aside style={{ width: 420, borderRight: "1px solid #e6e6e3", background: "#fff", display: "flex", flexDirection: "column", minHeight: 0 }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", padding: "10px 16px", borderBottom: "1px solid #f0f0ec" }}>
            <span style={{ fontSize: 13, color: "#888" }}>Conversation</span>
            <button onClick={newChat} disabled={empty && !sessionId}
              style={{ fontSize: 12, padding: "4px 10px", borderRadius: 8, border: "1px solid #d9d9d6", background: "#fff", color: "#555", cursor: "pointer" }}>
              New chat
            </button>
          </div>

          <div style={{ flex: 1, overflowY: "auto", padding: 16, minHeight: 0 }}>
            {empty ? (
              <div style={{ fontSize: 14, color: "#777", lineHeight: 1.6 }}>
                Ask a question and I'll diagnose it against live CloudWatch alarms, ELB target health and
                EC2 status — then point you at the affected services on the map. I remember the conversation,
                so follow-ups like “why?” or “what about the primary?” work. Read-only.
              </div>
            ) : null}

            {messages.map((m, i) =>
              m.role === "user" ? (
                <div key={i} style={{ display: "flex", justifyContent: "flex-end", margin: "10px 0" }}>
                  <div style={{ maxWidth: "85%", background: "#2b3a8c", color: "#fff", fontSize: 14, lineHeight: 1.5,
                    padding: "8px 12px", borderRadius: "12px 12px 2px 12px" }}>{m.text}</div>
                </div>
              ) : (
                <div key={i} style={{ margin: "10px 0" }}>
                  {i === messages.length - 1 && lastRun ? <CollapsedActivity items={lastRun.items} secs={lastRun.secs} /> : null}
                  <div style={{ background: "#f7f7f4", border: "1px solid #ecece8", borderRadius: "12px 12px 12px 2px", padding: "12px 14px" }}>
                    {m.kind === "diagnosis"
                      ? <DiagnosisCard diag={m.diagnosis} />
                      : m.kind === "report"
                      ? <ReportCard report={m.report} />
                      : <div style={{ fontSize: 14, lineHeight: 1.6, whiteSpace: "pre-wrap" }}>{renderInline(m.text)}</div>}
                  </div>
                </div>
              )
            )}

            {loading ? <ActivityFeed items={activity} /> : null}
            {err ? <div style={{ marginTop: 12, color: "#7a1f1f", fontSize: 13 }}>{err}</div> : null}

            {empty ? (
              <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 16 }}>
                {EXAMPLES.map((ex) => (
                  <button key={ex} onClick={() => send(ex)}
                    style={{ fontSize: 12, padding: "5px 10px", borderRadius: 999, border: "1px solid #d9d9d6", background: "#fff", color: "#333", cursor: "pointer" }}>{ex}</button>
                ))}
              </div>
            ) : null}

            <div ref={bottomRef} />
          </div>

          <div style={{ display: "flex", gap: 8, padding: 16, borderTop: "1px solid #f0f0ec" }}>
            <input value={q} onChange={(e) => setQ(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(q); } }}
              placeholder="Ask… e.g. is anything down? — or /report weekly fleet health"
              style={{ flex: 1, padding: "9px 11px", borderRadius: 8, border: "1px solid #d9d9d6", fontSize: 14 }} />
            <button onClick={() => send(q)} disabled={loading || !q.trim()}
              style={{ padding: "0 14px", borderRadius: 8, border: "1px solid #c9c9c6", background: "#f2f2ef", cursor: loading ? "default" : "pointer" }}>
              {loading ? "…" : "Send"}
            </button>
          </div>
        </aside>

        <main style={{ flex: 1, minWidth: 0, display: "flex", flexDirection: "column" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 6, padding: "7px 12px", borderBottom: "1px solid #e6e6e3", background: "#fff" }}>
            <span style={{ fontSize: 12, color: "#888", marginRight: 2 }}>View:</span>
            <button onClick={() => setMapView("network")}
              style={{ fontSize: 12, padding: "4px 12px", borderRadius: 8, cursor: "pointer",
                border: `1px solid ${mapView === "network" ? "#2b3a8c" : "#d9d9d6"}`,
                background: mapView === "network" ? "#eef1fb" : "#fff",
                color: mapView === "network" ? "#2b3a8c" : "#555", fontWeight: mapView === "network" ? 600 : 400 }}>
              Network (L3/L4)
            </button>
            <button onClick={() => setMapView("l7")}
              style={{ fontSize: 12, padding: "4px 12px", borderRadius: 8, cursor: "pointer",
                border: `1px solid ${mapView === "l7" ? "#2b3a8c" : "#d9d9d6"}`,
                background: mapView === "l7" ? "#eef1fb" : "#fff",
                color: mapView === "l7" ? "#2b3a8c" : "#555", fontWeight: mapView === "l7" ? 600 : 400 }}>
              App dependencies (L7)
            </button>
            <button onClick={() => setMapView("aws")}
              style={{ fontSize: 12, padding: "4px 12px", borderRadius: 8, cursor: "pointer",
                border: `1px solid ${mapView === "aws" ? "#2b3a8c" : "#d9d9d6"}`,
                background: mapView === "aws" ? "#eef1fb" : "#fff",
                color: mapView === "aws" ? "#2b3a8c" : "#555", fontWeight: mapView === "aws" ? 600 : 400 }}>
              Infrastructure (AWS)
            </button>
          </div>
          <div style={{ flex: 1, position: "relative", minHeight: 0 }}>
            <iframe ref={mapRef} src="/reveal-map-live2.html" title="Reveal Map"
              style={{ position: "absolute", inset: 0, width: "100%", height: "100%", border: "none",
                display: mapView === "network" ? "block" : "none" }} />
            <iframe src="/l7-map.html" title="Layer-7 Topology"
              style={{ position: "absolute", inset: 0, width: "100%", height: "100%", border: "none",
                display: mapView === "l7" ? "block" : "none" }} />
            <iframe src="/aws-map.html" title="AWS Infrastructure"
              style={{ position: "absolute", inset: 0, width: "100%", height: "100%", border: "none",
                display: mapView === "aws" ? "block" : "none" }} />
          </div>
        </main>
      </div>
    </div>
  );
}
