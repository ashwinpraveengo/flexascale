"""AppOperator with the discovered graph, the hybrid controller, percentile SLOs and Auto mode (fake cluster)."""

from __future__ import annotations

import json

import pytest

from flexascale.config.app_policy import AppPolicy
from flexascale.metrics.workload_metrics import WorkloadMetrics
from flexascale.operator import app_operator
from flexascale.operator.app_operator import AppOperator
from flexascale.operator.auto_mode import AutoArbiter, AutoConfig
from tests.fakes import FakeCluster, deployment, hpa


class Metrics:
    def __init__(self):
        self.values, self.rows = {}, {}

    def set(self, name, cpu, rps, lat, **kw):
        self.values[name] = dict(cpu_cores=cpu, cpu_pct=100 * cpu / 0.1, memory_pct=20.0, request_rate=rps, latency_mean_ms=lat, **kw)

    def collect(self, ns, deps, cpu_req=None, mem=None):
        return {d: WorkloadMetrics(deployment=d, **self.values.get(d, {"stale": True, "missing": ["cpu"]})) for d in deps}

    def query(self, q):
        return next((rows for key, rows in self.rows.items() if key in q), [])


@pytest.fixture
def world(tmp_path, monkeypatch):
    c, m = FakeCluster("demo"), Metrics()
    c.add(*(deployment(n, cpu_lim="500m") for n in ("gw", "pay")), deployment("db", image="postgres:16"))
    c.add(hpa("gw", "gw", 1, 8), hpa("pay", "pay", 1, 8), kind="hpa")
    now = [1_000_000.0]
    monkeypatch.setattr(app_operator.time, "time", lambda: now[0])

    def make(auto=False, **kw):
        p = AppPolicy(name="demo", namespace="demo", mode="live", cooldown_seconds=0, scale_down_cooldown_seconds=0, lease_seconds=30,
                      slo_latency_ms=None, max_step=3, confidence_threshold=0, deactivation_threshold=0,
                      controller_rule={"type": "hybrid"}, discovery={"enabled": True, "refresh_seconds": 10}, **kw)
        op = AppOperator(p, kube=c.kube(), metrics=m, identity="me", auto=auto, decision_log=str(tmp_path / "d.jsonl"),
                         status_file=str(tmp_path / "s.json"))
        op.graph_discovery.clock = lambda: now[0]
        op.start()

        def step(n=1):
            for _ in range(n):
                now[0] += 10
                res = op.step()
            return {d["service"]: d for d in res.decisions}, res
        return op, step
    return c, m, make, tmp_path


def edge(u, v, r):
    return {"metric": {"source_workload": u, "destination_workload": v}, "value": [0, str(r)]}


def test_downstream_slowness_does_not_scale_the_caller(world):
    c, m, make, tmp = world
    m.rows["istio_requests_total"] = [edge("gw", "pay", 20)]
    m.set("gw", 0.02, 20, 30), m.set("pay", 0.02, 20, 10)
    op, step = make()
    step(8)
    m.set("gw", 0.02, 20, 830), m.set("pay", 0.02, 20, 800)
    d, _ = step(2)
    assert d["gw"]["bottleneck"]["class"] == "downstream_bound" and c.deployments["gw"]["spec"]["replicas"] == 1
    assert c.deployments["pay"]["spec"]["replicas"] == 3  # the experiment happens where the time is spent
    st = json.loads((tmp / "s.json").read_text())
    assert st["graph"]["edges"][0]["state"] == "observed" and st["graph"]["unknown"] == []
    d, _ = step(8)  # it did not lower the latency: the added replicas are returned, and the caller was never touched
    assert c.deployments["pay"]["spec"]["replicas"] == 1 and c.deployments["gw"]["spec"]["replicas"] == 1
    assert d["pay"]["bottleneck"]["class"] == "replicas_ineffective"


def test_graph_change_is_logged_and_followed(world):
    c, m, make, tmp = world
    m.set("gw", 0.02, 20, 30), m.set("pay", 0.02, 20, 10)
    op, step = make()
    step()
    m.rows["istio_requests_total"] = [edge("gw", "pay", 20)]
    _, res = step()
    assert [e["edges_added"] for e in res.events if e["event"] == "graph_changed"] == [[["gw", "pay"]]]
    c.add(deployment("new", cpu_lim="500m"))
    m.set("new", 0.01, 1, 5)
    d, res = step()
    assert "new" in d and any(e.get("services_added") == ["new"] for e in res.events)


