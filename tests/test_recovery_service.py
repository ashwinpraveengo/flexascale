"""Independent recovery service: expiry, fencing, interruption, conflicts and bad state (fake API; real API in test_envtest)."""

from __future__ import annotations

import pytest

from flexascale.k8s import annotations as A
from flexascale.recovery.service import RecoveryService
from tests.fakes import FakeCluster, deployment, hpa


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def frozen(name, target, lo=2, hi=8, at=5, token="op-1:0", by="flexascale-app"):
    return hpa(name, target, at, at, {A.ORIGINAL_MIN: str(lo), A.ORIGINAL_MAX: str(hi), A.FROZEN_BY: by, A.OWNER_TOKEN: token})


def lease(cluster, holder="op-1", renew="2026-01-01T00:00:00.000000Z", n=0):
    cluster.leases["flexascale-app"] = {"kind": "Lease", "metadata": {"name": "flexascale-app", "resourceVersion": str(1000 + n)},
                                        "spec": {"holderIdentity": holder, "leaseDurationSeconds": 30, "renewTime": renew, "leaseTransitions": n}}


@pytest.fixture
def env(monkeypatch):
    # Renewals carry a timestamp; follow the simulated clock, or two ticks in one (coarse, on Windows) clock tick look alike.
    from flexascale.recovery import service as module

    stamp = module._stamp
    monkeypatch.setattr(module, "_stamp", lambda t=None: stamp(1.79e9 + clock.t if t is None else t))
    c, clock = FakeCluster(), Clock()
    c.add(deployment("a"), deployment("b"), deployment("c"))
    c.add(frozen("a", "a"), frozen("b", "b", 1, 6, 3), hpa("c", "c", 1, 4), kind="hpa")
    lease(c)
    return c, clock


def svc(c, clock, name="r0", **kw):
    return RecoveryService("demo", "app", c.kube(), name, clock=clock, emit_events=False, **kw)


def bounds(c, n):
    return c.hpas[n]["spec"]["minReplicas"], c.hpas[n]["spec"]["maxReplicas"]


def expire(s, clock, seconds=36):
    s.tick()
    clock.t += seconds
    # its own leader lease is renewed by tick
    return s.tick()


def test_active_owner_is_left_alone(env):
    c, clock = env
    s = svc(c, clock)
    for i in range(10):
        lease(c, renew=f"t{i}", n=0)
        clock.t += 20
        assert s.tick() == "owner_active"
    assert bounds(c, "a") == (5, 5)


def test_expired_owner_is_recovered_once_and_completely(env):
    c, clock = env
    s = svc(c, clock)
    assert expire(s, clock, 34.9) == "owner_active"  # 30 s lease + 5 s grace not over yet
    clock.t += 0.2
    assert s.tick() == "recovered"
    assert (bounds(c, "a"), bounds(c, "b"), bounds(c, "c")) == ((2, 8), (1, 6), (1, 4))
    assert not any(k in c.hpas["a"]["metadata"]["annotations"] for k in (A.ORIGINAL_MIN, A.FROZEN_BY, A.OWNER_TOKEN))
    n = len([m for m in c.mutations if m[0] == "patch"])
    for _ in range(5):
        clock.t += 40
        s.tick()
    assert len([m for m in c.mutations if m[0] == "patch"]) == n and s.counters["recoveries_total"] == 1


def test_api_outage_does_not_count_as_expiry(env):
    c, clock = env
    s = svc(c, clock)
    s.tick()
    c.down = True
    for _ in range(20):
        clock.t += 10
        assert s.tick() == "api_unavailable"
    c.down = False
    assert s.tick() in ("owner_active", "standby")
    clock.t += 20
    s.tick()
    assert bounds(c, "a") == (5, 5)


def test_interrupted_recovery_is_finished_by_the_other_replica(env):
    c, clock = env
    a, b = svc(c, clock, "r0"), svc(c, clock, "r1")
    a.tick(), b.tick()
    clock.t += 36

    def die_after_first(args):
        if args[0] == "patch" and args[2] == "b" and not c.down:
            raise KeyboardInterrupt  # killed between two restores
    c.before_write = die_after_first
    with pytest.raises(KeyboardInterrupt):
        a.tick()
    c.before_write = None
    assert bounds(c, "a") == (2, 8) and bounds(c, "b") == (3, 3)
    b.tick()  # sees r0's leader lease and takeover lease as fresh
    assert bounds(c, "b") == (3, 3)
    clock.t += 21  # both leases of r0 (10 s and 15 s + grace) have run out
    assert b.tick() == "recovered"
    assert bounds(c, "b") == (1, 6)


def test_renewal_that_arrives_first_wins(env):
    c, clock = env
    s = svc(c, clock)
    s.tick()
    clock.t += 36

    def renew(args):
        if args[0] == "replace" and "app-recovery" not in str(args):
            c.before_write = None
            if c.leases["flexascale-app"]["spec"]["holderIdentity"] == "op-1":
                lease(c, renew="back", n=1)
    calls = []

    def hook(args):
        calls.append(args)
        if len(calls) == 2:  # 1st write: leader lease; 2nd: the takeover
            renew(args)
    c.before_write = hook
    assert s.tick() == "takeover_aborted"
    assert bounds(c, "a") == (5, 5) and c.leases["flexascale-app"]["spec"]["holderIdentity"] == "op-1"


def test_corrupt_markers_are_reported_not_guessed(env):
    c, clock = env
    c.hpas["a"]["metadata"]["annotations"][A.ORIGINAL_MAX] = "lots"
    s = svc(c, clock)
    expire(s, clock)
    assert bounds(c, "a") == (5, 5) and bounds(c, "b") == (1, 6)
    assert s.counters["unrecoverable_total"] == 1


def test_other_applications_are_not_touched(env):
    c, clock = env
    c.add(deployment("x"))
    c.add(frozen("x", "x", by="flexascale-other"), kind="hpa")
    expire(svc(c, clock), clock)
    assert bounds(c, "x") == (5, 5) and bounds(c, "a") == (2, 8)


def test_deployment_without_hpa_keeps_the_larger_count(env):
    c, clock = env
    for name, now, orig in (("b", 6, 2), ("c", 1, 4)):
        d = c.deployments[name]
        d["spec"]["replicas"] = now
        d["metadata"]["annotations"] = {A.ORIGINAL_REPLICAS: str(orig), A.FROZEN_BY: "flexascale-app"}
    s = svc(c, clock)
    expire(s, clock)
    s.tick()
    assert c.deployments["b"]["spec"]["replicas"] == 6 and c.deployments["c"]["spec"]["replicas"] == 4


def test_two_replicas_never_both_active(env):
    c, clock = env
    a, b = svc(c, clock, "r0"), svc(c, clock, "r1")
    for _ in range(60):
        clock.t += 2
        a.tick(), b.tick()
        assert not (a.leader and b.leader)
    assert a.leader or b.leader


def test_stalled_loop_is_reported_unhealthy(env):
    c, clock = env
    s = svc(c, clock)
    s.tick()
    assert s.alive() and s.ready()
    clock.t += 600
    assert not s.alive()
    assert "flexascale_recovery" in s.metrics()
