"""Export our live data in the Reveal Map's EXACT node/edge contract.

Her model:
  nodes: { id, parent, type, name, badge, meta }   type = root|env|app|role|asset
  edges: [{ s, d, port, flows }]                    asset->asset; roll up via parent

Hierarchy we emit: root -> env -> app(platform) -> role -> asset(EC2 instance).
Asset id = instance name (unique); edges reference those names.

    PYTHONPATH=../backend python export_reveal_nodes.py
Produces reveal-map-nodes.json (drop-in for her `data()` + `E`).
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))
from app import graph  # noqa: E402

OUT = Path(__file__).parent / "reveal-map-nodes.json"
slug = lambda s: re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def main() -> None:
    p = graph.packing()
    g = graph.load()
    id2label = {n["id"]: n["label"] for n in g["nodes"]}

    nodes: list[dict] = []
    seen: set[str] = set()
    asset_count: dict[str, int] = defaultdict(int)

    def add(nid, parent, type_, name, meta=None):
        if nid in seen:
            return
        seen.add(nid)
        nodes.append({"id": nid, "parent": parent, "type": type_, "name": name,
                      "badge": 0, "meta": meta})

    add("root", None, "root", "")
    # first pass: create hierarchy, tally asset counts up the chain
    for plat in p["hierarchy"]["children"]:
        for s in plat["children"]:
            env, role = s["env"], s["role"]
            env_id = f"env-{slug(env)}"
            app_id = f"app-{slug(env)}-{slug(plat['label'])}"
            role_id = f"role-{slug(env)}-{slug(plat['label'])}-{slug(role)}"
            add(env_id, "root", "env", f"Environment: {env}")
            add(app_id, env_id, "app", f"App: {plat['label']}")
            add(role_id, app_id, "role", f"Role: {role}")
            add(s["label"], role_id, "asset", s["label"], {
                "ips": s.get("ip") or "—",
                "host": s.get("itype") or "—",
                "os": "—",
                "agent": f"health: {s['health']}",
                # extra fields her panel/design can use:
                "health": s["health"], "az": s.get("az"), "vcpu": s.get("vcpu"),
                "connections": s.get("connections"), "alarms_firing": s.get("alarms"),
            })
            for anc in (env_id, app_id, role_id):
                asset_count[anc] += 1

    for n in nodes:
        if n["id"] in asset_count:
            n["badge"] = asset_count[n["id"]]

    # edges: real flows, asset->asset, merged per pair (dominant direction), numeric port
    merged: dict[frozenset, dict] = {}
    ff = Path(__file__).parent.parent / "backend" / "app" / "data" / "flows.json"
    if ff.exists():
        for e in json.loads(ff.read_text()).get("edges", []):
            a, b = id2label.get(e["source"]), id2label.get(e["target"])
            if not a or not b or a == b:
                continue
            m = merged.setdefault(frozenset((a, b)), {"dir": {}, "flows": 0, "ports": {}})
            m["dir"][(a, b)] = m["dir"].get((a, b), 0) + e.get("bytes", 0)
            m["flows"] += e.get("connections", 0)
            for pr in e.get("ports", []):
                m["ports"][pr["port"]] = m["ports"].get(pr["port"], 0) + pr.get("bytes", 0)
    edges = []
    for m in merged.values():
        s, d = max(m["dir"].items(), key=lambda x: x[1])[0]
        port = max(m["ports"].items(), key=lambda x: x[1])[0] if m["ports"] else 0
        edges.append({"s": s, "d": d, "port": int(port), "flows": m["flows"]})
    edges.sort(key=lambda e: e["flows"], reverse=True)

    # Internet sources / destinations (external <-> internal traffic from flow logs)
    inet = json.loads(ff.read_text()).get("internet", []) if ff.exists() else []
    ingress = egress = 0
    if inet:
        add("inet-src", "root", "inet", "Internet sources")
        add("inet-dst", "root", "inet", "Internet destinations")
        for e in inet:
            if e["asset"] not in seen:
                continue
            if e["direction"] == "in":
                edges.append({"s": "inet-src", "d": e["asset"], "port": e["port"], "flows": e["connections"]})
                ingress += 1
            else:
                edges.append({"s": e["asset"], "d": "inet-dst", "port": e["port"], "flows": e["connections"]})
                egress += 1
        for n in nodes:
            if n["id"] == "inet-src":
                n["badge"] = ingress
            elif n["id"] == "inet-dst":
                n["badge"] = egress

    out = {"nodes": nodes, "edges": edges,
           "_meta": {"region": "ap-south-1", "assets": sum(asset_count[k] for k in asset_count if k.startswith("env-")),
                     "node_count": len(nodes), "edge_count": len(edges),
                     "internet": {"ingress_edges": ingress, "egress_edges": egress},
                     "note": "Drop-in for the Reveal Map. Load nodes with add(n.id,n.parent,n.type,n.name,n.badge,n.meta); set E = edges. Includes inet-src/inet-dst nodes + external ingress/egress edges from VPC flow logs."}}
    OUT.write_text(json.dumps(out, indent=2, default=str))
    print(f"wrote {OUT}")
    print(f"nodes={len(nodes)} edges={len(edges)}")
    print("sample env/app:", [n["name"] for n in nodes if n["type"] in ("env", "app")][:6])
    print("sample edge:", edges[0] if edges else None)


if __name__ == "__main__":
    main()
