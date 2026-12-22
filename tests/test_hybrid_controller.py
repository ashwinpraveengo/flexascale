"""control/hybrid.py: CPU-bound, blocking, database-bound and downstream-bound services need different answers."""

from __future__ import annotations

import math

import pytest

from flexascale.control.hybrid import HybridConfig, HybridController, Sample


def fast(**kw):
    """The v10 preset: the mechanisms for waiting services are tuned to react early there."""
    return HybridConfig.from_dict({"preset": "v10", **kw})


class Service:
    """A toy service: latency from CPU load, a blocking slot per pod, or a wait that ignores replicas."""

    def __init__(self, hold_ms=0.0, cpu_ms=2.0, fixed=None, limit=0.5, replicas=1, slo=None):
        self.hold, self.cpu, self.fixed, self.limit, self.n, self.slo = hold_ms, cpu_ms, fixed, limit, replicas, slo

    def sample(self, rps, extra=0.0):
        u = min(0.97, rps * self.hold / 1000 / self.n)
        lat = 5 + self.hold / (1 - u) + (self.fixed(rps) if self.fixed else 0) + extra
        return Sample(rps * self.cpu / 1000 + 0.01, rps, lat, self.n, self.n, self.limit, 1, 10, slo_ms=self.slo)


def drive(ctl, svcs, load, calls=None, shared=None, steps=90, extra=None):
    log = {n: [] for n in svcs}
    for k in range(steps):
        t = k * 10.0
        smp = {n: s.sample(load(t), (extra or {}).get(n, lambda t: 0.0)(t)) for n, s in svcs.items()}
        for n, v in ctl.update(t, smp, calls or {}, shared).items():
            svcs[n].n = max(1, min(10, svcs[n].n + v.delta))
            log[n].append((svcs[n].n, v))
    return log


STEP = lambda lo, hi, at=300: (lambda t: lo if t < at else hi)


def test_cpu_bound_scales_to_the_cpu_plan():
    s = {"a": Service(cpu_ms=30)}
    log = drive(HybridController(fast(cpu_target=0.6, horizon_s=0)), s, STEP(5, 40))
    assert s["a"].n == math.ceil((40 * 0.030 + 0.01) / (0.6 * 0.5))
    assert any(v.bottleneck == "cpu_bound" for _, v in log["a"])


def test_blocking_service_scales_at_low_cpu_and_keeps_what_helped():
    s = {"a": Service(hold_ms=40)}
    ctl = HybridController(fast(latency_step=2))
    log = drive(ctl, s, STEP(2, 45), steps=150)
    assert max(v.details["cpu_frac_of_limit"] for _, v in log["a"]) < 0.3  # a CPU-based HPA would see nothing
    assert s["a"].n >= 3
    final = [n for n, _ in log["a"][-40:]]
    assert max(final) - min(final) <= 1  # no scale-up / scale-down cycle
    assert ctl.state["a"].capacity == pytest.approx(25, rel=0.5)  # one slot of 40 ms: 25 req/s


def test_learned_capacity_scales_ahead_of_the_second_peak():
    load = lambda t: 45 if 300 <= t < 900 or t >= 1500 else 2
    s = {"a": Service(hold_ms=40)}
    log = drive(HybridController(fast(latency_step=2)), s, load, steps=200)
    reach = lambda start: next(i for i in range(int(start / 10), 200) if log["a"][i][0] >= 3) - int(start / 10)
    assert reach(1500) < reach(300)


def test_database_bound_gives_replicas_back_and_backs_off():
    s = {"a": Service(fixed=lambda r: 400 if r > 10 else 5)}
    log = drive(HybridController(fast()), s, STEP(5, 30), steps=120)
    assert max(n for n, _ in log["a"]) <= 2
    classes = [v.bottleneck for _, v in log["a"]]
    assert "replicas_ineffective" in classes and s["a"].n == 1
    ups = sum(1 for _, v in log["a"] if v.delta > 0)
    assert ups <= 3  # back-off doubles


