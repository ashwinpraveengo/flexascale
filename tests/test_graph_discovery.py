"""discovery/graph_discovery.py: evidence only, unknown is unknown, and the graph follows the application."""

from __future__ import annotations

from flexascale.discovery.graph_discovery import BUILTIN_SOURCES, DiscoveryConfig, GraphDiscovery


def dep(name, env=None, env_from=False, labels=None):
    c = {"name": name, "image": "x", "env": [{"name": k, "value": v} for k, v in (env or {}).items()]}
    if env_from:
        c["envFrom"] = [{"configMapRef": {"name": "urls"}}]
    lab = labels or {"app": name}
    return {"metadata": {"name": name, "labels": lab}, "spec": {"template": {"metadata": {"labels": lab}, "spec": {"containers": [c]}}}}


def svc(name, port=80, sel=None):
    return {"metadata": {"name": name}, "spec": {"selector": sel or {"app": name}, "ports": [{"port": port}]}}


class World:
    def __init__(self, deps, svcs):
        self.deps, self.svcs, self.t, self.series, self.fail = deps, svcs, 0.0, {}, set()

    def list_items(self, kind, ns, selector=""):
        return self.deps if kind == "deployments" else self.svcs

    def query(self, q):
        for name, (tpl, *_ ) in BUILTIN_SOURCES.items():
            if tpl.split("(", 2)[2].split("{")[0].split("[")[0] in q:
                return None if name in self.fail else self.series.get(name, [])
        return self.series.get("custom", [])

    def disc(self, **cfg):
        return GraphDiscovery("shop", DiscoveryConfig(enabled=True, **cfg), self, self.query, clock=lambda: self.t)


def istio(u, v, r=1.0):
    return {"metric": {"source_workload": u, "destination_workload": v}, "value": [0, str(r)]}


def world(*names):
    return World([dep(n) for n in names], [svc(n) for n in names])


def test_no_evidence_means_unknown_even_when_names_suggest_an_edge():
    w = world("order", "order-payment", "order-api")
    s = w.disc().refresh(["order", "order-payment", "order-api"])
    assert not s.edges and s.unknown == ["order", "order-api", "order-payment"]


def test_observed_edges_expire_and_events_say_so():
    w = world("a", "b", "c")
    d = w.disc(edge_ttl_seconds=100)
    w.series["istio"] = [istio("a", "b"), istio("b", "c", 4)]
    s = d.refresh(["a", "b", "c"])
    assert s.pairs() == [("a", "b"), ("b", "c")] and s.edges["b", "c"].rate == 4 and not s.unknown
    w.series["istio"], w.t = [istio("a", "b")], 40
    assert d.refresh(["a", "b", "c"]).edges["b", "c"].state == "stale"
    w.t = 200
    s = d.refresh(["a", "b", "c"])
    assert s.pairs() == [("a", "b")] and d.events[0]["edges_removed"] == [["b", "c"]] and s.unknown == ["c"]


def test_a_failed_source_does_not_erase_the_graph():
    w = world("a", "b")
    d = w.disc(edge_ttl_seconds=100)
    w.series["istio"] = [istio("a", "b")]
    d.refresh(["a", "b"])
    w.fail, w.t = {"istio"}, 5000
    s = d.refresh(["a", "b"])
    assert s.edges["a", "b"].state == "stale" and s.sources["istio"] == "error"


def test_new_and_removed_services_are_picked_up_at_once():
    w = world("a", "b")
    d = w.disc()
    w.series["istio"] = [istio("a", "b")]
    v1 = d.refresh(["a", "b"]).version
    w.deps.append(dep("n")), w.svcs.append(svc("n"))
    w.series["istio"].append(istio("b", "n"))
    s = d.refresh(["a", "b", "n"])  # within refresh_seconds
    assert ("b", "n") in s.edges and s.version != v1
    del w.deps[1]
    assert d.refresh(["a", "n"]).pairs() == []


def test_declared_edges_need_an_address_in_the_callers_own_spec():
    w = World([dep("a", {"PAY_URL": "http://pay-svc:8080/x", "MODE": "db", "THEME": "pay-svc"}), dep("b", {"NEXT": "a"}, env_from=True),
               dep("payments"), dep("db")],
              [svc("a"), svc("b"), svc("pay-svc", 8080, {"app": "payments"}), svc("db", 5432)])
    s = w.disc().refresh(["a", "b", "payments"])
    assert s.pairs() == [("a", "payments")] and s.edges["a", "payments"].state == "declared"  # through the selector, not the name
    assert s.unknown == ["b"]


def test_datastore_is_reported_but_not_a_scalable_node():
    w = World([dep("a", {"DATABASE_URL": "postgresql://u:p@db:5432/x"}), dep("db")], [svc("a"), svc("db", 5432)])
    s = w.disc().refresh(["a"])
    assert s.datastores == {"a": ["db"]} and not s.edges


def test_manual_overrides_win():
    w = world("a", "b", "c")
    w.series["istio"] = [istio("a", "b")]
    s = w.disc(add=[["b", "c"]], remove=[["a", "b"]]).refresh(["a", "b", "c"])
    assert s.pairs() == [("b", "c")] and s.edges["b", "c"].state == "manual"


def test_otel_client_metric_resolves_pods_and_hosts():
    w = world("web", "books")
    row = lambda h: {"metric": {"pod": "web-6d5f7c9b8d-abcde", "server_address": h}, "value": [0, "2"]}
    w.series["otel_http_client"] = [row("books.shop.svc.cluster.local"), row("api.stripe.com"), row("books.other.svc")]
    s = w.disc().refresh(["web", "books"])
    assert s.pairs() == [("web", "books")] and s.external == ["api.stripe.com", "books.other.svc"]


def test_two_sources_are_not_added_up():
    w = world("a", "b")
    w.series["istio"] = [istio("a", "b", 5)]
    w.series["otel_traces"] = [{"metric": {"client": "a", "server": "b"}, "value": [0, "4"]}]
    e = w.disc().refresh(["a", "b"]).edges["a", "b"]
    assert e.rate == 5 and e.sources == ["istio", "otel_traces"]


def test_config_validation():
    assert DiscoveryConfig(sources=["magic"]).validate()
    assert DiscoveryConfig(edge_metrics=[{"query": "x"}]).validate()
    assert DiscoveryConfig(add=[["a"]]).validate()
    assert not DiscoveryConfig().validate()
