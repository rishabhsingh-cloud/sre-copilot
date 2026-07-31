"""Ingest real VPC Flow Logs (S3) into an aggregated service-to-service flow graph.

The GST VPC (vpc-42b3ec2b) has flow logs -> s3://miplflowlog in the standard format.
VPC-wide ALL-traffic is far too much to parse per request, so this job samples the most
recent N files, aggregates internal src->dst by node + port, maps IPs to our instances,
and writes app/data/flows.json. Run it on a short interval (e.g. every 5-10 min).

    PYTHONPATH=. python -m sync.ingest_flows [num_files]

Read-only: only s3:ListBucket + s3:GetObject on the flow-log bucket.
"""
from __future__ import annotations

import gzip
import io
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import boto3

REGION = os.getenv("AWS_REGION", "ap-south-1")
BUCKET = os.getenv("FLOWLOG_BUCKET", "miplflowlog")
OUT = Path(__file__).parent.parent / "app" / "data" / "flows.json"
GRAPH = Path(__file__).parent.parent / "app" / "data" / "graph.json"

PROTO = {"1": "icmp", "6": "tcp", "17": "udp"}


def _is_private(ip: str) -> bool:
    if ip.startswith("10.") or ip.startswith("192.168."):
        return True
    if ip.startswith("172."):
        try:
            return 16 <= int(ip.split(".")[1]) <= 31
        except (IndexError, ValueError):
            return False
    return False


def ip_to_node() -> dict[str, dict]:
    g = json.loads(GRAPH.read_text())
    out = {}
    for n in g["nodes"]:
        ip = n.get("selectors", {}).get("private_ip")
        if ip:
            out[ip] = {"id": n["id"], "label": n["label"], "platform": n.get("community_name")}
    return out


def latest_day_prefix(s3, account: str) -> str:
    base = f"AWSLogs/{account}/vpcflowlogs/{REGION}/"

    def last_child(prefix: str) -> str:
        r = s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix, Delimiter="/")
        cps = [c["Prefix"] for c in r.get("CommonPrefixes", [])]
        return max(cps)

    y = last_child(base)
    m = last_child(y)
    d = last_child(m)
    return d


