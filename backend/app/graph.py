"""Full-fleet graph (imported from Graphify) + live health overlay.

Loads the enriched graph.json and, on demand, annotates each real node with a live
`health` derived from currently-firing CloudWatch alarms and instance state. Kept cheap:
one describe-alarms call colors the whole map (per-target-group health is pulled lazily
by the agent for a focal service, not for every node on every map load).
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import aws_signals

_DATA = Path(__file__).parent / "data" / "graph.json"

_CRIT_HINTS = ("statuscheck", "unhealthy", "5xx", "unreachable", "instance_down", "system")
_WARN_HINTS = ("memory", "disk", "cpu", "latency", "response", "connection", "queue")


_CACHE: dict[str, Any] = {"mtime": None, "data": None}


def load() -> dict[str, Any]:
    """Load graph.json, auto-reloading when the file's mtime changes — so a scheduled
    refresh (sync/build_graph_from_aws + ingest_flows) is picked up without a restart."""
    try:
        m = _DATA.stat().st_mtime
    except OSError:
        m = None
    if _CACHE["data"] is None or m != _CACHE["mtime"]:
        with _DATA.open() as fh:
            _CACHE["data"] = json.load(fh)
        _CACHE["mtime"] = m
    return _CACHE["data"]


def reload() -> dict[str, Any]:
    _CACHE["mtime"] = None
    return load()


def _severity_for(alarm_name: str, metric: str) -> str:
    blob = f"{alarm_name} {metric}".lower()
    if any(h in blob for h in _CRIT_HINTS):
        return "crit"
    if any(h in blob for h in _WARN_HINTS):
        return "warn"
    return "warn"


def health_overlay() -> dict[str, Any]:
    """Return the graph with a live `health` field added to every node."""
    graph = json.loads(json.dumps(load()))  # deep copy so the cache stays clean

    # Map each firing alarm to the private IP in its name -> worst severity per IP.
    ip_sev: dict[str, str] = {}
    try:
        for a in aws_signals.firing_alarms():
            name = a.get("name", "")
            sev = _severity_for(name, a.get("metric", ""))
            for tok in name.replace("_", " ").replace("-", " ").split():
                if tok.count(".") == 3 and tok.replace(".", "").isdigit():
                    if ip_sev.get(tok) != "crit":
                        ip_sev[tok] = sev
    except Exception as e:  # never let a permissions gap break the map
        graph["_health_error"] = str(e)

    firing_total = 0
    for n in graph["nodes"]:
        kind = n.get("kind", "concept")
        sel = n.get("selectors", {})
        if kind == "instance":
            ip, state = sel.get("private_ip"), sel.get("state")
            if state and state != "running":
                n["health"] = "idle"
            elif ip and ip in ip_sev:
                n["health"] = ip_sev[ip]
                firing_total += 1
            else:
                n["health"] = "ok"
        elif kind == "risk":
            n["health"] = "warn"
        else:
            n["health"] = "none"  # concept/alb/vpc: not directly alarmable here

    graph["summary"] = {
        "firing_alarms": len(ip_sev),
        "nodes_unhealthy": firing_total,
    }
    return graph


_FLOWS = Path(__file__).parent / "data" / "flows.json"


def _env(label: str) -> str:
    l = label.lower()
    if "sandbox" in l:
        return "sandbox"
    if "preprod" in l or "prepro" in l or "pre-pro" in l:
        return "preprod"
    if "qa" in l:
        return "qa"
    if "dev" in l and "devops" not in l:
        return "dev"
    if "prod" in l:
        return "prod"
    return "unlabeled"


def _role(label: str) -> str:
    l = label.lower()
    if any(k in l for k in ("mongo", "psql", "postgres", "redis", "clickhouse", "-db", "database", "metabase-db")):
        return "database"
    if any(k in l for k in ("kafka", "rabbitmq", "redpanda", "broker", "debezium", "centrifugo")):
        return "messaging"
    if any(k in l for k in ("elasticsearch", "kibana", "elk", "watchtower", "logging", "audit")):
        return "observability"
    if any(k in l for k in ("worker", "consumer", "executor", "workpool", "scripts", "retrieval")):
        return "worker"
    if any(k in l for k in ("jumpserver", "vpn", "sftp", "gitlab", "ciscorouter", "dnsserver", "router")):
        return "infra/edge"
    if any(k in l for k in ("app", "backend", "api", "server", "frontend", "proxy")):
        return "app"
    return "other"


def _flow_edges(leaf_ids: set[str], inferred: list[dict]) -> tuple[list[dict], bool]:
    """Prefer REAL flows from flows.json; fall back to Graphify's inferred graph edges."""
    if _FLOWS.exists():
        raw = json.loads(_FLOWS.read_text()).get("edges", [])
        # Merge everything between a pair of nodes into ONE line: combine both directions
        # and all ports, sum the traffic. Arrow points the dominant-traffic way.
        merged: dict[frozenset, dict] = {}
        for e in raw:
            s, t = e["source"], e["target"]
            if s not in leaf_ids or t not in leaf_ids:
                continue
            m = merged.setdefault(frozenset((s, t)),
                                  {"conns": 0, "bytes": 0, "dir": {}, "ports": {}})
            m["conns"] += e.get("connections", 0)
            m["bytes"] += e.get("bytes", 0)
            m["dir"][(s, t)] = m["dir"].get((s, t), 0) + e.get("bytes", 0)
            for p in e.get("ports", []):
                pid = f"{p['port']}/{p['proto']}"
                m["ports"][pid] = m["ports"].get(pid, 0) + p.get("bytes", 0)
        mx = max((m["conns"] for m in merged.values()), default=1)
        out = []
        for i, m in enumerate(merged.values()):
            s, t = max(m["dir"].items(), key=lambda x: x[1])[0]  # dominant direction
            # log scale so a few huge talkers don't flatten everything else
            w = 1 + round(6 * math.log(m["conns"] + 1) / math.log(mx + 1)) if mx > 1 else 3
            top = sorted(m["ports"].items(), key=lambda x: x[1], reverse=True)[:3]
            out.append({"data": {
                "id": f"f{i}", "source": s, "target": t,
                "label": f":{top[0][0]}" if top else "", "weight": w,
                "bytes": m["bytes"], "connections": m["conns"],
                "ports": [p for p, _ in top], "real": True,
            }})
        return out, True
    # fallback: inferred relationships between two service leaves
    out = []
    for i, e in enumerate(inferred):
        s, t = e.get("from"), e.get("to")
        if s in leaf_ids and t in leaf_ids:
            out.append({"data": {"id": f"e{i}", "source": s, "target": t,
                                 "label": e.get("label", ""), "real": False}})
    return out, False


