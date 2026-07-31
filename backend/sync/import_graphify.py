"""Import a Graphify infra-map HTML export into a live-wired graph.

Graphify gives us the *documented* structure (167 nodes / 305 edges with community
colors and typed relations). This script:
  1. parses the RAW_NODES / RAW_EDGES arrays out of the HTML,
  2. matches instance-labelled nodes to live EC2 instances (by Name tag) and ALB
     nodes to their target groups, attaching selectors the agent can use for LIVE health,
  3. writes app/data/graph.json.

Re-runnable: it's the full-fleet counterpart to sync_topology. Point it at the export:
    PYTHONPATH=. python -m sync.import_graphify "/path/to/graph.html"
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import boto3

REGION = os.getenv("AWS_REGION", "ap-south-1")
OUT = Path(__file__).parent.parent / "app" / "data" / "graph.json"
DEFAULT_HTML = "/Users/rishabhsingh/Desktop/Aws/graph 1 (1).html"

ALB_RE = re.compile(r"^(.*?)\s*\((internal|internet-facing) ALB\)\s*$")


def parse_html(path: str) -> tuple[list[dict], list[dict]]:
    html = Path(path).read_text(encoding="utf-8", errors="replace")
    arrays = {m.group(1): m.group(2)
              for m in re.finditer(r"(\w+)\s*=\s*(\[\{.*?\}\])\s*;", html, re.DOTALL)}
    return json.loads(arrays["RAW_NODES"]), json.loads(arrays["RAW_EDGES"])


def live_instances() -> dict[str, dict]:
    """Map EC2 Name tag -> {instance_id, private_ip, az, state, type}."""
    ec2 = boto3.client("ec2", region_name=REGION)
    out: dict[str, dict] = {}
    for page in ec2.get_paginator("describe_instances").paginate():
        for r in page["Reservations"]:
            for i in r["Instances"]:
                name = next((t["Value"] for t in i.get("Tags", []) if t["Key"] == "Name"), None)
                if not name:
                    continue
                out[name] = {
                    "instance_id": i["InstanceId"],
                    "private_ip": i.get("PrivateIpAddress"),
                    "az": i.get("Placement", {}).get("AvailabilityZone"),
                    "vpc": i.get("VpcId"),
                    "state": i["State"]["Name"],
                    "type": i.get("InstanceType"),
                }
    return out


def live_albs() -> dict[str, dict]:
    """Map ALB name -> {arn, dns, scheme, target_groups:[names]}."""
    elb = boto3.client("elbv2", region_name=REGION)
    lbs = {}
    for page in elb.get_paginator("describe_load_balancers").paginate():
        for lb in page["LoadBalancers"]:
            lbs[lb["LoadBalancerName"]] = {
                "arn": lb["LoadBalancerArn"], "dns": lb.get("DNSName"),
                "scheme": lb.get("Scheme"), "target_groups": [],
            }
    arn_to_name = {v["arn"]: k for k, v in lbs.items()}
    for page in elb.get_paginator("describe_target_groups").paginate():
        for tg in page["TargetGroups"]:
            for lb_arn in tg.get("LoadBalancerArns", []):
                name = arn_to_name.get(lb_arn)
                if name:
                    lbs[name]["target_groups"].append(tg["TargetGroupName"])
    return lbs


def main() -> None:
    html_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_HTML
    nodes, edges = parse_html(html_path)
    print(f"parsed {len(nodes)} nodes / {len(edges)} edges from {html_path}")

    insts, albs = live_instances(), live_albs()
    print(f"live: {len(insts)} EC2 instances, {len(albs)} ALBs")

    matched_inst = matched_alb = 0
    for n in nodes:
        label = n.get("label", "")
        n["kind"] = "concept"
        if label in insts:
            n["kind"] = "instance"
            n["selectors"] = insts[label]
            matched_inst += 1
            continue
        m = ALB_RE.match(label)
        if m and m.group(1) in albs:
            n["kind"] = "alb"
            a = albs[m.group(1)]
            n["selectors"] = {"alb_name": m.group(1), "scheme": a["scheme"],
                              "dns": a["dns"], "target_groups": a["target_groups"]}
            matched_alb += 1
        elif "vpc" in n.get("id", "").lower():
            n["kind"] = "vpc"
        elif n.get("id", "").endswith("_exposure") or "concern" in label.lower() or n.get("community_name") == "":
            n["kind"] = "risk"

    graph = {"region": REGION, "source": Path(html_path).name,
             "counts": {"nodes": len(nodes), "edges": len(edges),
                        "instances_wired": matched_inst, "albs_wired": matched_alb},
             "nodes": nodes, "edges": edges}
    OUT.write_text(json.dumps(graph, indent=2, default=str))
    print(f"wrote {OUT}")
    print(f"wired live selectors -> {matched_inst} instance nodes, {matched_alb} ALB nodes")
    unmatched = [n["label"] for n in nodes if n["kind"] == "concept"][:15]
    print(f"concept/unwired sample: {unmatched}")


if __name__ == "__main__":
    main()
