"""
What the dashboard's Operations page shows: dependency graph with evidence, recovery service, node/energy/cost, and the
stored verification results. Read-only: nothing here changes the cluster. Values that are not available say why.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from flexascale.discovery.graph_discovery import DiscoveryConfig, GraphDiscovery
from flexascale.evaluation.energy import GIB, NodeProfile, kepler_energy, nodes_needed, opencost_hourly
from flexascale.safety.lease import ControllerLease

ROOT = Path(__file__).resolve().parents[3]


def graph(lab: Any, app: str, live: Dict[str, Any]) -> Dict[str, Any]:
    """The running operator's graph, or (no operator) one discovered here with the same code."""
    from_operator = (live.get("operator") or {}).get("graph")
    if from_operator:
        return {**from_operator, "by": "operator"}
    policy = lab.policy(app)
    cfg = DiscoveryConfig.from_dict(policy.discovery)
    if app not in lab.graphs:
        lab.graphs[app] = GraphDiscovery(policy.namespace, cfg, lab.kube, lab.metrics.query, manual=policy.topology)
    names = [s["name"] for s in live["services"] if s.get("eligible")]
    return {**lab.graphs[app].refresh(names).to_dict(), "by": "dashboard", "used_for_control": cfg.enabled}


def recovery(lab: Any, app: str, live: Dict[str, Any]) -> Dict[str, Any]:
    policy = lab.policy(app)
    lease = ControllerLease(policy.namespace, f"{policy.name}-recovery", kube=lab.kube).status()
    frozen = [{"service": s["name"], **{k: s["hpa"].get(k) for k in ("name", "min_replicas", "max_replicas")}}
              for s in live["services"] if (s.get("hpa") or {}).get("frozen")]
    owner = live["lease"]
    owned = bool(owner.get("holder")) and not owner.get("expired")
    state = "not_installed" if not lease.exists else "active" if not lease.expired else "down"
    problem = None
    if frozen and not owned:
        problem = "HPAs are frozen and no controller holds the lease" + ("" if state == "active" else "; no recovery service is running")
    elif frozen and state != "active":
        problem = "HPAs are frozen and no recovery service would restore them if the operator died"
    events = [{"ts": e.get("lastTimestamp") or e.get("eventTime"), "reason": e.get("reason"), "object": (e.get("involvedObject") or {}).get("name"),
               "message": e.get("message")} for e in lab.kube.list_items("event", policy.namespace) or []
              if str(e.get("reason", "")).startswith("FlexaScale")]
    return {"state": state, "leader": lease.to_dict(), "frozen": frozen, "controller_lease": owner, "problem": problem,
            "events": sorted(events, key=lambda e: str(e["ts"]), reverse=True)[:30]}


def energy(lab: Any, app: str, live: Dict[str, Any]) -> Dict[str, Any]:
    policy = lab.policy(app)
    node = NodeProfile.from_dict(policy.cost.nodes)
    svcs = [s for s in live["services"] if s.get("eligible")]
    out: Dict[str, Any] = {"kind": "estimate", "configured": policy.cost.nodes is not None, "instance_type": node.instance_type,
                           "nodes_needed": None, "nodes_needed_at_minimum": None, "price_per_hour": node.price_per_hour, "currency": node.currency}
    try:
        pods = lambda count: [(s.get("cpu_request_cores") or 0.0, (s.get("memory_request_bytes") or 0.0) / GIB) for s in svcs for _ in range(count(s))]
        if svcs:
            out["nodes_needed"] = nodes_needed(pods(lambda s: int(s.get("ready_replicas") or 0)), node)
            out["nodes_needed_at_minimum"] = nodes_needed(pods(lambda s: policy.min_replicas), node)
    except ValueError as exc:
        out["error"] = str(exc)
    if out["nodes_needed"] is not None and node.price_per_hour is not None:
        out["estimated_cost_per_hour"] = round(out["nodes_needed"] * node.price_per_hour, 5)
    out["label"] = f"estimate: this application's requests packed on {node.instance_type}; not a bill"
    out["kepler"] = kepler_energy(lab.metrics.query, policy.namespace, "15m")
    out["opencost"] = opencost_hourly(lab.metrics.query)
    return out


def _read(path: str) -> Optional[Dict[str, Any]]:
    try:
        return json.loads((ROOT / path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def evidence() -> Dict[str, Any]:
    """Stored results of the offline verifications, with the environment they ran in."""
    rec, helm, bench = _read("reports/recovery/recovery_verification.json"), _read("reports/helm/lifecycle.json"), _read("reports/v10/test3_summary.json") or _read("reports/v10/test2_summary.json") or _read("reports/v10/test_summary.json")
    out: Dict[str, Any] = {"recovery": None, "helm": None, "benchmark": None}
    if rec:
        out["recovery"] = {k: rec.get(k) for k in ("when", "environment", "timing", "operator_kill_recovery_s", "all_passed")}
        out["recovery"]["results"] = [{k: r.get(k) for k in ("scenario", "passed", "fault_to_recovered_s", "error")} for r in rec["results"]]
    if helm:
        out["helm"] = {k: helm.get(k) for k in ("when", "environment", "not_verified", "all_passed", "checks")}
    if bench:
        out["benchmark"] = {
            "environment": "application twin (simulation), held-out episodes; not a live result", "n_per_suite": bench["n_per_suite"],
            "suites": {su: {c: {"mean": v["mean"], "vs_default": v["minus"].get("hpa_default"), "vs_tuned": v["minus"].get("hpa_tuned/slo")}
                            for c, v in arms.items()} for su, arms in bench["suites"].items()}}
    return out


def operations(lab: Any, app: str) -> Dict[str, Any]:
    live = lab.live(app)
    parts: Dict[str, Any] = {"app": app, "timestamp": time.time(), "evidence": evidence()}
    errors: List[str] = []
    for name, fn in (("graph", graph), ("recovery", recovery), ("energy", energy)):
        try:
            parts[name] = fn(lab, app, live)
        except Exception as exc:  # one unavailable source must not hide the others
            parts[name] = None
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    parts["errors"] = errors
    return parts
