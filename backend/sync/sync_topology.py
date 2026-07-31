"""Refresh the stored topology graph from AWS (read-only).

Run on a schedule (cron / EventBridge). Topology structure changes rarely, so daily
is plenty — this is exactly the "store it, it doesn't change much" part of the design.

This prototype ENRICHES the hand-seeded service grouping with live facts:
  * resolves each service's target-group names -> ARNs and current target counts,
  * resolves each service's private IPs -> live instance ids / AZ / state,
  * validates that selectors still resolve (flags stale ones).

Fully-automatic product grouping (which ALB belongs to which product) is left as a
follow-up — naming is the only signal and it needs a curated map. Everything else
is refreshed automatically.
"""
from __future__ import annotations

import json
from pathlib import Path

from app import aws_signals  # noqa: E402

DATA = Path(__file__).parent.parent / "app" / "data" / "topology.json"


def main() -> None:
    graph = json.loads(DATA.read_text())
    stale: list[str] = []

    for svc in graph["services"]:
        for node in svc["nodes"]:
            if node.get("target_groups"):
                health = aws_signals.target_health(node["target_groups"])
                node["_live_target_groups"] = health
                stale += [f"{svc['id']}:{h['target_group']}" for h in health
                          if h.get("status") == "not_found"]
            if node.get("ips"):
                inst = aws_signals.instance_status_by_ip(node["ips"])
                node["_live_instances"] = inst
                found = {i["private_ip"] for i in inst}
                stale += [f"{svc['id']}:{ip}" for ip in node["ips"] if ip not in found]

    graph["generated_by"] = "sync.sync_topology (enriched)"
    if stale:
        graph["_stale_selectors"] = stale

    DATA.write_text(json.dumps(graph, indent=2))
    print(f"topology refreshed -> {DATA}")
    if stale:
        print(f"WARNING: {len(stale)} stale selectors (no longer resolve): {stale}")


if __name__ == "__main__":
    main()