def architecture() -> dict[str, Any]:
    """Guardicore-style nested view: Environment -> Platform -> Role -> EC2 service, as
    Cytoscape compound elements with live health on each leaf. Edges are REAL VPC-flow-log
    traffic when flows.json is present, else Graphify's inferred relationships."""
    g = health_overlay()
    nodes: list[dict] = []
    seen: set[str] = set()
    leaf_ids: set[str] = set()

    def compound(cid: str, label: str, parent: str | None, level: str):
        if cid in seen:
            return
        seen.add(cid)
        data = {"id": cid, "label": label, "level": level}
        if parent:
            data["parent"] = parent
        nodes.append({"data": data})

    counts = {"envs": set(), "platforms": set(), "roles": set(), "leaves": 0}
    for n in g["nodes"]:
        if n.get("kind") != "instance":
            continue
        sel = n.get("selectors", {})
        env = _env(n["label"])
        plat = n.get("community_name") or "Other"
        role = _role(n["label"])

        env_id = f"env::{env}"
        plat_id = f"plat::{env}::{plat}"
        role_id = f"role::{env}::{plat}::{role}"
        compound(env_id, env, None, "env")
        compound(plat_id, plat, env_id, "platform")
        compound(role_id, role, plat_id, "role")

        nodes.append({"data": {
            "id": n["id"], "label": n["label"], "parent": role_id, "level": "service",
            "health": n.get("health", "ok"), "kind": "instance", "role": role, "env": env,
            "ip": sel.get("private_ip"), "itype": sel.get("type"),
            "state": sel.get("state"), "az": sel.get("az"),
        }})
        leaf_ids.add(n["id"])
        counts["envs"].add(env_id); counts["platforms"].add(plat_id)
        counts["roles"].add(role_id); counts["leaves"] += 1

    edges, real = _flow_edges(leaf_ids, g["edges"])

    return {
        "elements": {"nodes": nodes, "edges": edges},
        "flows_source": "vpc-flow-logs" if real else "inferred (grant s3:GetObject to enable real flows)",
        "summary": {"environments": len(counts["envs"]), "platforms": len(counts["platforms"]),
                    "roles": len(counts["roles"]), "services": counts["leaves"],
                    "edges": len(edges), **g.get("summary", {})},
    }


