"""Export the live map data in a clean, design-friendly shape for the Reveal Map.

Reads the wired graph (graph.json) + real VPC-flow-log edges (flows.json) and writes
reveal-map-data.json: a nested hierarchy (platform -> service) with health + size metrics
on every service, plus the real service-to-service flows keyed by human-readable names.

    PYTHONPATH=. python -m data_export.export_for_design      # from backend/ with the venv
(or just: PYTHONPATH=.. python export_for_design.py  from this folder)
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))
from app import graph  # noqa: E402

OUT = Path(__file__).parent / "reveal-map-data.json"


def worst(services: list[dict]) -> str:
    hs = [s["health"] for s in services]
    return "crit" if "crit" in hs else "warn" if "warn" in hs else "ok"


def main() -> None:
    p = graph.packing()
    g = graph.load()
    id2label = {n["id"]: n["label"] for n in g["nodes"]}

    # platforms -> services
    platforms = []
    for plat in p["hierarchy"]["children"]:
        svcs = [{
            "name": s["label"],
            "health": s["health"],           # ok | warn | crit | idle
            "environment": s["env"],         # prod | qa | preprod | dev | sandbox | unlabeled
            "role": s["role"],               # app | database | worker | messaging | observability | infra/edge | other
            "availability_zone": s["az"],
            "instance_type": s["itype"],
            "vcpu": s["vcpu"],
            "traffic_bytes": s["bytes"],     # bytes over the sample window
            "connections": s["connections"],
            "alarms_firing": s["alarms"],
        } for s in plat["children"]]
        platforms.append({"name": plat["label"], "worst_health": worst(svcs),
                          "service_count": len(svcs), "services": svcs})

    # flows keyed by service NAME, merged both directions, with the top port
    ff = Path(__file__).parent.parent / "backend" / "app" / "data" / "flows.json"
    merged: dict[frozenset, dict] = {}
    if ff.exists():
        for e in json.loads(ff.read_text()).get("edges", []):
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

    out = {
        "meta": {
            "source": "live — AWS CloudWatch (health/alarms) + EC2 (instances) + VPC Flow Logs (connections)",
            "region": "ap-south-1", "account": "937341224138",
            "grouping_levels": ["environment", "platform", "role", "service"],
            "health_values": ["ok", "warn", "crit", "idle"],
            "counts": {"platforms": len(platforms),
                       "services": sum(len(p["services"]) for p in platforms),
                       "flows": len(flows)},
            "note": "Nest however the design needs — each service carries environment/platform/role so you can group by any of them. Flows reference services by `name`.",
        },
        "platforms": platforms,
        "flows": flows,
    }
    OUT.write_text(json.dumps(out, indent=2, default=str))
    print(f"wrote {OUT}")
    print(f"platforms={out['meta']['counts']['platforms']} services={out['meta']['counts']['services']} flows={out['meta']['counts']['flows']}")


if __name__ == "__main__":
    main()