def test_shared_datastore_is_tried_once_not_by_every_service():
    mk = lambda: {n: Service(fixed=lambda r: 400 if r > 10 else 5) for n in "abc"}
    db = {n: ["postgres"] for n in "abc"}
    ups = lambda log: sum(v.delta for n in log for _, v in log[n] if v.delta > 0)
    alone = drive(HybridController(fast(shared_mode="off")), mk(), STEP(5, 30), steps=65)
    known = drive(HybridController(fast(shared_mode="block")), mk(), STEP(5, 30), shared=db, steps=65)
    assert ups(known) == 1 < ups(alone)
    assert any(v.bottleneck == "shared_dependency" for _, v in known["b"] + known["c"])


def test_caller_is_not_scaled_for_a_slow_callee():
    s = {"gw": Service(), "pay": Service(fixed=lambda r: 0)}
    slow = {"pay": lambda t: 600.0 if t > 300 else 0.0, "gw": lambda t: 605.0 if t > 300 else 5.0}
    log = drive(HybridController(fast()), s, lambda t: 30, {"gw": [("pay", 1.0)]}, extra=slow)
    assert all(v.delta <= 0 for _, v in log["gw"])
    blind = {"gw": Service(), "pay": Service()}
    log2 = drive(HybridController(fast()), blind, lambda t: 30, {}, extra=slow)
    assert any(v.delta > 0 for _, v in log2["gw"])  # without the graph it cannot know


def test_slo_at_risk_lowers_the_cpu_target_everywhere():
    cfg = dict(cpu_target=0.8, cpu_down=0.2, horizon_s=0)
    s = {"a": Service(cpu_ms=30, slo=20)}
    drive(HybridController(fast(**cfg, slo_cpu_target=None)), s, lambda t: 25)
    calm = s["a"].n
    s = {"a": Service(cpu_ms=30, slo=6)}  # its latency is 5 ms: 0.83 of the SLO
    drive(HybridController(fast(**cfg, slo_cpu_target=0.4)), s, lambda t: 25)
    assert s["a"].n > calm


def test_missing_telemetry_holds():
    v = HybridController().update(0, {"a": Sample(None, None, None, 1, 1, 0.5)}, {})["a"]
    assert (v.delta, v.bottleneck) == (0, "no_data")


def test_measured_queue_replaces_the_estimate():
    ctl = HybridController()
    for k in range(8):
        slow = k >= 4
        smp = Sample(0.02, 5, 200 if slow else 10, 1, 1, 0.5, in_progress=6 if slow else 0)
        v = ctl.update(k * 10, {"a": smp}, {})["a"]
    assert v.details["overlap_per_pod"] == pytest.approx(6)


@pytest.mark.parametrize("bad", [{"cpu_down": 0.9}, {"latency_ok": 9.0}, {"shared_mode": "x"}, {"slo_cpu_target": 0.99}, {"target_inflation": 1}])
def test_invalid_config(bad):
    assert HybridConfig.from_dict({"type": "hybrid", **bad}).validate()


def test_unknown_key():
    with pytest.raises(ValueError):
        HybridConfig.from_dict({"cpu_targt": 1})


def _need(ctl, latency, slo=1000.0, steps=30, cores=0.5):
    for k in range(steps):
        v = ctl.update(k * 10.0, {"a": Sample(cores, 20.0, latency, 1, 1, 0.5, 1, 10, slo_ms=slo)}, {})["a"]
    return v.details["replicas_for_cpu"]


def test_cpu_runs_higher_the_further_the_application_is_from_its_slo():
    c = HybridConfig(cpu_target=0.25, relax_target=0.5, relax_use=0.3, slo_margin=0.8, cpu_down=0.2, horizon_s=0)
    far, between, near = (_need(HybridController(c), ms) for ms in (100, 550, 900))
    assert (far, near) == (2, 4) and far < between <= near


