"""Live, READ-ONLY AWS signal fetchers.

Everything here is describe/get/list only. No mutating calls exist in this module
by design — the agent physically cannot change infrastructure through it.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any

import boto3

REGION = os.getenv("AWS_REGION", "ap-south-1")


@lru_cache(maxsize=8)
def _client(svc: str):
    return boto3.client(svc, region_name=REGION)


# ---------- CloudWatch alarms ----------

def _describe_alarms() -> list[dict[str, Any]]:
    cw = _client("cloudwatch")
    out: list[dict[str, Any]] = []
    token = None
    while True:
        kw = {"MaxRecords": 100}
        if token:
            kw["NextToken"] = token
        resp = cw.describe_alarms(**kw)
        out.extend(resp.get("MetricAlarms", []))
        token = resp.get("NextToken")
        if not token:
            break
    return out


def _slim_alarm(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": a.get("AlarmName"),
        "state": a.get("StateValue"),
        "metric": a.get("MetricName"),
        "namespace": a.get("Namespace"),
        "threshold": a.get("Threshold"),
        "reason": a.get("StateReason"),
        "actions": a.get("AlarmActions", []),
        "dimensions": {d["Name"]: d["Value"] for d in a.get("Dimensions", [])},
    }


def firing_alarms() -> list[dict[str, Any]]:
    return [_slim_alarm(a) for a in _describe_alarms() if a.get("StateValue") == "ALARM"]


def alarms_matching(ips: list[str]) -> list[dict[str, Any]]:
    """Alarms whose name or dimensions reference any of the given private IPs.

    Matches this estate's convention of naming host alarms by private IP
    (e.g. '10.200.10.31 commonapi-mongov6-Primary high_memory').
    """
    if not ips:
        return []
    hits = []
    for a in _describe_alarms():
        blob = (a.get("AlarmName", "") + " " + " ".join(
            d.get("Value", "") for d in a.get("Dimensions", []))).lower()
        if any(ip in blob for ip in ips):
            hits.append(_slim_alarm(a))
    return hits


# ---------- ELB target health ----------

@lru_cache(maxsize=1)
def _tg_arns_by_name() -> dict[str, str]:
    elb = _client("elbv2")
    mapping: dict[str, str] = {}
    paginator = elb.get_paginator("describe_target_groups")
    for page in paginator.paginate():
        for tg in page.get("TargetGroups", []):
            mapping[tg["TargetGroupName"]] = tg["TargetGroupArn"]
    return mapping


def target_health(tg_names: list[str]) -> list[dict[str, Any]]:
    elb = _client("elbv2")
    arns = _tg_arns_by_name()
    result = []
    for name in tg_names:
        arn = arns.get(name)
        if not arn:
            result.append({"target_group": name, "status": "not_found"})
            continue
        desc = elb.describe_target_health(TargetGroupArn=arn)
        states = [t["TargetHealth"]["State"] for t in desc.get("TargetHealthDescriptions", [])]
        healthy = sum(1 for s in states if s == "healthy")
        result.append({
            "target_group": name,
            "healthy": healthy,
            "total": len(states),
            "states": states,
        })
    return result


# ---------- EC2 status checks ----------

def instance_status_by_ip(ips: list[str]) -> list[dict[str, Any]]:
    if not ips:
        return []
    ec2 = _client("ec2")
    resp = ec2.describe_instances(
        Filters=[{"Name": "private-ip-address", "Values": ips}])
    out = []
    for r in resp.get("Reservations", []):
        for inst in r.get("Instances", []):
            name = next((t["Value"] for t in inst.get("Tags", []) if t["Key"] == "Name"), "")
            out.append({
                "instance_id": inst["InstanceId"],
                "name": name,
                "private_ip": inst.get("PrivateIpAddress"),
                "state": inst["State"]["Name"],
                "type": inst.get("InstanceType"),
                "az": inst.get("Placement", {}).get("AvailabilityZone"),
            })
    return out


# ---------- CloudWatch metric data ----------

def metric_stat(namespace: str, metric: str, dimensions: dict[str, str],
                stat: str = "Average", minutes: int = 60, period: int = 300) -> dict[str, Any]:
    cw = _client("cloudwatch")
    end = datetime.now(timezone.utc)
    start = end - timedelta(minutes=minutes)
    resp = cw.get_metric_data(
        MetricDataQueries=[{
            "Id": "m1",
            "MetricStat": {
                "Metric": {
                    "Namespace": namespace,
                    "MetricName": metric,
                    "Dimensions": [{"Name": k, "Value": v} for k, v in dimensions.items()],
                },
                "Period": period,
                "Stat": stat,
            },
        }],
        StartTime=start, EndTime=end,
    )
    r = resp["MetricDataResults"][0]
    vals = r.get("Values", [])
    return {
        "namespace": namespace, "metric": metric, "stat": stat,
        "datapoints": len(vals),
        "latest": round(vals[0], 2) if vals else None,
        "max": round(max(vals), 2) if vals else None,
    }
