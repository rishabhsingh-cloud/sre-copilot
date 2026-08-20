// Relative by default -> same-origin. Next.js rewrites (dev) / nginx (prod) proxy
// these paths to the FastAPI backend. Override with NEXT_PUBLIC_API_URL only if you
// deliberately point the browser at a different backend origin.
const BASE = process.env.NEXT_PUBLIC_API_URL || "";

export type Node = { id: string; label: string; type: string; sub?: string };
export type Service = { id: string; name: string; criticality: string; nodes: Node[]; edges: [string, string][] };
export type Topology = { region: string; services: Service[]; shared_infra: any[]; known_risks: string[] };

export type PathNode = { label: string; sub?: string; health: "ok" | "warn" | "crit" | "idle" };
export type Diagnosis = {
  service_id?: string;
  severity: "ok" | "watch" | "warning" | "critical";
  summary: string;
  path: PathNode[];
  checked: { title: string; detail?: string }[];
  recommended: string[];
  highlight?: string[];
};

export async function getTopology(): Promise<Topology> {
  const r = await fetch(`${BASE}/topology`);
  if (!r.ok) throw new Error("failed to load topology");
  return r.json();
}

export type GraphNode = {
  id: string; label: string; kind?: string; health?: string;
  size?: number; color?: any; community_name?: string; selectors?: any; title?: string;
};
export type GraphEdge = { from: string; to: string; label?: string; dashes?: boolean; width?: number };
export type Graph = {
  region: string; counts: Record<string, number>;
  summary?: { firing_alarms: number; nodes_unhealthy: number };
  nodes: GraphNode[]; edges: GraphEdge[];
};

export async function getGraph(): Promise<Graph> {
  const r = await fetch(`${BASE}/graph`);
  if (!r.ok) throw new Error("failed to load graph");
  return r.json();
}

export type CyElements = {
  elements: { nodes: { data: any }[]; edges: { data: any }[] };
  summary: Record<string, number>;
};

export async function getArchitecture(): Promise<CyElements> {
  const r = await fetch(`${BASE}/architecture`);
  if (!r.ok) throw new Error("failed to load architecture");
  return r.json();
}

export type PackService = {
  id: string; label: string; type: "service"; health: string; role: string; env: string;
  az?: string; ip?: string; itype?: string; vcpu: number; bytes: number; connections: number; alarms: number;
};
export type PackPlatform = { id: string; label: string; type: "platform"; children: PackService[] };
export type Packing = {
  hierarchy: { id: string; label: string; type: "root"; children: PackPlatform[] };
  flows: { source: string; target: string; connections: number; bytes: number }[];
  flows_source: string;
  summary: Record<string, number>;
};

export async function getPacking(): Promise<Packing> {
  const r = await fetch(`${BASE}/packing`);
  if (!r.ok) throw new Error("failed to load packing");
  return r.json();
}

export async function ask(question: string): Promise<Diagnosis> {
  const r = await fetch(`${BASE}/ask`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question }),
  });
  if (!r.ok) throw new Error("ask failed");
  return r.json();
}

export type Report = {
  report_id: string;
  title: string;
  report_type: "incident" | "health" | "cost" | "deep-dive";
  url: string; // open inline; append ?download=1 for an attachment
};

export type ChatReply =
  | { kind: "text"; text: string }
  | { kind: "diagnosis"; diagnosis: Diagnosis }
  | { kind: "report"; report: Report };

export type ChatResponse = { session_id: string; reply: ChatReply };

export async function chat(question: string, sessionId: string | null): Promise<ChatResponse> {
  const r = await fetch(`${BASE}/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question, session_id: sessionId }),
  });
  if (!r.ok) throw new Error("chat failed");
  return r.json();
}

// /report command → deterministic report-writer run (same body shape as chat).
export async function report(question: string, sessionId: string | null): Promise<ChatResponse> {
  const r = await fetch(`${BASE}/report`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question, session_id: sessionId }),
  });
  if (!r.ok) throw new Error("report failed");
  return r.json();
}

export async function resetChat(sessionId: string | null): Promise<void> {
  if (!sessionId) return;
  await fetch(`${BASE}/chat/reset`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question: "", session_id: sessionId }),
  }).catch(() => {});
}

// Durable chat history (SQLite-backed on the server).
export type ChatSummary = {
  session_id: string; title: string; created_at: string; updated_at: string; messages: number;
};
export type StoredMsg =
  | { role: "user"; text: string }
  | { role: "assistant"; kind: "text"; text: string }
  | { role: "assistant"; kind: "diagnosis"; diagnosis: Diagnosis }
  | { role: "assistant"; kind: "report"; report: Report };

export async function listChats(): Promise<ChatSummary[]> {
  const r = await fetch(`${BASE}/chat/list`);
  if (!r.ok) throw new Error("failed to list chats");
  return (await r.json()).sessions ?? [];
}

export async function getHistory(sessionId: string): Promise<StoredMsg[]> {
  const r = await fetch(`${BASE}/chat/history/${encodeURIComponent(sessionId)}`);
  if (!r.ok) throw new Error("failed to load chat");
  return (await r.json()).messages ?? [];
}