def test_cpu_bound_service_gets_its_plan_and_hpa_is_frozen(world):
    c, m, make, _ = world
    m.set("gw", 0.02, 20, 30), m.set("pay", 1.0, 50, 10)
    op, step = make()
    d, _ = step()
    assert d["pay"]["bottleneck"]["class"] == "cpu_bound" and c.deployments["pay"]["spec"]["replicas"] == 4
    assert c.hpas["pay"]["spec"]["minReplicas"] == c.hpas["pay"]["spec"]["maxReplicas"] == 4


def test_p95_slo_blocks_scale_down(world):
    c, m, make, _ = world
    c.deployments["gw"]["spec"]["replicas"] = c.deployments["gw"]["status"]["readyReplicas"] = 3
    m.set("gw", 0.02, 20, 30, latency_p95_ms=900.0), m.set("pay", 0.02, 1, 10)
    op, step = make(slo_p95_ms=500)
    from flexascale.rl.policy_runtime import PolicyOutput
    op._hybrid_output = lambda names, *a: PolicyOutput([0] * len(names), [1.0] * len(names), mode="x", windows=[[n] for n in names],
                                                       deltas=[-1] * len(names))
    d, _ = step()
    assert "scale_down_blocked_slo_p95" in d["gw"]["safety_reasons"] and d["gw"]["slo_kind"] == "p95"


def test_missing_metrics_leave_the_service_to_its_hpa(world):
    c, m, make, _ = world
    m.set("gw", 0.02, 20, 30)
    op, step = make()
    d, _ = step(3)
    assert d["pay"]["controller"] == "hpa" and c.hpas["pay"]["spec"]["maxReplicas"] == 8


def decide(arb, **kw):
    base = dict(model_available=True, telemetry_ok=True, lease_held=True, confidence=1.0, activation=0, deactivation=0, current=2,
                flexascale_proposal=2, cpu_pct=100.0, latency_ms=900.0, slo_ms=None, lo=1, hi=10, slo_ratio=1.8, slo_kind="p95")
    return arb.decide("s", **{**base, **kw})


def test_auto_keeps_services_whose_problem_is_elsewhere():
    cfg = AutoConfig(cpu_risk_pct=400, dwell_steps=1)
    assert decide(AutoArbiter(cfg, 70)).owner == "hpa"
    d = decide(AutoArbiter(cfg, 70), bottleneck="downstream_bound")
    assert (d.owner, d.rule) == ("flexascale", "bottleneck_elsewhere")
    assert decide(AutoArbiter(cfg, 70), bottleneck="downstream_bound", cpu_pct=450).owner == "hpa"  # CPU at risk: capacity first


def test_auto_mode_live(world):
    c, m, make, _ = world
    m.set("gw", 0.02, 20, 30), m.set("pay", 0.02, 20, 10)
    op, step = make(auto=True)
    d, _ = step(3)
    assert d["gw"]["auto"]["owner"] == "flexascale" and d["gw"]["controller"] == "flexascale"


@pytest.mark.parametrize("bad", [{"controller_rule": {"type": "hybrid", "nope": 1}}, {"discovery": {"sources": ["x"]}},
                                 {"slo_p95_ms": -1}, {"discovery": {"colour": 1}}])
def test_policy_validation(bad):
    assert AppPolicy(name="a", namespace="a", **bad).validate()


def test_numbers_given_as_strings_by_helm_set():
    p = AppPolicy.from_dict({"name": "1", "namespace": "a", "poll_interval_seconds": "1.5", "max_replicas": "7", "topology": None,
                             "controller_rule": {"type": "hybrid", "cpu_target": "0.7"}, "services": {"s": {"slo_p95_ms": "250"}}})
    assert not p.validate()
    assert (p.name, p.poll_interval_seconds, p.max_replicas, p.services["s"].slo_p95_ms) == ("1", 1.5, 7, 250)
