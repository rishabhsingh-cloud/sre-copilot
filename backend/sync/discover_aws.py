"""AWS-native fleet & network discovery (read-only).

Enumerates the ENTIRE account/region topology directly from AWS — no Graphify export,
nothing drifting out of the map. Captures:

  network fabric  — VPCs, subnets (by AZ), internet gateways, NAT gateways, route tables,
                    security groups, network ACLs, VPC endpoints, peering, VPN, TGW attach
  compute         — ALL EC2 instances (+ tags/SG/subnet/AZ/IPs), ENIs, Elastic IPs
  load balancing  — ALB/NLB -> listeners -> rules (host/path) -> target groups -> targets
                    (incl. orphan/unused target groups)
  managed data    — RDS instances, ElastiCache clusters

Writes app/data/aws_inventory.json. Read-only: only Describe*/List* calls, each wrapped so
a missing IAM permission is reported and skipped rather than fatal.

    cd backend && PYTHONPATH=. .venv/bin/python -m sync.discover_aws
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

import boto3
import botocore

REGION = os.getenv("AWS_REGION", "ap-south-1")
OUT = Path(__file__).parent.parent / "app" / "data" / "aws_inventory.json"
_denied: list[str] = []


def safe(label, fn, default):
    try:
        return fn()
    except botocore.exceptions.ClientError as e:
        code = e.response["Error"]["Code"]
        print(f"  ! {label}: {code}")
        _denied.append(f"{label} ({code})")
        return default
    except Exception as e:
        print(f"  ! {label}: {type(e).__name__}: {str(e)[:120]}")
        _denied.append(f"{label} ({type(e).__name__})")
        return default


def pages(client, op, key, **kw):
    out = []
    for page in client.get_paginator(op).paginate(**kw):
        out += page.get(key, [])
    return out


def nametag(r):
    return next((t["Value"] for t in (r.get("Tags") or []) if t["Key"] == "Name"), None)


def main():
    ec2 = boto3.client("ec2", region_name=REGION)
    elb = boto3.client("elbv2", region_name=REGION)
    inv = {"region": REGION}

    print("== network fabric ==")
    inv["vpcs"] = [{"id": v["VpcId"], "cidr": v.get("CidrBlock"), "name": nametag(v), "default": v.get("IsDefault")}
                   for v in safe("vpcs", lambda: pages(ec2, "describe_vpcs", "Vpcs"), [])]
    inv["subnets"] = [{"id": s["SubnetId"], "vpc": s["VpcId"], "az": s.get("AvailabilityZone"),
                       "cidr": s.get("CidrBlock"), "public": s.get("MapPublicIpOnLaunch"), "name": nametag(s)}
                      for s in safe("subnets", lambda: pages(ec2, "describe_subnets", "Subnets"), [])]
    inv["internet_gateways"] = [{"id": g["InternetGatewayId"], "name": nametag(g),
                                 "vpcs": [a.get("VpcId") for a in g.get("Attachments", [])]}
                                for g in safe("igw", lambda: pages(ec2, "describe_internet_gateways", "InternetGateways"), [])]
    inv["nat_gateways"] = [{"id": n["NatGatewayId"], "vpc": n.get("VpcId"), "subnet": n.get("SubnetId"),
                            "state": n.get("State"),
                            "public_ip": next((a.get("PublicIp") for a in n.get("NatGatewayAddresses", [])), None)}
                           for n in safe("nat", lambda: pages(ec2, "describe_nat_gateways", "NatGateways"), [])]

    def rt(r):
        routes = []
        for x in r.get("Routes", []):
            tgt = (x.get("GatewayId") or x.get("NatGatewayId") or x.get("TransitGatewayId")
                   or x.get("VpcPeeringConnectionId") or x.get("NetworkInterfaceId") or x.get("InstanceId"))
            routes.append({"dest": x.get("DestinationCidrBlock") or x.get("DestinationPrefixListId"), "target": tgt})
        return {"id": r["RouteTableId"], "vpc": r["VpcId"], "name": nametag(r), "routes": routes,
                "subnets": [a.get("SubnetId") for a in r.get("Associations", []) if a.get("SubnetId")],
                "main": any(a.get("Main") for a in r.get("Associations", []))}
    inv["route_tables"] = [rt(r) for r in safe("route_tables", lambda: pages(ec2, "describe_route_tables", "RouteTables"), [])]

    def rules(perms):
        out = []
        for p in perms:
            src = [c.get("CidrIp") for c in p.get("IpRanges", [])] + [g.get("GroupId") for g in p.get("UserIdGroupPairs", [])]
            out.append({"proto": p.get("IpProtocol"), "from": p.get("FromPort"), "to": p.get("ToPort"), "src": src})
        return out
    inv["security_groups"] = [{"id": s["GroupId"], "name": s.get("GroupName"), "vpc": s.get("VpcId"),
                               "ingress": rules(s.get("IpPermissions", [])), "egress": rules(s.get("IpPermissionsEgress", []))}
                              for s in safe("sgs", lambda: pages(ec2, "describe_security_groups", "SecurityGroups"), [])]
    inv["network_acls"] = [{"id": a["NetworkAclId"], "vpc": a.get("VpcId"), "default": a.get("IsDefault"),
                            "subnets": [x.get("SubnetId") for x in a.get("Associations", [])],
                            "entries": [{"rule": e.get("RuleNumber"), "proto": e.get("Protocol"), "egress": e.get("Egress"),
                                         "cidr": e.get("CidrBlock"), "action": e.get("RuleAction")} for e in a.get("Entries", [])]}
                           for a in safe("nacls", lambda: pages(ec2, "describe_network_acls", "NetworkAcls"), [])]
    inv["vpc_endpoints"] = [{"id": e["VpcEndpointId"], "vpc": e.get("VpcId"), "service": e.get("ServiceName"), "type": e.get("VpcEndpointType")}
                            for e in safe("endpoints", lambda: pages(ec2, "describe_vpc_endpoints", "VpcEndpoints"), [])]
    inv["vpc_peering"] = [{"id": p["VpcPeeringConnectionId"], "requester": p.get("RequesterVpcInfo", {}).get("VpcId"),
                           "accepter": p.get("AccepterVpcInfo", {}).get("VpcId"), "status": p.get("Status", {}).get("Code")}
                          for p in safe("peering", lambda: pages(ec2, "describe_vpc_peering_connections", "VpcPeeringConnections"), [])]
    inv["vpn_connections"] = [{"id": c["VpnConnectionId"], "state": c.get("State"), "cgw": c.get("CustomerGatewayId"), "vgw": c.get("VpnGatewayId")}
                              for c in safe("vpn", lambda: ec2.describe_vpn_connections().get("VpnConnections", []), [])]
    inv["transit_gateway_attachments"] = [{"id": t.get("TransitGatewayAttachmentId"), "vpc": t.get("ResourceId"),
                                            "tgw": t.get("TransitGatewayId"), "state": t.get("State")}
                                           for t in safe("tgw", lambda: ec2.describe_transit_gateway_attachments().get("TransitGatewayAttachments", []), [])]

    print("== compute ==")
    instances = []
    for r in safe("instances", lambda: pages(ec2, "describe_instances", "Reservations"), []):
        for i in r["Instances"]:
            instances.append({"id": i["InstanceId"], "name": nametag(i), "type": i.get("InstanceType"),
                              "state": i["State"]["Name"], "az": i.get("Placement", {}).get("AvailabilityZone"),
                              "subnet": i.get("SubnetId"), "vpc": i.get("VpcId"),
                              "private_ip": i.get("PrivateIpAddress"), "public_ip": i.get("PublicIpAddress"),
                              "sgs": [g["GroupId"] for g in i.get("SecurityGroups", [])],
                              "tags": {t["Key"]: t["Value"] for t in i.get("Tags", [])}})
    inv["instances"] = instances
    ip_by_id = {i["id"]: i["private_ip"] for i in instances}
    inv["elastic_ips"] = [{"public_ip": a.get("PublicIp"), "instance": a.get("InstanceId"),
                           "eni": a.get("NetworkInterfaceId"), "private_ip": a.get("PrivateIpAddress")}
                          for a in safe("eips", lambda: ec2.describe_addresses().get("Addresses", []), [])]
    inv["network_interfaces"] = [{"id": n["NetworkInterfaceId"], "private_ip": n.get("PrivateIpAddress"),
                                  "subnet": n.get("SubnetId"), "desc": n.get("Description"),
                                  "attached_to": (n.get("Attachment") or {}).get("InstanceId"), "type": n.get("InterfaceType")}
                                 for n in safe("enis", lambda: pages(ec2, "describe_network_interfaces", "NetworkInterfaces"), [])]

    print("== load balancing ==")
    lbs = safe("lbs", lambda: pages(elb, "describe_load_balancers", "LoadBalancers"), [])
    tgs = safe("tgs", lambda: pages(elb, "describe_target_groups", "TargetGroups"), [])
    tg_by_arn = {t["TargetGroupArn"]: t for t in tgs}

    def targets(arn):
        h = safe("tg_health", lambda a=arn: elb.describe_target_health(TargetGroupArn=a).get("TargetHealthDescriptions", []), [])
        return [{"id": d.get("Target", {}).get("Id"), "ip": ip_by_id.get(d.get("Target", {}).get("Id")),
                 "port": d.get("Target", {}).get("Port"), "health": d.get("TargetHealth", {}).get("State")} for d in h]

    load_balancers = []
    for lb in lbs:
        listeners = safe("listeners", lambda a=lb["LoadBalancerArn"]: pages(elb, "describe_listeners", "Listeners", LoadBalancerArn=a), [])
        L = []
        for ls in listeners:
            rls = safe("rules", lambda a=ls["ListenerArn"]: pages(elb, "describe_rules", "Rules", ListenerArn=a), [])
            R = []
            for rl in rls:
                conds = []
                for c in rl.get("Conditions", []):
                    vals = c.get("Values") or (c.get("HostHeaderConfig", {}) or {}).get("Values") or (c.get("PathPatternConfig", {}) or {}).get("Values") or []
                    conds.append({"field": c.get("Field"), "values": vals})
                fwd = set()
                for a2 in rl.get("Actions", []):
                    if a2.get("TargetGroupArn"):
                        fwd.add(a2["TargetGroupArn"])
                    for tg in ((a2.get("ForwardConfig") or {}).get("TargetGroups") or []):
                        if tg.get("TargetGroupArn"):
                            fwd.add(tg["TargetGroupArn"])
                R.append({"priority": rl.get("Priority"), "conditions": conds,
                          "target_groups": [{"name": tg_by_arn.get(a, {}).get("TargetGroupName"), "targets": targets(a)} for a in fwd]})
            L.append({"port": ls.get("Port"), "protocol": ls.get("Protocol"), "rules": R})
        load_balancers.append({"name": lb.get("LoadBalancerName"), "type": lb.get("Type"), "scheme": lb.get("Scheme"),
                               "dns": lb.get("DNSName"), "vpc": lb.get("VpcId"),
                               "azs": [z.get("ZoneName") for z in lb.get("AvailabilityZones", [])],
                               "sgs": lb.get("SecurityGroups", []), "listeners": L})
    inv["load_balancers"] = load_balancers
    inv["target_groups"] = [{"name": t.get("TargetGroupName"), "protocol": t.get("Protocol"), "port": t.get("Port"),
                             "vpc": t.get("VpcId"), "lb_arns": t.get("LoadBalancerArns", []), "targets": targets(t["TargetGroupArn"])}
                            for t in tgs]

    print("== managed data services ==")
    rds = boto3.client("rds", region_name=REGION)
    inv["rds"] = [{"id": d.get("DBInstanceIdentifier"), "engine": d.get("Engine"), "class": d.get("DBInstanceClass"),
                   "az": d.get("AvailabilityZone"), "multi_az": d.get("MultiAZ"),
                   "endpoint": (d.get("Endpoint") or {}).get("Address"), "status": d.get("DBInstanceStatus")}
                  for d in safe("rds", lambda: pages(rds, "describe_db_instances", "DBInstances"), [])]
    eca = boto3.client("elasticache", region_name=REGION)
    inv["elasticache"] = [{"id": c.get("CacheClusterId"), "engine": c.get("Engine"), "node_type": c.get("CacheNodeType"),
                           "status": c.get("CacheClusterStatus"), "nodes": c.get("NumCacheNodes")}
                          for c in safe("elasticache", lambda: pages(eca, "describe_cache_clusters", "CacheClusters"), [])]

    inv["_denied"] = _denied
    OUT.write_text(json.dumps(inv, indent=2, default=str))

    print("\n== inventory summary ==")
    for k in ["vpcs", "subnets", "internet_gateways", "nat_gateways", "route_tables", "security_groups",
              "network_acls", "vpc_endpoints", "vpc_peering", "vpn_connections", "transit_gateway_attachments",
              "instances", "elastic_ips", "network_interfaces", "load_balancers", "target_groups", "rds", "elasticache"]:
        print(f"  {k:26} {len(inv.get(k, []))}")
    run = sum(1 for i in instances if i["state"] == "running")
    print(f"  (instances running: {run})")
    print(f"\nwrote {OUT}")
    if _denied:
        print("DENIED (missing IAM perms — skipped):", _denied)


if __name__ == "__main__":
    main()
