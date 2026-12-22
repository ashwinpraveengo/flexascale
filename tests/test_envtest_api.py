"""Leases, fencing, recovery and hand-back against a real kube-apiserver (skipped when the envtest binaries are missing)."""

from __future__ import annotations

import time

import pytest

from flexascale.config.safety_config import SafetyConfig
from flexascale.k8s import annotations as A
from flexascale.recovery import handback
from flexascale.recovery.service import RecoveryService
from flexascale.safety.hpa_manager import HPAManager
from flexascale.safety.lease import ControllerLease
from tests import envtest

pytestmark = pytest.mark.skipif(not envtest.available(), reason="run scripts/windows/install_tools.ps1 for the envtest binaries")


@pytest.fixture(scope="module")
def api():
    a = envtest.ApiServer().start()
    yield a
    a.stop()


@pytest.fixture
def app(api, request):
    ns = request.node.name.replace("_", "-")[:50]
    kube = api.client()
    envtest.create_app(kube, ns, ["a", "b"], hpa={"a": (2, 8), "b": (1, 5)})
    return kube, ns


def operator(kube, ns, identity, seconds=2):
    lease = ControllerLease(ns, "app", identity=identity, duration_seconds=seconds, kube=kube)
    cfg = SafetyConfig(namespace=ns, dry_run=False)
    return lease, HPAManager(cfg, mock=False, kube=kube, holder="flexascale-app", fence=lease.fence)


def bounds(kube, ns, name="a-hpa"):
    s = kube.lookup("hpa", ns, name)[0]["spec"]
    return s["minReplicas"], s["maxReplicas"]


def test_only_one_owner_and_stale_owner_cannot_write(api, app):
    kube, ns = app
    l1, h1 = operator(kube, ns, "op-1")
    l2, _ = operator(api.client(), ns, "op-2")
    assert l1.acquire() and not l2.acquire()
    assert h1.freeze_hpa("a", 4) and bounds(kube, ns) == (4, 4)
    rec = RecoveryService(ns, "app", api.client(), "r0", grace_seconds=0.3, poll_seconds=0.1, leader_lease_seconds=5)
    end = time.time() + 15
    while rec.state != "recovered" and time.time() < end:
        rec.tick()
        time.sleep(0.1)
    assert bounds(kube, ns) == (2, 8)
    assert not h1.freeze_hpa("a", 6) and bounds(kube, ns) == (2, 8)  # op-1 wakes up: its token is no longer valid
    assert l2.acquire()


def test_concurrent_write_is_a_conflict_not_an_overwrite(app):
    kube, ns = app
    old = kube.lookup("hpa", ns, "a-hpa")[0]
    assert kube.patch("hpa", "a-hpa", ns, {"spec": {"maxReplicas": 9}}).ok
    res = kube.patch("hpa", "a-hpa", ns, {"metadata": {"resourceVersion": old["metadata"]["resourceVersion"]}, "spec": {"maxReplicas": 3}})
    assert res.conflict and bounds(kube, ns) == (2, 9)
    assert kube.scale("a", ns, 5, resource_version="1").conflict


def test_handback_refuses_while_something_is_frozen(app):
    kube, ns = app
    kube.patch("hpa", "a-hpa", ns, {"metadata": {"annotations": {A.FROZEN_BY: "flexascale-app", A.ORIGINAL_MIN: "2", A.ORIGINAL_MAX: "8"}}})
    assert handback.run(kube, ns, "none", "x=y", ns, "app", timeout=1.5) == 1
    kube.patch("hpa", "a-hpa", ns, {"metadata": {"annotations": {A.FROZEN_BY: None}}})
    assert handback.run(kube, ns, "none", "x=y", ns, "app", timeout=1.5) == 0


def test_discovery_reads_services_through_the_real_api(app):
    from flexascale.discovery.graph_discovery import DiscoveryConfig, GraphDiscovery

    kube, ns = app
    kube.create({"apiVersion": "v1", "kind": "Service", "metadata": {"name": "front", "namespace": ns}, "spec": {"selector": {"app": "b"}, "ports": [{"port": 80}]}})
    rows = [{"metric": {"source_workload": "a", "destination_workload": "front"}, "value": [0, "3"]}]
    g = GraphDiscovery(ns, DiscoveryConfig(enabled=True, sources=["istio"]), kube, lambda q: rows)
    assert g.refresh(["a", "b"]).pairs() == [("a", "b")]
