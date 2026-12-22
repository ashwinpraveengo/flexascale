"""
Dynamic dependency graph: which service calls which, from evidence only.

Evidence, strongest first:

* ``manual``    the user's overrides (``discovery.add`` / ``topology``; ``discovery.remove`` deletes an edge).
* ``observed``  a telemetry source saw requests on the edge within the window. Sources: Istio and Linkerd workload
                metrics, OpenTelemetry service graphs (``traces_service_graph_request_total``, written by the collector's
                servicegraph connector or Tempo), OpenTelemetry HTTP client metrics, and user-supplied queries.
* ``stale``     observed before, quiet now; kept for ``edge_ttl_seconds`` (traffic pauses), then dropped.
* ``declared``  the caller's own container has an environment variable or argument that is a URL/host:port of the callee's
                Kubernetes Service. It may call it; nobody has seen it do so yet.

Nothing is inferred from service names or from correlated request rates. References that arrive through a shared
ConfigMap (``envFrom``) are deliberately not evidence: in the shop every service mounts the URLs of all sixteen.
A service without any evidence is reported in ``unknown``, which is not the same as "has no dependencies".
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from flexascale.metrics.workload_metrics import deployment_of

Edge = Tuple[str, str]
Query = Callable[[str], Optional[List[Dict[str, Any]]]]

BUILTIN_SOURCES: Dict[str, Tuple[str, str, str]] = {
    # name: (PromQL template, caller label, callee label); "pod" as caller label = resolve the pod to its Deployment
    "istio": ('sum by (source_workload, destination_workload) (rate(istio_requests_total{{reporter="source",'
              'source_workload_namespace="{ns}",destination_workload_namespace="{ns}"}}[{w}]))', "source_workload", "destination_workload"),
    "linkerd": ('sum by (deployment, dst_deployment) (rate(response_total{{direction="outbound",namespace="{ns}"}}[{w}]))',
                "deployment", "dst_deployment"),
    "otel_traces": ('sum by (client, server) (rate(traces_service_graph_request_total[{w}]))', "client", "server"),
    "otel_http_client": ('sum by (pod, server_address) (rate(http_client_request_duration_seconds_count{{namespace="{ns}"}}[{w}]))',
                         "pod", "server_address"),
}
_HOST = re.compile(r"(?:^|[/@\s,;=])([a-z0-9](?:[-a-z0-9]*[a-z0-9])?)((?:\.[-a-z0-9]+)*)(?::(\d{2,5}))?(?=[/\s,;?]|$)")


@dataclass
class DiscoveryConfig:
    """``discovery:`` in the application policy."""

    enabled: bool = False
    sources: List[str] = field(default_factory=lambda: list(BUILTIN_SOURCES))
    edge_metrics: List[Dict[str, str]] = field(default_factory=list)
    """Extra sources: ``{name, query, caller, callee}``; ``{ns}`` and ``{w}`` are filled in. ``caller_value`` fixes the caller."""
    declared: bool = True
    window: str = "5m"
    refresh_seconds: float = 30.0
    edge_ttl_seconds: float = 900.0
    min_rate: float = 0.001
    add: List[List[str]] = field(default_factory=list)
    remove: List[List[str]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "DiscoveryConfig":
        data = dict(data or {})
        unknown = sorted(set(data) - set(cls.__dataclass_fields__))
        if unknown:
            raise ValueError(f"Unknown discovery keys: {unknown}")
        return cls(**data)

    def validate(self) -> List[str]:
        errors = [f"discovery.sources: unknown source '{s}'" for s in self.sources if s not in BUILTIN_SOURCES]
        for e in self.edge_metrics:
            if not e.get("query") or not e.get("callee") or not (e.get("caller") or e.get("caller_value")):
                errors.append("discovery.edge_metrics entries need query, callee and caller (or caller_value)")
        for key in ("add", "remove"):
            errors += [f"discovery.{key} edge {e} must be [caller, callee]" for e in getattr(self, key) if len(e) != 2]
        if self.refresh_seconds <= 0 or self.edge_ttl_seconds < self.refresh_seconds:
            errors.append("discovery: need 0 < refresh_seconds <= edge_ttl_seconds")
        return errors


@dataclass
class EdgeInfo:
    state: str
    sources: List[str]
    rate: Optional[float] = None
    first_seen: Optional[float] = None
    last_seen: Optional[float] = None


@dataclass
class GraphSnapshot:
    services: List[str]
    edges: Dict[Edge, EdgeInfo]
    datastores: Dict[str, List[str]]
    """service -> workloads it uses that FlexaScale never scales (databases, brokers), when there is evidence for it"""
    unknown: List[str]
    external: List[str]
    sources: Dict[str, str]
    version: str
    at: float

    def pairs(self) -> List[Edge]:
        return sorted(self.edges)

    def to_dict(self) -> Dict[str, Any]:
        return {"services": self.services, "version": self.version, "at": self.at, "unknown": self.unknown,
                "external": self.external, "sources": self.sources, "datastores": self.datastores,
                "edges": [{"caller": u, "callee": v, "state": e.state, "sources": e.sources,
                           "rate": None if e.rate is None else round(e.rate, 4), "last_seen": e.last_seen}
                          for (u, v), e in sorted(self.edges.items())]}


class GraphDiscovery:
    def __init__(self, namespace: str, config: DiscoveryConfig, kube: Any, query: Query,
                 manual: Sequence[Edge] = (), clock: Callable[[], float] = time.time) -> None:
        self.ns, self.cfg, self.kube, self.query, self.clock = namespace, config, kube, query, clock
        self.manual = {tuple(e) for e in manual} | {tuple(e) for e in config.add}
        self.removed = {tuple(e) for e in config.remove}
        self._seen: Dict[Edge, EdgeInfo] = {}
        self._last: Optional[GraphSnapshot] = None
        self._next = 0.0
        self.events: List[Dict[str, Any]] = []

    # -- Kubernetes ------------------------------------------------------

    def _objects(self) -> Tuple[Optional[List[Dict[str, Any]]], List[Dict[str, Any]]]:
        return self.kube.list_items("deployments", self.ns), self.kube.list_items("services", self.ns) or []

    @staticmethod
    def _aliases(deps: List[Dict[str, Any]], svcs: List[Dict[str, Any]]) -> Dict[str, str]:
        """Kubernetes Service name -> Deployment, through the Service's pod selector (never by similar names)."""
        out: Dict[str, str] = {}
        for s in svcs:
            sel = (s.get("spec", {}) or {}).get("selector") or {}
            hits = [d["metadata"]["name"] for d in deps if sel and sel.items() <= (
                ((d["spec"].get("template", {}).get("metadata") or {}).get("labels")) or {}).items()]
            if len(hits) == 1:
                out[s["metadata"]["name"]] = hits[0]
        for d in deps:
            out[d["metadata"]["name"]] = d["metadata"]["name"]
        return out

    def _resolve(self, name: Optional[str], alias: Dict[str, str]) -> Optional[str]:
        if not name:
            return None
        host = name.split("/")[-1].split(":")[0]
        parts = host.split(".")
        if len(parts) > 1 and parts[1] != self.ns:
            return None  # another namespace, or an external host
        return alias.get(parts[0])

    def _declared(self, deps: List[Dict[str, Any]], svcs: List[Dict[str, Any]], alias: Dict[str, str]) -> Set[Edge]:
        ports = {s["metadata"]["name"]: {str(p.get("port")) for p in s["spec"].get("ports") or []} for s in svcs}
        out: Set[Edge] = set()
        for d in deps:
            me = d["metadata"]["name"]
            for c in d["spec"].get("template", {}).get("spec", {}).get("containers") or []:
                values = [e.get("value") or "" for e in c.get("env") or []] + list(c.get("args") or []) + list(c.get("command") or [])
                for v in values:
                    for m in _HOST.finditer(str(v)):
                        svc, suffix, port = m.group(1), m.group(2), m.group(3)
                        # a bare word is a name, not an address: require a URL scheme/userinfo or the Service's own port
                        addressed = (port in ports.get(svc, ())) if port else f"//{svc}" in v or f"@{svc}" in v
                        if svc in ports and addressed and (not suffix or suffix.split(".")[1] == self.ns):
                            callee = alias.get(svc)
                            if callee and callee != me:
                                out.add((me, callee))
        return out

    # -- telemetry -------------------------------------------------------

    def _observe(self, alias: Dict[str, str]) -> Tuple[Dict[Edge, Dict[str, float]], Dict[str, str], Set[str]]:
        seen: Dict[Edge, Dict[str, float]] = {}
        status: Dict[str, str] = {}
        external: Set[str] = set()
        specs = [(n, *BUILTIN_SOURCES[n], None) for n in self.cfg.sources]
        specs += [(e.get("name", f"custom-{i}"), e["query"], e.get("caller", ""), e["callee"], e.get("caller_value"))
                  for i, e in enumerate(self.cfg.edge_metrics)]
        for name, promql, caller_l, callee_l, fixed in specs:
            rows = self.query(promql.replace("{ns}", self.ns).replace("{w}", self.cfg.window).replace("{{", "{").replace("}}", "}"))
            if rows is None:
                status[name] = "error"
                continue
            status[name] = "active" if rows else "no data"
            for r in rows:
                metric = r.get("metric", {})
                raw = fixed or metric.get(caller_l)
                u = deployment_of(raw or "", set(alias.values())) if caller_l == "pod" and not fixed else self._resolve(raw, alias)
                target = metric.get(callee_l)
                v = self._resolve(target, alias)
                try:
                    rate = float(r["value"][1])
                except (KeyError, ValueError, IndexError):
                    continue
                if u and target and v is None:
                    external.add(str(target))
                if u and v and u != v and rate >= self.cfg.min_rate:
                    seen.setdefault((u, v), {})[name] = rate
        return seen, status, external

    # -- refresh ---------------------------------------------------------

    def refresh(self, services: Sequence[str], force: bool = False) -> GraphSnapshot:
        """
        The graph over ``services`` (the scalable Deployments). Telemetry is re-read every ``refresh_seconds``, and at
        once when the set of services changes. If Kubernetes or a source cannot be read, known edges are kept.
        """
        now, names = self.clock(), sorted(services)
        if not force and self._last and now < self._next and self._last.services == names:
            return self._last
        deps, svcs = self._objects()
        if deps is None:
            if self._last:
                return self._last
            deps = []
        self._next = now + self.cfg.refresh_seconds
        alias = self._aliases(deps, svcs)
        observed, status, external = self._observe(alias)
        failed = [k for k, v in status.items() if v == "error"]
        for edge, by_source in observed.items():
            prev = self._seen.get(edge)
            # Two sources may count the same requests, so take the largest rather than the sum.
            self._seen[edge] = EdgeInfo("observed", sorted(by_source), max(by_source.values()), prev.first_seen if prev else now, now)
        present = set(alias.values())
        for edge, e in list(self._seen.items()):
            if edge in observed:
                continue
            blind = any(s in failed for s in e.sources)  # its source is down: absence of data is not absence of traffic
            if not blind and now - (e.last_seen or 0) > self.cfg.edge_ttl_seconds or not set(edge) <= present:
                del self._seen[edge]
            else:
                e.state, e.rate = "stale", None

        edges: Dict[Edge, EdgeInfo] = {}
        if self.cfg.declared:
            for edge in self._declared(deps, svcs, alias):
                edges[edge] = EdgeInfo("declared", ["pod spec"])
        edges.update(self._seen)
        for edge in self.manual:
            seen = edges.get(edge)
            edges[edge] = EdgeInfo("manual", ["manual", *(seen.sources if seen else [])], seen.rate if seen else None,
                                   seen.first_seen if seen else None, seen.last_seen if seen else None)
        scalable = set(names)
        stores: Dict[str, List[str]] = {}
        for u, v in edges:
            if u in scalable and v not in scalable and v in present and (u, v) not in self.removed:
                stores.setdefault(u, []).append(v)
        edges = {e: i for e, i in edges.items() if set(e) <= scalable and e not in self.removed}
        touched = {s for e in edges for s in e}
        version = hashlib.sha256(json.dumps([names, sorted(edges)]).encode()).hexdigest()[:12]
        snap = GraphSnapshot(names, edges, {k: sorted(v) for k, v in stores.items()}, [s for s in names if s not in touched],
                             sorted(external), status, version, now)
        self.events = self._diff(self._last, snap)
        self._last = snap
        return snap

    @staticmethod
    def _diff(old: Optional[GraphSnapshot], new: GraphSnapshot) -> List[Dict[str, Any]]:
        if old is None or old.version == new.version:
            return []
        return [{"type": "event", "event": "graph_changed", "ts": new.at, "version": new.version, "previous": old.version,
                 "services_added": sorted(set(new.services) - set(old.services)), "services_removed": sorted(set(old.services) - set(new.services)),
                 "edges_added": [list(e) for e in sorted(set(new.edges) - set(old.edges))],
                 "edges_removed": [list(e) for e in sorted(set(old.edges) - set(new.edges))]}]