def reveal_data() -> dict[str, Any]:
    """Live data in the Reveal Map's schema: {platforms:[{name,worst_health,service_count,
    services:[...]}], flows:[{from,to,connections,bytes,port}]}. Consumed by the friend's
    Reveal Map bundle (window.__resources.topoData)."""
    p = packing()
    id2label = {n["id"]: n["label"] for n in load()["nodes"]}
    # group services by ENVIRONMENT (top-level bubbles), Guardicore-style
    by_env: dict[str, list] = defaultdict(list)
    for plat in p["hierarchy"]["children"]:
        for s in plat["children"]:
            by_env[s["env"] or "unlabeled"].append({
                "name": s["label"], "health": s["health"], "environment": s["env"],
                "platform": plat["label"], "role": s["role"], "availability_zone": s["az"],
                "instance_type": s["itype"], "vcpu": s["vcpu"], "traffic_bytes": s["bytes"],
                "connections": s["connections"], "alarms_firing": s["alarms"]})
    platforms = []
    for env, svcs in sorted(by_env.items()):
        w = ("crit" if any(x["health"] == "crit" for x in svcs)
             else "warn" if any(x["health"] == "warn" for x in svcs) else "ok")
        platforms.append({"name": f"Environment: {env}", "worst_health": w,
                          "service_count": len(svcs), "services": svcs})

    merged: dict[frozenset, dict] = {}
    if _FLOWS.exists():
        for e in json.loads(_FLOWS.read_text()).get("edges", []):
            a, b = id2label.get(e["source"]), id2label.get(e["target"])
            if not a or not b or a == b:
                continue
            m = merged.setdefault(frozenset((a, b)), {"from": a, "to": b, "connections": 0, "bytes": 0, "ports": {}})
            m["connections"] += e.get("connections", 0)
            m["bytes"] += e.get("bytes", 0)
            for pr in e.get("ports", []):
                pid = f"{pr['port']}/{pr['proto']}"
                m["ports"][pid] = m["ports"].get(pid, 0) + pr.get("bytes", 0)
    flows = []
    for m in sorted(merged.values(), key=lambda x: x["bytes"], reverse=True):
        top = sorted(m["ports"].items(), key=lambda x: x[1], reverse=True)
        flows.append({"from": m["from"], "to": m["to"], "connections": m["connections"],
                      "bytes": m["bytes"], "port": top[0][0] if top else None})

    # Internet sources / destinations (external <-> internal, from flow logs). Surfaced as
    # a synthetic "Internet" platform so the flows resolve by name without changing her code.
    inet = json.loads(_FLOWS.read_text()).get("internet", []) if _FLOWS.exists() else []
    if inet:
        def _inet_svc(name):
            return {"name": name, "health": "idle", "environment": "external", "role": "internet",
                    "availability_zone": None, "instance_type": None, "vcpu": 0,
                    "traffic_bytes": 0, "connections": 0, "alarms_firing": 0}
        platforms.append({"name": "Internet", "worst_health": "idle", "service_count": 2,
                          "services": [_inet_svc("Internet sources"), _inet_svc("Internet destinations")]})
        for e in inet:
            if e["direction"] == "in":
                flows.append({"from": "Internet sources", "to": e["asset"], "connections": e["connections"],
                              "bytes": e["bytes"], "port": f"{e['port']}/tcp"})
            else:
                flows.append({"from": e["asset"], "to": "Internet destinations", "connections": e["connections"],
                              "bytes": e["bytes"], "port": f"{e['port']}/tcp"})

    return {"platforms": platforms, "flows": flows}