def test_one_quiet_minute_does_not_relax_the_target():
    c = HybridConfig(cpu_target=0.25, relax_target=0.5, relax_use=0.3, slo_margin=0.8, cpu_down=0.2, horizon_s=0, relax_memory_s=300)
    ctl = HybridController(c)
    assert _need(ctl, 900, steps=3) == 4
    at = lambda t: ctl.update(t, {"a": Sample(0.5, 20.0, 100.0, 1, 1, 0.5, 1, 10, slo_ms=1000.0)}, {})["a"].details["replicas_for_cpu"]
    assert at(80.0) == 4 and at(400.0) == 2


def test_without_an_slo_the_target_is_fixed():
    assert _need(HybridController(HybridConfig(horizon_s=0)), 100, slo=None) == math.ceil(0.5 / (0.41 * 0.5))
    assert not HybridConfig().validate() and HybridConfig(relax_target=1.5).validate()


def test_tightening_that_does_not_help_stops():
    c = HybridConfig(cpu_target=0.8, cpu_down=0.1, slo_cpu_target=0.2, slo_margin=0.6, relax_target=None, slo_min_excess_ms=0, horizon_s=0,
                     latency_ok=50, latency_up=50, risk_check=True, risk_share=0, settle_s=30, backoff_s=600)
    ctl, n, log = HybridController(c), 1, []
    for k in range(40):  # latency stays bad whatever is added
        v = ctl.update(k * 10.0, {"a": Sample(0.3, 20.0, 900.0, n, n, 0.5, 1, 10, slo_ms=1000.0)}, {})["a"]
        n = max(1, min(10, n + v.delta))
        log.append(v.details.get("tightened_for_slo", False))
    assert log[0] and not any(log[-10:])


def test_only_services_that_cause_the_delay_are_tightened():
    c = HybridConfig(cpu_target=0.8, cpu_down=0.1, slo_cpu_target=0.2, slo_margin=0.6, relax_target=None, slo_min_excess_ms=0, horizon_s=0, risk_share=0.2)
    ctl = HybridController(c)
    for k in range(12):
        slow = 50.0 if k < 6 else 900.0
        out = ctl.update(k * 10.0, {"slow": Sample(0.3, 20.0, slow, 1, 1, 0.5, 1, 10, slo_ms=1000.0), "fine": Sample(0.3, 20.0, 50.0, 1, 1, 0.5, 1, 10)}, {})
    assert out["slow"].details.get("tightened_for_slo") and not out["fine"].details.get("tightened_for_slo")


def test_presets_and_partial_overrides():
    assert HybridConfig.from_dict({"type": "hybrid"}) == HybridConfig() and not fast().validate()
    assert not HybridConfig.from_dict({"preset": "cost"}).validate() and HybridConfig.from_dict({"preset": "cost"}).slo_cpu_target is None
    assert fast(cpu_target=0.5).cpu_target == 0.5 and fast().relax_target is None
    assert not HybridConfig.from_dict({"cpu_target": 0.7}).validate()  # one value given with helm --set must stay valid
    with pytest.raises(ValueError):
        HybridConfig.from_dict({"preset": "magic"})


def test_default_still_reacts_to_a_service_that_waits_badly():
    s = {"a": Service(hold_ms=40, slo=300)}
    drive(HybridController(HybridConfig()), s, STEP(2, 45), steps=150)
    assert s["a"].n > 1


def test_simulated_controller_sees_the_p95_the_slo_is_about():
    from flexascale.simulator import suites_v10 as suites
    from flexascale.simulator.twin_control import V7_GUARDS, HybridPolicy, OperatorLoop

    seen = {}
    for signal in ("mean", "p95"):
        pol = HybridPolicy(HybridConfig(), signal=signal)
        suites.run(OperatorLoop(pol, V7_GUARDS), suites.episode("heavy", "train", 0))
        seen[signal] = max(u for _, u in pol.ctl._use)
    assert seen["p95"] > 1.2 * seen["mean"]
