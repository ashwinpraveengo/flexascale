"""
Latency- and dependency-aware hybrid controller (v10).

CPU says how busy a pod's processor is, not whether requests are waiting. A service that blocks on a database shows long
latency and little CPU, so a CPU-based autoscaler never scales it (docs/POLICY_V8.md). Scaling on latency alone is no
better: a service is also slow when something it calls is slow, and extra replicas then add load to the real bottleneck.

For every service and decision this controller therefore asks, in order:

1. *Is the latency its own?*  own latency = latency - sum(calls per request x callee latency). If the callees explain
   the increase: ``downstream_bound``, do not scale here (the callee is judged by the same rules).
2. *What limits it?*  CPU near its limit: ``cpu_bound``. Own latency up while CPU is low and requests overlap in the
   pod: ``concurrency_bound``; more replicas add concurrency, unless the wait is in a shared dependency.
3. *Did replicas help last time?*  A latency-driven scale-up is an experiment. If own latency has not improved once the
   new pods have served a full metrics window, the bottleneck is elsewhere (typically a shared database): the service is
   marked ``replicas_ineffective``, the extra replicas are given back, and the next try waits twice as long.

   If they did help, the experiment also measured the service's *request capacity*: with waiting time growing as in a
   single queue, latency at f times its unloaded value means the pods are busy a share 1 - 1/f of the time, so one pod
   saturates at rate / (1 - 1/f). From then on replicas for this service are planned from the forecast request rate,
   ahead of the load, and scale-down respects it (``capacity_plan``). CPU would never show this limit.

Services that use the same datastore (``shared``, from discovery) are not judged independently: only one of them may
experiment at a time, and with ``shared_mode = "block"`` a failed experiment blocks its slow neighbours too, instead of
each of them repeating it (``shared_dependency``).

CPU demand is planned ahead: the request rate is extrapolated over the time a new pod needs to matter (startup plus
metrics delay), and replicas = CPU demand at that rate / (target x CPU limit). Scale-down uses the highest plan of a
short window, so a dip does not remove capacity that is needed again a minute later.

One ``update`` per decision; state is per service; services may come and go.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

CLASSES = ("no_data", "idle", "healthy", "cpu_bound", "concurrency_bound", "downstream_bound",
           "shared_dependency", "replicas_ineffective")


PRESETS: Dict[str, Dict[str, Any]] = {
    "balanced": {},     # the defaults below (v10.2)
    # v10.1: fewer replicas, but clearly more SLO violation under sustained load.
    "cost": {
        "cpu_target": 0.27,
        "cpu_down": 0.189,
        "slo_margin": 0.8,
        "slo_cpu_target": None,
        "slo_min_excess_ms": 40.0,
        "capacity_plan": False,
        "horizon_s": 20.0,
        "max_growth": 1.0,
        "latency_ok": 1.95,
        "latency_up": 6.19,
        "min_overlap": 4.81,
        "min_excess_ms": 80.0,
        "downstream_share": 0.72,
        "min_improvement": 0.25,
        "backoff_s": 1200.0,
        "settle_s": 60.0,
        "latency_step": 3,
        "target_inflation": 2.0,
        "down_window_s": 60.0,
        "shared_mode": "block",
        "relax_target": 0.52,
        "relax_use": 0.35,
        "relax_memory_s": 900.0,
        "risk_share": 0.05,
        "risk_check": False,
        "risk_improvement": 0.05,
    },
    # The first version: no use of the distance to the SLO; reacts early to services that wait without using CPU.
    "v10": {
                "cpu_target": 0.41,
                "cpu_down": 0.186,
                "slo_margin": 0.6,
                "slo_cpu_target": 0.222,
                "capacity_plan": True,
                "horizon_s": 20.0,
                "max_growth": 1.0,
                "latency_ok": 1.4,
                "latency_up": 1.85,
                "min_overlap": 0.66,
                "min_excess_ms": 80.0,
                "downstream_share": 0.53,
                "min_improvement": 0.4,
                "backoff_s": 1200.0,
                "settle_s": 60.0,
                "latency_step": 3,
                "target_inflation": 2.5,
                "down_window_s": 30.0,
                "shared_mode": "off",
                "slo_min_excess_ms": 0.0,
                "relax_target": None,
                "risk_share": 0.0,
                "risk_check": False,
    },
}


@dataclass
class HybridConfig:
    """Defaults: the setting selected on validation episodes by cost at SLO (docs/POLICY_V10.md)."""

    cpu_target: float = 0.27
    """Planned CPU per replica, as a fraction of its CPU limit."""
    cpu_down: float = 0.1
    """Remove a replica only if the rest would stay below this fraction."""
    horizon_s: float = 20.0
    """How far ahead the request rate is extrapolated (pod startup + metrics delay)."""
    max_growth: float = 0.5
    """Cap on the extrapolated increase, as a fraction of the current rate."""
    latency_up: float = 6.19
    """Own latency / own baseline at which a service counts as slowed down."""
    latency_ok: float = 1.95
    """Below this ratio a slowed-down service is healthy again (hysteresis, and required for scale-down)."""
    min_overlap: float = 4.81
    """Requests in progress per pod (own time only) needed to call a slow service concurrency-bound."""
    min_excess_ms: float = 150.0
    """Ignore latency increases smaller than this."""
    downstream_share: float = 0.49
    """Callees explain the latency increase if they account for at least this share of it."""
    settle_s: float = 60.0
    """Wait after new pods are ready before judging a scale-up (one metrics window plus a scrape)."""
    min_improvement: float = 0.25
    """Relative drop in own latency that counts as 'replicas helped'."""
    backoff_s: float = 1200.0
    max_backoff_s: float = 1800.0
    latency_step: int = 3
    """Largest first experiment, in replicas."""
    capacity_plan: bool = False
    target_inflation: float = 1.6
    """Own latency / unloaded own latency that the learned request capacity is planned for."""
    max_step: int = 3
    down_window_s: float = 60.0
    shared_mode: str = "serial"
    """Services on one datastore: 'off' (independent), 'serial' (one experiment at a time) or 'block' (and share failures)."""
    slo_scale: bool = True
    slo_margin: float = 1.0
    """An SLO counts as at risk when the measured latency exceeds this share of it."""
    slo_cpu_target: Optional[float] = 0.12
    """CPU target while any SLO of the application is at risk (None: unchanged). At risk, a slowed-down service also
    needs only ``latency_ok`` to be scaled, and nothing that is slow or busy is scaled down."""
    slo_min_excess_ms: float = 5.0
    """The tighter CPU target applies only to services that add at least this much own latency over their baseline, i.e.
    that contribute to the risk; and not to one whose wait extra replicas did not shorten."""

    relax_target: Optional[float] = 0.52
    """CPU target while the application is far from its SLO (None, or below ``cpu_target``: always ``cpu_target``). Between ``relax_use`` and
    ``slo_margin`` the target moves linearly from this value to ``cpu_target``; ``cpu_down`` moves in proportion."""
    target_without_slo: Optional[float] = 0.41
    """CPU target when no SLO is configured or measurable, so the distance to it is unknown (None: ``cpu_target``)."""
    relax_use: float = 0.25
    """Share of the SLO in use up to which ``relax_target`` applies."""
    relax_memory_s: float = 900.0
    """The highest share seen in this time counts, so that one quiet minute does not relax the target."""
    risk_share: float = 0.05
    """At risk, tighten only services that cause at least this share of the waiting time of all requests."""
    risk_check: bool = False
    """Treat tightening as an experiment on the whole application: if the SLO metric has not dropped by
    ``risk_improvement`` once the new pods have settled, stop tightening for ``backoff_s`` (doubling)."""
    risk_improvement: float = 0.05

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "HybridConfig":
        data = {k: v for k, v in dict(data or {}).items() if k != "type"}
        preset = data.pop("preset", "balanced")
        if preset not in PRESETS:
            raise ValueError(f"Unknown hybrid preset {preset!r}: use one of {sorted(PRESETS)}")
        data = {**PRESETS[preset], **data}
        unknown = sorted(set(data) - {f.name for f in fields(cls)})
        if unknown:
            raise ValueError(f"Unknown hybrid controller keys: {unknown}")
        return cls(**data)

    def validate(self) -> List[str]:
        errors = []
        if not 0 < self.cpu_down < self.cpu_target <= 1.0:
            errors.append("hybrid: need 0 < cpu_down < cpu_target <= 1")
        if not 1.0 <= self.latency_ok <= self.latency_up:
            errors.append("hybrid: need 1 <= latency_ok <= latency_up")
        if self.shared_mode not in ("off", "serial", "block"):
            errors.append("hybrid: shared_mode must be off, serial or block")
        if self.slo_cpu_target is not None and not self.cpu_down < self.slo_cpu_target <= self.cpu_target:
            errors.append("hybrid: need cpu_down < slo_cpu_target <= cpu_target")
        if self.relax_target is not None and not 0 < self.relax_target <= 1.0:
            errors.append("hybrid: need 0 < relax_target <= 1")
        if self.relax_target is not None and not 0 <= self.relax_use < self.slo_margin:
            errors.append("hybrid: need 0 <= relax_use < slo_margin")
        if not 0 <= self.risk_share <= 1 or not 0 <= self.risk_improvement < 1:
            errors.append("hybrid: risk_share and risk_improvement must be shares")
        if self.target_inflation <= 1.0:
            errors.append("hybrid: target_inflation must be > 1")
        if min(self.settle_s, self.backoff_s, self.horizon_s, self.down_window_s) < 0 or self.latency_step < 1 or self.max_step < 1:
            errors.append("hybrid: times must be >= 0 and steps >= 1")
        return errors

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Sample:
    """What one service looks like now. None = not measured."""
    cpu_cores: Optional[float]
    rps: Optional[float]
    latency_ms: Optional[float]
    ready: int
    desired: int
    cpu_limit: float
    min_replicas: int = 1
    max_replicas: int = 10
    slo_ms: Optional[float] = None
    slo_ratio: Optional[float] = None
    """Worst measured/target ratio over all configured latency SLOs (mean, p95, p99); replaces latency_ms / slo_ms."""
    in_progress: Optional[float] = None
    """Requests in progress over all pods, when the application exports it; otherwise estimated by Little's law."""

    def slo_use(self) -> Optional[float]:
        if self.slo_ratio is not None:
            return self.slo_ratio
        return self.latency_ms / self.slo_ms if self.slo_ms and self.latency_ms else None