def recent_keys(s3, prefix: str, n: int) -> list[str]:
    keys: list[str] = []
    token = None
    while True:
        kw = {"Bucket": BUCKET, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        r = s3.list_objects_v2(**kw)
        keys += [o["Key"] for o in r.get("Contents", [])]
        token = r.get("NextContinuationToken")
        if not token:
            break
    return sorted(keys)[-n:]


def main() -> None:
    n_files = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    ip2n = ip_to_node()
    s3 = boto3.client("s3", region_name=REGION)
    account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]

    day = latest_day_prefix(s3, account)
    keys = recent_keys(s3, day, n_files)
    print(f"sampling {len(keys)} files from s3://{BUCKET}/{day}")

    # Aggregate to NODE PAIRS (src_node -> dst_node). The service is the lower port,
    # so we keep only client->server records (dstport <= srcport) to kill ephemeral
    # return-path noise, and track a per-service-port breakdown.
    pair: dict[tuple, dict] = defaultdict(
        lambda: {"bytes": 0, "packets": 0, "conns": 0, "ports": defaultdict(lambda: [0, 0])})
    inet_in: dict[str, dict] = defaultdict(lambda: {"conns": 0, "bytes": 0, "ports": {}})
    inet_out: dict[str, dict] = defaultdict(lambda: {"conns": 0, "bytes": 0, "ports": {}})
    rejects = accepts = lines = 0
    cols: dict[str, int] = {}

    for key in keys:
        body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        with gzip.open(io.BytesIO(body), "rt") as fh:
            for line in fh:
                p = line.split()
                if not p:
                    continue
                if p[0] == "version":
                    cols = {name: i for i, name in enumerate(p)}
                    continue
                lines += 1
                try:
                    src = p[cols.get("srcaddr", 3)]
                    dst = p[cols.get("dstaddr", 4)]
                    sport = int(p[cols.get("srcport", 5)])
                    dport = int(p[cols.get("dstport", 6)])
                    proto = p[cols.get("protocol", 7)]
                    pkts = int(p[cols.get("packets", 8)])
                    byts = int(p[cols.get("bytes", 9)])
                    action = p[cols.get("action", 12)]
                except (IndexError, ValueError):
                    continue
                if action == "REJECT":
                    rejects += 1
                    continue
                accepts += 1
                if dport > sport:
                    continue  # return path (server->client); the mirror record carries it
                sn, dn = ip2n.get(src), ip2n.get(dst)
                if sn and dn and sn["id"] != dn["id"]:
                    # internal service-to-service
                    v = pair[(sn["id"], dn["id"])]
                    v["bytes"] += byts; v["packets"] += pkts; v["conns"] += 1
                    pp = v["ports"][(dport, PROTO.get(proto, proto))]
                    pp[0] += byts; pp[1] += 1
                elif dn and not sn and not _is_private(src):
                    # ingress: internet -> our asset (dst service port)
                    a = inet_in[dn["label"]]; a["conns"] += 1; a["bytes"] += byts
                    a["ports"][dport] = a["ports"].get(dport, 0) + byts
                elif sn and not dn and not _is_private(dst):
                    # egress: our asset -> internet (remote service port)
                    a = inet_out[sn["label"]]; a["conns"] += 1; a["bytes"] += byts
                    a["ports"][dport] = a["ports"].get(dport, 0) + byts

    edges = []
    for (s, d), v in pair.items():
        top = sorted(v["ports"].items(), key=lambda x: x[1][0], reverse=True)[:3]
        edges.append({
            "source": s, "target": d, "bytes": v["bytes"], "packets": v["packets"],
            "connections": v["conns"],
            "ports": [{"port": port, "proto": proto, "bytes": b, "connections": c}
                      for (port, proto), (b, c) in top],
        })
    edges.sort(key=lambda e: e["bytes"], reverse=True)
    edges = edges[:500]  # cap for a readable map (sorted by volume)

    def inet_list(agg: dict, direction: str) -> list[dict]:
        out = []
        for label, a in agg.items():
            top = max(a["ports"].items(), key=lambda x: x[1])[0] if a["ports"] else 0
            out.append({"asset": label, "direction": direction, "port": int(top),
                        "connections": a["conns"], "bytes": a["bytes"]})
        return sorted(out, key=lambda x: x["connections"], reverse=True)

    internet = inet_list(inet_in, "in") + inet_list(inet_out, "out")

    OUT.write_text(json.dumps({
        "bucket": BUCKET, "sampled_files": len(keys), "lines_parsed": lines,
        "accepts": accepts, "rejects": rejects, "edge_count": len(edges), "edges": edges,
        "internet_count": len(internet), "internet": internet,
    }, indent=2))
    print(f"internet edges: {len(internet)} ({len(inet_in)} ingress assets, {len(inet_out)} egress assets)")
    print(f"parsed {lines:,} records ({accepts:,} internal accepts) -> "
          f"{len(pair)} node-pair edges (showing top {len(edges)})")
    print(f"wrote {OUT}")
    print("top service-to-service flows:")
    for e in edges[:12]:
        sl = ip2n_label(ip2n, e["source"]); dl = ip2n_label(ip2n, e["target"])
        port = e["ports"][0] if e["ports"] else {}
        print(f"  {sl} -> {dl}  :{port.get('port')}/{port.get('proto')}  "
              f"{e['connections']} conns, {e['bytes']:,} bytes")


def ip2n_label(ip2n: dict, node_id: str) -> str:
    for v in ip2n.values():
        if v["id"] == node_id:
            return v["label"]
    return node_id


if __name__ == "__main__":
    main()
