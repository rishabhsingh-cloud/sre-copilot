"""Loads and indexes the stored topology graph.

The graph is stable (structure rarely changes) so it lives in data/topology.json
and is refreshed on a schedule by sync.sync_topology — never per request.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_DATA = Path(__file__).parent / "data" / "topology.json"
_CACHE: dict[str, Any] = {"mtime": None, "data": None}


def load() -> dict[str, Any]:
    """Load topology.json, auto-reloading when the file's mtime changes — so a scheduled
    refresh (sync/sync_topology) is picked up without a restart."""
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


def service(service_id: str) -> dict[str, Any] | None:
    return next((s for s in load()["services"] if s["id"] == service_id), None)


def service_ids() -> list[str]:
    return [s["id"] for s in load()["services"]]


def selectors(service_id: str) -> dict[str, list[str]]:
    """Collect the live-signal selectors (private IPs, target-group names) for a service."""
    svc = service(service_id)
    ips: list[str] = []
    tgs: list[str] = []
    if not svc:
        return {"ips": ips, "target_groups": tgs}
    for node in svc["nodes"]:
        ips.extend(node.get("ips", []))
        tgs.extend(node.get("target_groups", []))
    return {"ips": sorted(set(ips)), "target_groups": sorted(set(tgs))}
