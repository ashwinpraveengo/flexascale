"""
Node-hours, node cost and energy: *estimates* from replica requests and CPU use.

Three kinds of number, never mixed (``kind`` in every result):

* ``estimate``    computed here from configured prices and a power model. Not a bill and not a measurement.
* ``measured``    CPU-package energy reported by Kepler from hardware meters (virtual machines usually expose none).
* ``allocated``   cost allocated by OpenCost from node prices. Still not an invoice.

Replica-hours only save money when a node goes away. ``nodes_needed`` packs pods onto nodes by CPU *and* memory requests
(first-fit decreasing) and takes the maximum with the node group's minimum, so a saving that frees no node shows as zero.

Power: ``P = nodes x vCPU x (min + (max - min) x utilisation) x PUE + memory``. The defaults are the average AWS
coefficients published by the Cloud Carbon Footprint project (0.74 W and 3.5 W per vCPU, 0.000392 kWh per GB-hour, PUE 1.135);
they are configurable, and errors of tens of percent are to be expected.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

GIB = 1024.0 ** 3


@dataclass
class NodeProfile:
    """``cost.nodes`` settings. Prices are assumptions entered by the user; check them for your region."""

    instance_type: str = "t3.large"
    vcpu: float = 2.0
    memory_gib: float = 8.0
    reserved_vcpu: float = 0.2
    """Not schedulable: kubelet, system and DaemonSets."""
    reserved_memory_gib: float = 1.2
    max_pods: int = 35
    min_nodes: int = 1
    price_per_hour: Optional[float] = None
    currency: str = "USD"
    watts_min_per_vcpu: float = 0.74
    watts_max_per_vcpu: float = 3.5
    kwh_per_gib_hour: float = 0.000392
    pue: float = 1.135
    grams_co2_per_kwh: Optional[float] = None

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "NodeProfile":
        data = dict(data or {})
        unknown = sorted(set(data) - {f.name for f in fields(cls)})
        if unknown:
            raise ValueError(f"Unknown node profile keys: {unknown}")
        return cls(**data)

    def validate(self) -> List[str]:
        e = []
        if self.vcpu <= self.reserved_vcpu or self.memory_gib <= self.reserved_memory_gib:
            e.append("nodes: reserved resources must be smaller than the node")
        if not 0 <= self.watts_min_per_vcpu <= self.watts_max_per_vcpu or self.pue < 1 or self.kwh_per_gib_hour < 0:
            e.append("nodes: need 0 <= watts_min <= watts_max, pue >= 1, kwh_per_gib_hour >= 0")
        if self.min_nodes < 0 or self.max_pods < 1 or (self.price_per_hour is not None and self.price_per_hour < 0):
            e.append("nodes: min_nodes, max_pods and price_per_hour must not be negative")
        return e


def nodes_needed(pods: Iterable[Tuple[float, float]], node: NodeProfile) -> int:
    """Nodes for ``pods`` = (CPU request in cores, memory request in GiB), first-fit decreasing."""
    cpu_cap, mem_cap = node.vcpu - node.reserved_vcpu, node.memory_gib - node.reserved_memory_gib
    free: List[List[float]] = []
    for cpu, mem in sorted(pods, key=lambda p: -max(p[0] / cpu_cap, p[1] / mem_cap)):
        if cpu > cpu_cap or mem > mem_cap:
            raise ValueError(f"a pod requesting {cpu} vCPU and {mem:.2f} GiB does not fit on a {node.instance_type}")
        for f in free:
            if f[0] >= cpu - 1e-9 and f[1] >= mem - 1e-9 and f[2] >= 1:
                f[0], f[1], f[2] = f[0] - cpu, f[1] - mem, f[2] - 1
                break
        else:
            free.append([cpu_cap - cpu, mem_cap - mem, node.max_pods - 1])
    return max(node.min_nodes, len(free))


def summarize_energy(samples: Sequence[Dict[str, Any]], node: Optional[NodeProfile] = None) -> Dict[str, Any]:
    """Same samples as ``cost.summarize_resources``. CPU energy is ``None`` when CPU use was not measured throughout."""
    node = node or NodeProfile()
    rows = sorted(samples, key=lambda s: s["t"])
    node_h = kwh = used = 0.0
    peak, cpu_known = 0, True
    for cur, nxt in zip(rows, rows[1:]):
        h = max(0.0, nxt["t"] - cur["t"]) / 3600.0
        svcs = cur["services"].values()
        pods = [(float(s.get("cpu_request_cores") or 0.0), float(s.get("memory_request_bytes") or 0.0) / GIB)
                for s in svcs for _ in range(int(s.get("ready") or 0))]
        n = nodes_needed(pods, node)
        peak = max(peak, n)
        node_h += n * h
        if any(s.get("cpu_cores") is None for s in svcs):
            cpu_known = False
            continue
        cores = sum(float(s["cpu_cores"]) for s in svcs)
        used += cores * h
        util = min(1.0, cores / max(1e-9, n * node.vcpu))
        watts = n * node.vcpu * (node.watts_min_per_vcpu + (node.watts_max_per_vcpu - node.watts_min_per_vcpu) * util)
        kwh += h * node.pue * (watts / 1000.0 + n * node.memory_gib * node.kwh_per_gib_hour)
    known = cpu_known and len(rows) > 1
    return {
        "kind": "estimate", "instance_type": node.instance_type, "node_hours": round(node_h, 6), "peak_nodes": peak,
        "estimated_node_cost": None if node.price_per_hour is None else round(node_h * node.price_per_hour, 6),
        "currency": node.currency if node.price_per_hour is not None else None,
        "estimated_energy_kwh": round(kwh, 6) if known else None,
        "estimated_co2_g": round(kwh * node.grams_co2_per_kwh, 3) if known and node.grams_co2_per_kwh is not None else None,
        "label": f"estimate: pods packed on {node.instance_type} by requests; linear power model "
                 f"{node.watts_min_per_vcpu}-{node.watts_max_per_vcpu} W/vCPU, PUE {node.pue}. Not a measurement, not a bill.",
        "assumptions": asdict(node),
    }


def kepler_energy(query: Callable[[str], Optional[List[Dict[str, Any]]]], namespace: str, window: str) -> Dict[str, Any]:
    """Energy Kepler attributes to a namespace over ``window`` (e.g. '15m'), or why there is none."""
    # Kepler >= 0.10, then earlier versions. RAPL zones overlap (package contains core), so exactly one is read.
    for metric, sel in (("kepler_pod_cpu_joules_total", f'pod_namespace="{namespace}",zone="package"'),
                        ("kepler_container_package_joules_total", f'container_namespace="{namespace}"')):
        rows = query(f"sum(increase({metric}{{{sel}}}[{window}]))")
        if rows is None:
            return {"kind": "measured", "available": False, "reason": "Prometheus query failed"}
        if rows:
            j = float(rows[0]["value"][1])
            return {"kind": "measured", "available": True, "scope": "CPU package only", "joules": round(j, 2), "kwh": round(j / 3.6e6, 9), "metric": metric}
    return {"kind": "measured", "available": False, "reason": "no Kepler metrics in Prometheus (needs Linux nodes that expose RAPL; ordinary cloud VMs do not)"}


def opencost_hourly(query: Callable[[str], Optional[List[Dict[str, Any]]]]) -> Dict[str, Any]:
    """Sum of the node prices OpenCost uses."""
    rows = query("sum(node_total_hourly_cost)")
    if not rows:
        return {"kind": "allocated", "available": False, "reason": "no OpenCost metrics in Prometheus" if rows == [] else "Prometheus query failed"}
    return {"kind": "allocated", "available": True, "nodes_cost_per_hour": round(float(rows[0]["value"][1]), 6),
            "label": "node prices known to OpenCost; allocation, not an invoice"}
