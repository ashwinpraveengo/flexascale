"""Node-hours, energy and the dashboard's operations view."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from flexascale.evaluation.energy import NodeProfile, kepler_energy, nodes_needed, opencost_hourly, summarize_energy
from flexascale.lab.server import create_lab_app
from tests.fakes import FakeCluster, deployment
from tests.test_lab import lab  # noqa: F401  (fixture)


def samples(ready, cpu=0.1, hours=1.0):
    s = {"a": {"ready": ready, "cpu_request_cores": 0.5, "memory_request_bytes": 2 ** 30, "cpu_cores": cpu}}
    return [{"t": 0.0, "services": s}, {"t": 3600.0 * hours, "services": s}]


def test_nodes_are_packed_by_cpu_memory_and_pod_count():
    n = NodeProfile(vcpu=2, reserved_vcpu=0, memory_gib=8, reserved_memory_gib=0, max_pods=5)
    assert nodes_needed([(0.5, 0.1)] * 4, n) == 1 and nodes_needed([(0.5, 0.1)] * 5, n) == 2
    assert nodes_needed([(0.1, 4)] * 3, n) == 2
    assert nodes_needed([(0.01, 0.01)] * 6, n) == 2
    assert nodes_needed([], n) == 1
    with pytest.raises(ValueError):
        nodes_needed([(3, 1)], n)


def test_fewer_replicas_on_the_same_node_save_no_node_hours():
    p = NodeProfile(price_per_hour=0.1)
    one, three, nine = (summarize_energy(samples(r), p) for r in (1, 3, 9))
    assert one["node_hours"] == three["node_hours"] == 1.0 and nine["node_hours"] == 3.0
    assert nine["estimated_node_cost"] == pytest.approx(0.3) and one["kind"] == "estimate" and "not a bill" in one["label"].lower()


def test_energy_follows_the_documented_formula_and_is_withheld_without_cpu():
    p = NodeProfile(vcpu=2, memory_gib=0.0001, reserved_memory_gib=0, reserved_vcpu=0, kwh_per_gib_hour=0, pue=1.0, watts_min_per_vcpu=1, watts_max_per_vcpu=3)
    s = samples(1, cpu=1.0)
    for x in s:
        x["services"]["a"]["memory_request_bytes"] = 0
    assert summarize_energy(s, p)["estimated_energy_kwh"] == pytest.approx(2 * (1 + 2 * 0.5) / 1000)
    assert summarize_energy(samples(1, cpu=None))["estimated_energy_kwh"] is None
    assert summarize_energy(samples(1))["estimated_node_cost"] is None


def test_kepler_and_opencost_say_why_there_is_nothing():
    assert not kepler_energy(lambda q: [], "ns", "15m")["available"] and "Linux" in kepler_energy(lambda q: [], "ns", "15m")["reason"]
    assert kepler_energy(lambda q: None, "ns", "15m")["reason"] == "Prometheus query failed"
    assert kepler_energy(lambda q: [{"value": [0, "3600000"]}], "ns", "15m")["kwh"] == 1.0
    assert not opencost_hourly(lambda q: None)["available"]


def test_operations_view(lab):  # noqa: F811
    with TestClient(create_lab_app(lab)) as client:
        assert client.get("/api/lab/apps/unknown/operations").status_code == 404
        d = client.get("/api/lab/apps/shopping/operations").json()
    assert d["errors"] == [] and d["graph"]["by"] == "dashboard" and not d["graph"]["used_for_control"]
    assert d["recovery"]["state"] == "not_installed" and d["recovery"]["problem"] is None and d["recovery"]["frozen"] == []
    assert d["energy"]["nodes_needed"] == 1 and not d["energy"]["kepler"]["available"]


def test_frozen_without_an_owner_is_reported_as_a_problem(lab):  # noqa: F811
    from flexascale.lab import operations as ops

    live = {"services": [{"name": "a", "eligible": True, "hpa": {"name": "a", "frozen": True, "min_replicas": 2, "max_replicas": 2}}],
            "lease": {"holder": "x", "expired": True, "duration_seconds": 30}}
    r = ops.recovery(lab, "shopping", live)
    assert "no controller holds the lease" in r["problem"] and "no recovery service is running" in r["problem"]


def test_a_really_frozen_hpa_reaches_the_page(lab):  # noqa: F811
    """Through the live view, not hand-written input: `frozen` is a property and was once lost in serialisation."""
    from tests.fakes import hpa

    c = FakeCluster("flexascale-apps").add(deployment("api-gateway"))
    c.add(hpa("api-gateway-hpa", "api-gateway", 3, 3, {"flexascale.io/original-min-replicas": "1", "flexascale.io/original-max-replicas": "10",
                                                       "flexascale.io/frozen-by": "gone"}), kind="hpa")
    lab.kube = c.kube()
    with TestClient(create_lab_app(lab)) as client:
        r = client.get("/api/lab/apps/shopping/operations").json()["recovery"]
    assert [f["service"] for f in r["frozen"]] == ["api-gateway"] and "no controller holds the lease" in r["problem"]
