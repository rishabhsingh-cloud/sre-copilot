"""Rebuild graph.json from the AWS inventory (sync/discover_aws) — the COMPLETE fleet.

Replaces the Graphify-HTML dependency: every EC2 instance in aws_inventory.json becomes a
graph node (id = instance id, label = Name tag, selectors = ip/state/type/az/vpc,
community_name = derived platform bubble). This makes the Network (Reveal) map cover ALL
instances, not the ~90 a stale Jul-16 export happened to include.

Run ingest_flows AFTER this so the real VPC flow-log edges re-map onto the new node ids:

    cd backend && PYTHONPATH=. .venv/bin/python -m sync.build_graph_from_aws
    then:         PYTHONPATH=. .venv/bin/python -m sync.ingest_flows 12

Node schema matches what app/graph.py expects (kind='instance', community_name, selectors);
env/role/vcpu are derived from the label there, so we don't store them.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

INV = Path(__file__).parent.parent / "app" / "data" / "aws_inventory.json"
OUT = Path(__file__).parent.parent / "app" / "data" / "graph.json"


def platform(name: str) -> str:
    l = (name or "").lower()
    def has(*ks):
        return any(k in l for k in ks)
    # service platforms first (so GST-MongoDB -> GST platform, not generic Databases)
    if has("gst"):
        return "GST platform"
    if has("vanilla"):
        return "Vanilla platform"
    if has("arap"):
        return "ARAP platform"
    if has("edoc", "dsc"):
        return "EDOC platform"
    if has("commonapi"):
        return "CommonAPI platform"
    if has("autotax"):
        return "AutoTax platform"
    if has("notice"):
        return "Notice platform"
    if has("apirouter", "api-router", "proroute"):
        return "Routing platform"
    if has("prefect", "dataretrieval", "reco", "scripts", "import"):
        return "Data platform"
    if has("elasticsearch", "kibana", "elk", "watchtower", "logging", "audit", "clickhouse", "metabase"):
        return "Observability"
    if has("redpanda", "kafka", "rabbitmq", "debezium", "centrifugo", "redis"):
        return "Messaging / cache"
    if has("jumpserver", "vpn", "sftp", "gitlab", "ciscorouter", "dnsserver", "cososys", "dlp", "nginx", "ga-replacement"):
        return "Infra / DevOps"
    if has("blog", "website", "marketing", "frontend"):
        return "Web & Marketing"
    if has("mongo", "psql", "postgres", "database"):
        return "Databases"
    return "Misc / QA"


def main() -> None:
    inv = json.loads(INV.read_text())
    nodes = []
    for i in inv.get("instances", []):
        nodes.append({
            "id": i["id"],
            "label": i.get("name") or i["id"],
            "kind": "instance",
            "community_name": platform(i.get("name")),
            "selectors": {"private_ip": i.get("private_ip"), "state": i.get("state"),
                          "type": i.get("type"), "az": i.get("az"), "vpc": i.get("vpc"),
                          "instance_id": i["id"]},
        })
    graph = {"generated_by": "sync.build_graph_from_aws", "region": inv.get("region"),
             "nodes": nodes, "edges": []}
    OUT.write_text(json.dumps(graph, indent=2))
    print(f"wrote {OUT}: {len(nodes)} instance nodes")
    print("platforms:", dict(sorted(Counter(n["community_name"] for n in nodes).items(), key=lambda x: -x[1])))
    print("\nNEXT: PYTHONPATH=. python -m sync.ingest_flows 12   (re-map real flows onto these node ids)")


if __name__ == "__main__":
    main()
