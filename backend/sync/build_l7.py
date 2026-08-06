"""Build a Layer-7 (application) topology from New Relic.

Unlike flows.json (VPC Flow Logs = L3/L4 network connections), this captures the
APPLICATION view from New Relic:

  * nodes           — APM services + golden signals (Transaction)
  * service_map     — the AUTHORITATIVE dependency graph via NerdGraph relatedEntities
                      (CALLS): service->service + service->external, exactly what NR's
                      Service Map draws. This is the most complete edge source.
  * datastore_edges — service -> datastore @ host, with call volume + latency (Span)
  * messaging_edges — service -> Kafka/RabbitMQ topic (Span MessageBroker names)
  * external_edges  — service -> external host, with volume + errors (Span http)
  * endpoints       — per-endpoint golden signals (the L7 routes)
  * coverage        — which fleet nodes are APM-instrumented vs not (the real gap)

Read-only: NRQL via agent._nrql, and NerdGraph GraphQL via a local helper. Needs
NEWRELIC_API_KEY (from backend/.env). Writes app/data/l7.json.

    cd backend && PYTHONPATH=. .venv/bin/python -m sync.build_l7 ["<SINCE window>"]

Default window "1 hour ago". Note: the service_map (relationships) is not windowed by
NR the same way; it reflects NR's recent relationship detection.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv()  # NEWRELIC_API_KEY / NEWRELIC_ACCOUNT_ID from backend/.env

from app import agent  # noqa: E402  (reuse read-only NRQL helper + NR account)

OUT = Path(__file__).parent.parent / "app" / "data" / "l7.json"
WINDOW = sys.argv[1] if len(sys.argv) > 1 else "1 hour ago"
NR_GRAPHQL = "https://api.newrelic.com/graphql"


# ---- NRQL (read-only, via the existing agent helper) --------------------------------
def _rows(label: str, query: str) -> list[dict]:
    r = agent._nrql(query)
    if r.get("error"):
        print(f"  ! {label}: {r['error']}")
        return []
    res = r.get("results", []) or []
    print(f"  {label}: {len(res)} row(s)")
    return res


def _fval(row: dict, idx: int):
    f = row.get("facet")
    if isinstance(f, list):
        return f[idx] if idx < len(f) else None
    return f if idx == 0 else None


# ---- NerdGraph GraphQL (read-only) --------------------------------------------------
def _nerdgraph(query: str, variables: dict | None = None) -> dict:
    import os
    key = os.getenv("NEWRELIC_API_KEY", "").strip()
    if not key:
        return {"error": "NEWRELIC_API_KEY is not set"}
    try:
        r = httpx.post(NR_GRAPHQL, headers={"Content-Type": "application/json", "API-Key": key},
                       json={"query": query, "variables": variables or {}}, timeout=60)
        return r.json()
    except Exception as e:
        return {"error": str(e)}


def apm_entities() -> list[dict]:
    """The authoritative list of APM-instrumented services (name + guid)."""
    q = ('{ actor { entitySearch(query: "domain = \'APM\' AND type = \'APPLICATION\'") '
         '{ count results { entities { guid name reporting } } } } }')
    j = _nerdgraph(q)
    if j.get("error") or j.get("errors"):
        print(f"  ! apm_entities: {j.get('error') or j.get('errors')}")
        return []
    es = (((j.get("data") or {}).get("actor") or {}).get("entitySearch") or {})
    ents = ((es.get("results") or {}).get("entities")) or []
    return [{"guid": e["guid"], "name": (e.get("name") or "").strip('"'), "reporting": e.get("reporting")}
            for e in ents]


def _host_core(host: str) -> str:
    """Leading label of a host, letters only: 'commonapi.mastersindia.co:443' -> 'commonapi'."""
    lead = (host or "").split(":")[0].split(".")[0]
    return "".join(c for c in lead.lower() if c.isalpha())


def service_map(ents: list[dict]) -> list[dict]:
    """Authoritative dependency edges via relatedEntities(CALLS) — service->service and
    service->external, deduped, keeping only outbound app calls (drops synthetic monitors).

    NR only tags an edge service->service when distributed tracing links both APM apps;
    otherwise the target is the raw host. We additionally RESOLVE those hosts back to a
    service when the host's leading label matches an APM app (e.g. commonapi.mastersindia.co
    -> commonapi-docker), so the main services show as connected. Heuristic; `via_host` keeps
    the original host for transparency."""
    apm = [(e["name"], "".join(c for c in (e["name"] or "").lower() if c.isalpha())) for e in ents if e.get("name")]

    def resolve(host):
        hc = _host_core(host)
        if len(hc) < 5:
            return None  # too short/generic to match safely
        for name, n in apm:
            if n and (hc in n or n in hc):
                return name
        return None

    guids = [e["guid"] for e in ents]
    edges, seen = [], set()
    for i in range(0, len(guids), 10):
        batch = guids[i:i + 10]
        q = ('{ actor { entities(guids: %s) { name entityType '
             'relatedEntities(filter: {relationshipTypes: {include: [CALLS]}}) '
             '{ results { source { entity { name entityType } } target { entity { name entityType } } } } } } }'
             % json.dumps(batch))
        j = _nerdgraph(q)
        for ent in (((j.get("data") or {}).get("actor") or {}).get("entities") or []):
            for e in ((ent.get("relatedEntities") or {}).get("results") or []):
                s = (e.get("source") or {}).get("entity") or {}
                t = (e.get("target") or {}).get("entity") or {}
                if s.get("entityType") != "APM_APPLICATION_ENTITY":
                    continue  # keep outbound app calls only
                src, tgt = s.get("name"), t.get("name")
                if not src or not tgt:
                    continue
                kind = "service" if t.get("entityType") == "APM_APPLICATION_ENTITY" else "external"
                via = None
                if kind == "external":
                    r = resolve(tgt)
                    if r and r != src:
                        via, tgt, kind = tgt, r, "service"
                if src == tgt:
                    continue
                k = (src, tgt)
                if k in seen:
                    continue
                seen.add(k)
                edge = {"source": src, "target": tgt, "target_kind": kind}
                if via:
                    edge["via_host"] = via
                edges.append(edge)
    print(f"  service_map: {len(edges)} edge(s)")
    return edges


def call_urls(window: str) -> list[dict]:
    """Downstream URLs each service calls (what API on the other service is hit)."""
    rows = _rows("call_urls", (
        "SELECT count(*) AS 'calls' FROM Span WHERE http.url IS NOT NULL "
        f"FACET appName, server.address, http.url SINCE {window} LIMIT MAX"))
    return [{"service": _fval(r, 0), "host": _fval(r, 1), "url": _fval(r, 2), "calls": r.get("calls")}
            for r in rows]


def messaging_edges(window: str) -> list[dict]:
    """service -> queue/topic, parsed from Span MessageBroker names (e.g. Kafka)."""
    rows = _rows("messaging", (
        "SELECT count(*) AS 'calls' FROM Span WHERE name LIKE 'MessageBroker%' "
        f"FACET appName, name SINCE {window} LIMIT MAX"))
    agg: dict[tuple, dict] = {}
    for r in rows:
        svc = _fval(r, 0)
        nm = _fval(r, 1) or ""
        parts = nm.split("/")
        system = parts[1] if len(parts) > 1 else "queue"
        topic = None
        if "Named" in parts:
            j = parts.index("Named")
            topic = parts[j + 1] if j + 1 < len(parts) else None
        topic = topic or (parts[-1] if parts else nm)
        op = "produce" if "Produce" in parts else ("consume" if "Consume" in parts else "")
        key = (svc, system, topic)
        a = agg.setdefault(key, {"service": svc, "system": system, "topic": topic, "op": op, "calls": 0})
        a["calls"] += int(r.get("calls") or 0)
    print(f"  messaging: {len(agg)} edge(s)")
    return list(agg.values())


def coverage(apm_names: list[str]) -> dict:
    """Which fleet nodes are APM-instrumented vs not (best-effort fuzzy name match)."""
    fleet = []
    try:
        from app import graph
        g = graph.load()
        # Only REAL hosts (have a private_ip selector) — skip platform/region/concept nodes.
        for n in g.get("nodes", []):
            sel = n.get("selectors") or {}
            if sel.get("private_ip") and n.get("label"):
                fleet.append(n["label"])
    except Exception as e:
        print(f"  ! coverage: could not load graph.json ({e})")
    # NR APM names (api-router-prod) vs EC2 names (ApiRouter-1-Prod) diverge (known gotcha),
    # so per-node auto-matching is unreliable — a loose match invents false positives, a
    # strict one undercounts. We take the CONSERVATIVE side (letters-only substring): every
    # match it reports is correct, but it undercounts. The authoritative signal is apm_apps.
    norm = lambda s: "".join(c for c in (s or "").lower() if c.isalpha())
    apm_norm = [(a, norm(a)) for a in apm_names if norm(a) and "test" not in a and "sandbox" not in a]
    def match_app(label):
        nl = norm(label)
        for a, an in apm_norm:
            if an and (an in nl or nl in an):
                return a
        return None
    instrumented, uninstrumented = {}, []
    for l in sorted(set(fleet)):
        a = match_app(l)
        if a:
            instrumented[l] = a
        else:
            uninstrumented.append(l)
    return {"apm_apps": sorted(apm_names), "apm_count": len(apm_names),
            "fleet_real_nodes": len(set(fleet)),
            "instrumented_fleet_nodes": instrumented,       # {ec2 label -> apm app}
            "uninstrumented_fleet_nodes": uninstrumented,
            "note": "approximate: NR APM names differ from EC2 names; one APM app maps to several instances"}


def main() -> None:
    print(f"== build_l7 (window: {WINDOW}) ==")

    print("-- Span attribute probe --")
    keyset = _rows("keyset", f"SELECT keyset() FROM Span SINCE {WINDOW} LIMIT 1")

    print("-- nodes --")
    nodes_rows = _rows("nodes", (
        "SELECT count(*) AS 'req', average(duration)*1000 AS 'avg_ms', "
        "percentile(duration, 95)*1000 AS 'p95_ms', "
        "percentage(count(*), WHERE error IS true) AS 'error_pct' "
        f"FROM Transaction FACET appName SINCE {WINDOW} LIMIT MAX"))
    nodes = [{"service": _fval(r, 0), "req": r.get("req"), "avg_ms": r.get("avg_ms"),
              "p95_ms": r.get("p95_ms"), "error_pct": r.get("error_pct")} for r in nodes_rows]

    print("-- datastore edges --")
    ds_rows = _rows("datastore", (
        "SELECT count(*) AS 'calls', average(duration)*1000 AS 'avg_ms' "
        "FROM Span WHERE category = 'datastore' "
        f"FACET appName, db.system, peer.address SINCE {WINDOW} LIMIT MAX"))
    datastore_edges = [{"service": _fval(r, 0), "db_system": _fval(r, 1), "target": _fval(r, 2),
                        "calls": r.get("calls"), "avg_ms": r.get("avg_ms")} for r in ds_rows]

    print("-- external edges (http) --")
    ext_rows = _rows("external", (
        "SELECT count(*) AS 'calls', average(duration)*1000 AS 'avg_ms', "
        "percentage(count(*), WHERE error IS true) AS 'error_pct' "
        "FROM Span WHERE category = 'http' "
        f"FACET appName, server.address SINCE {WINDOW} LIMIT MAX"))
    external_edges = [{"service": _fval(r, 0), "downstream": _fval(r, 1), "calls": r.get("calls"),
                       "avg_ms": r.get("avg_ms"), "error_pct": r.get("error_pct")} for r in ext_rows]

    print("-- messaging edges --")
    msg_edges = messaging_edges(WINDOW)

    print("-- endpoints --")
    ep_rows = _rows("endpoints", (
        "SELECT count(*) AS 'req', percentile(duration, 95)*1000 AS 'p95_ms', "
        "percentage(count(*), WHERE error IS true) AS 'error_pct' "
        f"FROM Transaction FACET appName, name SINCE {WINDOW} LIMIT MAX"))
    endpoints = [{"service": _fval(r, 0), "endpoint": _fval(r, 1), "req": r.get("req"),
                  "p95_ms": r.get("p95_ms"), "error_pct": r.get("error_pct")} for r in ep_rows]

    print("-- service map (NerdGraph relatedEntities) --")
    ents = apm_entities()
    print(f"  apm_entities: {len(ents)}")
    smap = service_map(ents)

    print("-- downstream call URLs --")
    urls = call_urls(WINDOW)

    print("-- coverage --")
    cov = coverage([e["name"] for e in ents])
    print(f"  coverage: {cov['apm_count']} APM apps · fleet {cov['fleet_real_nodes']} real nodes · "
          f"~{len(cov['instrumented_fleet_nodes'])} instrumented / {len(cov['uninstrumented_fleet_nodes'])} not")

    out = {
        "generated_by": "sync.build_l7",
        "window": WINDOW,
        "nodes": nodes,
        "service_map": smap,
        "datastore_edges": datastore_edges,
        "messaging_edges": msg_edges,
        "external_edges": external_edges,
        "call_urls": urls,
        "endpoints": endpoints,
        "coverage": cov,
        "_span_keyset": keyset,
    }
    OUT.write_text(json.dumps(out, indent=2, default=str))
    print(f"\nwrote {OUT}")
    print(f"  nodes={len(nodes)} service_map={len(smap)} datastore={len(datastore_edges)} "
          f"messaging={len(msg_edges)} external={len(external_edges)} call_urls={len(urls)} "
          f"endpoints={len(endpoints)}")


if __name__ == "__main__":
    main()