_VCPU = {"nano": 1, "micro": 1, "small": 1, "medium": 1, "large": 2, "xlarge": 4,
         "2xlarge": 8, "3xlarge": 12, "4xlarge": 16, "6xlarge": 24, "8xlarge": 32,
         "9xlarge": 36, "12xlarge": 48, "16xlarge": 64, "18xlarge": 72, "24xlarge": 96,
         "32xlarge": 128, "48xlarge": 192}


def _vcpu(itype: str | None) -> int:
    if not itype or "." not in itype:
        return 2
    return _VCPU.get(itype.split(".")[-1], 2)


def _firing_ip_counts() -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    try:
        for a in aws_signals.firing_alarms():
            for tok in a.get("name", "").replace("_", " ").replace("-", " ").split():
                if tok.count(".") == 3 and tok.replace(".", "").isdigit():
                    counts[tok] += 1
    except Exception:
        pass
    return counts


def packing() -> dict[str, Any]:
    """Hierarchical data for the circle-packing view: root -> platform -> service,
    each service carrying live health + size metrics (traffic, compute, alarms), plus
    the real service-to-service flows for drawing arrows between collapsed bubbles."""
    g = health_overlay()

    # per-service traffic totals from real flows
    traf: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    flows: list[dict] = []
    leaf_ids: set[str] = set()
    if _FLOWS.exists():
        for e in json.loads(_FLOWS.read_text()).get("edges", []):
            s, t, b, c = e["source"], e["target"], e.get("bytes", 0), e.get("connections", 0)
            traf[s][0] += b; traf[s][1] += c
            traf[t][0] += b; traf[t][1] += c

    ipc = _firing_ip_counts()
    plats: dict[str, list[dict]] = defaultdict(list)
    for n in g["nodes"]:
        if n.get("kind") != "instance":
            continue
        sel = n.get("selectors", {})
        ip = sel.get("private_ip")
        leaf_ids.add(n["id"])
        plats[n.get("community_name") or "Other"].append({
            "id": n["id"], "label": n["label"], "type": "service",
            "health": n.get("health", "ok"), "role": _role(n["label"]), "env": _env(n["label"]),
            "az": sel.get("az"), "ip": ip, "itype": sel.get("type"),
            "vcpu": _vcpu(sel.get("type")),
            "bytes": traf[n["id"]][0], "connections": traf[n["id"]][1],
            "alarms": ipc.get(ip, 0) if ip else 0,
        })

    children = [{"id": f"plat::{p}", "label": p, "type": "platform", "children": svc}
                for p, svc in sorted(plats.items())]
    if _FLOWS.exists():
        for e in json.loads(_FLOWS.read_text()).get("edges", []):
            if e["source"] in leaf_ids and e["target"] in leaf_ids:
                flows.append({"source": e["source"], "target": e["target"],
                              "connections": e.get("connections", 0), "bytes": e.get("bytes", 0)})

    return {
        "hierarchy": {"id": "root", "label": "root", "type": "root", "children": children},
        "flows": flows,
        "flows_source": g.get("_health_error") and "error" or ("vpc-flow-logs" if _FLOWS.exists() else "none"),
        "summary": {"platforms": len(children), "services": len(leaf_ids),
                    "flows": len(flows), **g.get("summary", {})},
    }