@dataclass
class Verdict:
    delta: int
    bottleneck: str
    reason: str
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class _Probe:
    started: float
    own_ms: float
    rps: float
    from_replicas: int
    ready_at: Optional[float] = None
    capacity: Optional[float] = None


class _State:
    def __init__(self) -> None:
        self.rps: Deque[Tuple[float, float]] = deque()
        self.own: Deque[Tuple[float, float]] = deque()
        self.total: Deque[Tuple[float, float]] = deque()
        self.plan: Deque[Tuple[float, int]] = deque()
        self.cost_ms: Optional[float] = None
        self.probe: Optional[_Probe] = None
        self.blocked_until = float("-inf")
        self.backoff = 0.0
        self.give_back_to: Optional[int] = None
        self.slow = False
        self.capacity: Optional[float] = None
        """Requests/s at which one replica saturates; known only after a scale-up has helped."""


@dataclass
class _RiskCheck:
    """A tightening for the SLO whose effect on the whole application is still to be judged."""
    started: float
    use: float
    rps: float
    wanted: Dict[str, int]
    ready_at: Optional[float] = None


class HybridController:
    BASELINE_S = 1800.0
    TREND_S = 45.0

    def __init__(self, config: Optional[HybridConfig] = None) -> None:
        self.cfg = config or HybridConfig()
        self.state: Dict[str, _State] = {}
        self._neighbours: Dict[str, List[str]] = {}
        self._at_risk: List[str] = []
        self._use: Deque[Tuple[float, float]] = deque()   # (time, largest share of an SLO in use)
        self._slo_known = False
        self._relief = 0.0                                # 1 = far from every SLO, 0 = at the margin or unknown
        self._share: Dict[str, float] = {}                # service -> share of all waiting time
        self._risk: Optional[_RiskCheck] = None
        self._risk_blocked_until = self._risk_backoff = 0.0

    # -- signals ---------------------------------------------------------

    @staticmethod
    def own_latency(name: str, samples: Mapping[str, Sample], calls: Mapping[str, Sequence[Tuple[str, Optional[float]]]]) -> Tuple[Optional[float], float]:
        """(own latency, latency spent in callees), both in ms. Unknown call rates count as at most one call per request."""
        s = samples[name]
        if s.latency_ms is None:
            return None, 0.0
        down = 0.0
        for callee, per_request in calls.get(name, ()):
            c = samples.get(callee)
            if c is None or c.latency_ms is None:
                continue
            n = per_request
            if n is None:
                n = min(1.0, (c.rps or 0.0) / s.rps) if s.rps else 0.0
            down += n * c.latency_ms
        down = min(down, s.latency_ms)
        return s.latency_ms - down, down

    def _forecast(self, st: _State, now: float, rps: float) -> float:
        """Request rate ``horizon_s`` ahead: least-squares trend of the last 45 s, increases only, capped."""
        pts = [(t - now, r) for t, r in st.rps if now - t <= self.TREND_S]
        if len(pts) < 3 or self.cfg.horizon_s <= 0:
            return rps
        mt, mr = sum(t for t, _ in pts) / len(pts), sum(r for _, r in pts) / len(pts)
        var = sum((t - mt) ** 2 for t, _ in pts)
        slope = sum((t - mt) * (r - mr) for t, r in pts) / var if var > 0 else 0.0
        return rps + min(max(0.0, slope) * self.cfg.horizon_s, self.cfg.max_growth * rps)

    # -- decision --------------------------------------------------------

    def update(self, now: float, samples: Mapping[str, Sample],
               calls: Mapping[str, Sequence[Tuple[str, Optional[float]]]],
               shared: Optional[Mapping[str, Sequence[str]]] = None) -> Dict[str, Verdict]:
        """``shared``: service -> datastores it uses."""
        for gone in set(self.state) - set(samples):
            del self.state[gone]
        split = {n: self.own_latency(n, samples, calls) for n in samples}
        self._neighbours = {}
        if shared and self.cfg.shared_mode != "off":
            self._neighbours = {n: [m for m in samples if m != n and set(shared.get(n, ())) & set(shared.get(m, ()))] for n in samples}
        self._at_risk = [n for n, s in samples.items() if self.cfg.slo_scale and (s.rps or 0) > 0.2
                         and (s.slo_use() or 0.0) > self.cfg.slo_margin]
        self._application_view(now, samples, split)
        # Worst own latency first, so that the likeliest culprit gets the experiment.
        order = sorted(samples, key=lambda n: (-(split[n][0] or 0.0), n))
        out = {n: self._one(n, now, samples[n], *split[n]) for n in order}
        if self.cfg.risk_check and self._risk is None and self._at_risk and now >= self._risk_blocked_until:
            tightened = {n: samples[n].desired + v.delta for n, v in out.items() if v.delta > 0 and v.details.get("tightened_for_slo")}
            if tightened:
                self._risk = _RiskCheck(now, self._use[-1][1], sum(s.rps or 0.0 for s in samples.values()), tightened)
        return {n: out[n] for n in samples}

    def _application_view(self, now: float, samples: Mapping[str, Sample], split: Mapping[str, Tuple[Optional[float], float]]) -> None:
        c = self.cfg
        uses = [u for s in samples.values() if (s.rps or 0) > 0.2 and (u := s.slo_use()) is not None]
        self._slo_known = self._slo_known or any(s.slo_ms is not None or s.slo_ratio is not None for s in samples.values())
        if uses:
            self._use.append((now, max(uses)))
        while self._use and now - self._use[0][0] > c.relax_memory_s:
            self._use.popleft()
        self._relief = 0.0
        if self._use and c.relax_target is not None:
            self._relief = min(1.0, max(0.0, (c.slo_margin - max(u for _, u in self._use)) / (c.slo_margin - c.relax_use)))
        if c.risk_share > 0:
            wait = {}
            for n, s in samples.items():
                past, own = self.state.get(n), split[n][0]
                if own is not None and past is not None and past.own:
                    wait[n] = max(0.0, own - min(v for _, v in past.own)) * (s.rps or 0.0)
            total = sum(wait.values())
            self._share = {n: w / total for n, w in wait.items()} if total > 0 else {}
        if self._risk is not None:
            self._judge_risk(now, samples, uses)

    def _judge_risk(self, now: float, samples: Mapping[str, Sample], uses: Sequence[float]) -> None:
        r, c = self._risk, self.cfg
        if r.ready_at is None:
            if all(n not in samples or samples[n].ready >= k for n, k in r.wanted.items()):
                r.ready_at = now
            elif now - r.started > 180:  # not applied, or the pods never became ready: nothing learned
                self._risk = None
            return
        if now - r.ready_at < c.settle_s:
            return
        self._risk = None
        rps = sum(s.rps or 0.0 for s in samples.values())
        if not uses or rps < 0.5 * r.rps:
            return
        if max(uses) <= (1.0 - c.risk_improvement) * r.use * max(1.0, rps / max(r.rps, 1e-6)):
            self._risk_backoff = 0.0
        else:
            self._risk_backoff = min(c.max_backoff_s, max(c.backoff_s, 2 * self._risk_backoff))
            self._risk_blocked_until = now + self._risk_backoff

    def _shared_block(self, name: str, now: float) -> Optional[str]:
        for m in self._neighbours.get(name, ()):
            o = self.state.get(m)
            if o is None:
                continue
            if o.probe is not None:
                return f"{m} uses the same datastore and is being scaled as an experiment; waiting for its result"
            if self.cfg.shared_mode == "block" and now < o.blocked_until:
                return f"{m} uses the same datastore and more replicas did not help it; the datastore is the likely bottleneck"
        return None

    def _one(self, name: str, now: float, s: Sample, own: Optional[float], down: float) -> Verdict:
        c, st = self.cfg, self.state.setdefault(name, _State())
        cur, lo, hi = max(1, s.desired), s.min_replicas, s.max_replicas
        if s.cpu_cores is None:
            return Verdict(0, "no_data", "CPU telemetry missing")
        rps = s.rps or 0.0
        st.rps.append((now, rps))
        while now - st.rps[0][0] > 120:
            st.rps.popleft()

        # Latency history. The baseline is the lowest own latency seen in 30 min, i.e. the service without waiting.
        inflation, base, excess, waits_for_callee = 1.0, None, 0.0, False
        if own is not None and rps > 0.2:
            st.own.append((now, own))
            while now - st.own[0][0] > self.BASELINE_S:
                st.own.popleft()
            base = max(1.0, min(v for _, v in st.own))
            inflation, excess = own / base, own - base
            st.total.append((now, s.latency_ms))
            while now - st.total[0][0] > self.BASELINE_S:
                st.total.popleft()
            fastest = max(1.0, min(v for _, v in st.total))
            waits_for_callee = (s.latency_ms >= c.latency_up * fastest and s.latency_ms - fastest >= c.min_excess_ms
                                and down >= c.downstream_share * s.latency_ms)

        # CPU plan at the forecast rate.
        if rps > 1.0:
            est = s.cpu_cores / rps
            st.cost_ms = est if st.cost_ms is None else 0.8 * st.cost_ms + 0.2 * est
        ahead = self._forecast(st, now, rps)
        demand = max(s.cpu_cores, (st.cost_ms or 0.0) * ahead) if rps > 1.0 else s.cpu_cores
        at_risk = bool(self._at_risk)
        contributes = (excess >= c.slo_min_excess_ms and now >= st.blocked_until and now >= self._risk_blocked_until
                       and (c.risk_share <= 0 or self._share.get(name, 0.0) >= c.risk_share))
        tighten = bool(at_risk and c.slo_cpu_target and contributes)
        usual = c.cpu_target + self._relief * (max(c.relax_target or 0.0, c.cpu_target) - c.cpu_target)
        if not self._slo_known and c.target_without_slo:
            usual = max(c.cpu_target, c.target_without_slo) if c.relax_target is not None else c.cpu_target
        target = c.slo_cpu_target if tighten else usual
        need = math.ceil(demand / (target * s.cpu_limit) - 1e-9)
        keep = math.ceil(demand / (c.cpu_down * usual / c.cpu_target * s.cpu_limit) - 1e-9)
        cpu_frac = s.cpu_cores / max(1, s.ready) / s.cpu_limit

        # Is the service slow, and is it its own doing?
        slo_broken = name in self._at_risk
        threshold = c.latency_ok if (st.slow or at_risk) else c.latency_up
        st.slow = inflation >= threshold and excess >= c.min_excess_ms
        overlap = rps * (own or 0.0) / 1000.0 / max(1, s.ready)
        if s.in_progress is not None and s.latency_ms:  # measured, less the share that waits for callees
            overlap = s.in_progress / max(1, s.ready) * (own or 0.0) / s.latency_ms
        downstream = down > 0 and s.latency_ms is not None and (
            (not st.slow and slo_broken) or (st.slow and down >= c.downstream_share * s.latency_ms and overlap < c.min_overlap))

        det = {"own_latency_ms": _r(own), "downstream_ms": _r(down), "own_baseline_ms": _r(base), "inflation": _r(inflation, 2),
               "overlap_per_pod": _r(overlap, 2), "cpu_frac_of_limit": _r(cpu_frac, 3), "rps_now": _r(rps, 2), "rps_forecast": _r(ahead, 2),
               "replicas_for_cpu": max(1, need), "slo_at_risk": self._at_risk}
        if tighten and need > math.ceil(demand / (usual * s.cpu_limit) - 1e-9):
            det["tightened_for_slo"] = True

        verdict_probe = self._judge_probe(st, now, s, own, rps, det)

        # Learned request capacity (see the module text): estimate while slow, trust it after a successful experiment.
        busy = 1.0 - 1.0 / max(inflation, 1.0 + 1e-9)
        seen = rps / max(1, s.ready) / busy if st.slow and busy > 0.1 else None
        by_rate = 0
        if c.capacity_plan and st.capacity:
            plan_busy = 1.0 - 1.0 / c.target_inflation
            if seen is not None and s.ready >= s.desired:
                st.capacity += 0.2 * (min(st.capacity, seen) - st.capacity)
            elif not st.slow and own is not None:
                st.capacity = max(st.capacity, rps / max(1, s.ready) / max(plan_busy, busy))
            by_rate = math.ceil(ahead / (st.capacity * plan_busy) - 1e-9)
            det["requests_per_replica_capacity"], det["replicas_for_requests"] = _r(st.capacity, 2), by_rate

        want, cls, why = max(lo, min(hi, need)), "healthy", "CPU plan"
        if by_rate > max(need, cur) and cur < hi:
            want, cls = min(hi, by_rate), "concurrency_bound"
            why = f"{ahead:.1f} req/s forecast needs {by_rate} replicas; one saturates at {st.capacity:.1f} req/s (learned)"
            return self._emit(st, now, cur, min(want - cur, c.max_step), cls, why, det, s, own, rps, probe=False)
        if need > cur:
            cls = "cpu_bound"
            why = f"CPU demand {demand:.2f} cores needs {need} replicas at {target:.0%} of the limit" + (
                f" (forecast {ahead:.1f} req/s, now {rps:.1f})" if ahead > 1.05 * rps else "")
        elif downstream:
            want, cls = cur, "downstream_bound"
            why = f"{down:.0f} of {s.latency_ms:.0f} ms is spent in services it calls; replicas here would not help"
        elif st.slow and overlap >= c.min_overlap:
            if now < st.blocked_until:
                want, cls = cur, "replicas_ineffective"
                why = f"own latency {inflation:.1f}x baseline, but the last scale-up did not lower it; next try in {st.blocked_until - now:.0f} s"
            elif st.probe is not None:
                want, cls, why = cur, "concurrency_bound", "waiting to see whether the last scale-up helped"
            elif (blocked := self._shared_block(name, now)) is not None:
                want, cls, why = cur, "shared_dependency", blocked
            else:
                step = math.ceil(cur * busy / (1.0 - 1.0 / c.target_inflation) - 1e-9) - cur
                want, cls = min(hi, cur + max(1, min(step, c.latency_step))), "concurrency_bound"
                why = (f"own latency {own:.0f} ms is {inflation:.1f}x its baseline at {cpu_frac:.0%} CPU with {overlap:.1f} "
                       f"requests in progress per pod")
        elif rps <= 0.2:
            cls, why = "idle", "no traffic"
        elif waits_for_callee:  # a label only: this service itself is as fast as ever
            cls, why = "downstream_bound", f"{down:.0f} of {s.latency_ms:.0f} ms is spent in services it calls; its own time is normal"
        if verdict_probe:
            why = verdict_probe if cls in ("healthy", "replicas_ineffective") else why

        # Give back what a failed experiment added, unless CPU needs it now.
        if st.give_back_to is not None:
            back_to = max(lo, need, by_rate, st.give_back_to)
            if cur > back_to:
                return self._emit(st, now, cur, -1, "replicas_ineffective", "returning replicas that did not lower latency", det, s, own, rps)
            st.give_back_to = None

        st.plan.append((now, max(want, min(cur, max(keep, by_rate)), lo)))
        while now - st.plan[0][0] > c.down_window_s:
            st.plan.popleft()
        if want > cur:
            return self._emit(st, now, cur, min(want - cur, c.max_step), cls, why, det, s, own, rps)
        floor = max(v for _, v in st.plan)
        settled = now - st.plan[0][0] >= 0.8 * c.down_window_s
        if cur > max(floor, lo) and settled and not st.slow and st.probe is None and not slo_broken:
            return Verdict(-1, cls, f"{cur - 1} replicas stay below {c.cpu_down:.0%} of their CPU limit", det)
        return Verdict(0, cls, why if cls != "healthy" else "enough capacity", det)

    def _emit(self, st: _State, now: float, cur: int, delta: int, cls: str, why: str, det: Dict[str, Any], s: Sample,
              own: Optional[float], rps: float, probe: bool = True) -> Verdict:
        if probe and delta > 0 and cls == "concurrency_bound" and own is not None:
            base = max(1.0, min(v for _, v in st.own))
            busy = max(0.1, 1.0 - base / max(own, base))
            st.probe = _Probe(now, own, rps, cur, capacity=rps / max(1, s.ready) / busy)
        return Verdict(delta, cls, why, det)

    def _judge_probe(self, st: _State, now: float, s: Sample, own: Optional[float], rps: float, det: Dict[str, Any]) -> Optional[str]:
        p, c = st.probe, self.cfg
        if p is None:
            return None
        if s.desired <= p.from_replicas:
            if now - p.started > 30:  # a safety guard or the arbiter did not apply it
                st.probe = None
            return None
        if p.ready_at is None:
            if s.ready > p.from_replicas:
                p.ready_at = now
            elif now - p.started > 180:
                st.probe = None
            return None
        if now - p.ready_at < c.settle_s:
            return None
        st.probe = None
        if own is None or rps < 0.5 * p.rps:
            return None  # the load went away: nothing learned
        # Compare at equal load: latency is expected to grow with the request rate, so allow for more traffic only.
        allowed = p.own_ms * max(1.0, rps / max(p.rps, 1e-6))
        change = 1.0 - own / allowed
        det["last_scale_up_effect"] = _r(change, 3)
        if change >= c.min_improvement:
            st.backoff = 0.0
            if self.cfg.capacity_plan and p.capacity:
                st.capacity = p.capacity
            return f"last scale-up lowered own latency by {change:.0%}"
        st.backoff = min(c.max_backoff_s, max(c.backoff_s, 2 * st.backoff))
        st.blocked_until = now + st.backoff
        st.capacity = None
        st.give_back_to = p.from_replicas
        return f"last scale-up changed own latency by only {-change:+.0%}: the bottleneck is not this service's replica count"


def _r(v: Optional[float], n: int = 1) -> Optional[float]:
    return None if v is None else round(float(v), n)
