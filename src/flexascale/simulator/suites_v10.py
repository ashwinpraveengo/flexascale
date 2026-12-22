"""
Workload suites for the v10 comparison. Training, validation and test episodes come from disjoint seed ranges.

* ``shop``    the calibrated 25-user shop twin (config/twin/shopping_v9.json): random workloads around the lab's scenarios.
* ``load``    the shop's graph with the blocking/shared-database model (config/twin/shopping_v10.json), scaled so that the
              database peaks at 0.2-1.2x its capacity. Absolute latencies are off by a factor of 3-4 (see the file's
              ``fit`` block): a test of mechanisms, not a prediction for the shop.
* ``apps``    random applications, each with a random mix of CPU-bound, event-loop-bound and database-bound services,
              and in half of the episodes a fault: a slower dependency or a slower database for part of the run.
* ``live``    (test only) the six live scenarios at 25 users on the calibrated twin.
"""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from flexascale.simulator.twin import AppSpec, TwinSim, Workload
from flexascale.simulator.twin_workloads import EVALUATION_SCENARIOS, build, random_app, random_workload

ROOT = Path(__file__).resolve().parents[3]
SEEDS = {"train": 100_000, "val": 200_000, "test": 900_000, "test2": 1_300_000, "test3": 1_700_000}
Fault = Tuple[int, int, str, float]
"""(first tick, last tick, service name or 'db', slowdown factor)"""


@lru_cache(maxsize=None)
def shop(version: str) -> Tuple[AppSpec, Dict[str, Any]]:
    d = json.loads((ROOT / "config" / "twin" / f"shopping_{version}.json").read_text(encoding="utf-8"))
    return AppSpec.from_json(d), d["scenarios"]


DB_UTILISATION = (0.2, 1.2)
"""Peak database load / capacity. Above 1 no replica count can help, so only a few episodes go there (amendment 1)."""


def _db_peak(app: AppSpec, wl: Workload) -> float:
    return float((wl.rates * np.array([s.db_ms for s in app.services]) / 1000.0).sum(axis=1).max() / app.db_servers)


def _scale(wl: Workload, k: float) -> Workload:
    wl.rates, wl.e2e_rps, wl.users = wl.rates * k, wl.e2e_rps * k, wl.users * k
    return wl


def blocking_app(rng: np.random.Generator) -> Tuple[AppSpec, Dict[str, Any], List[str]]:
    app, cal = random_app(rng, 6, 16)
    kinds = []
    for s in app.services[1:]:
        if s.serial:
            continue
        k = rng.random()
        if k < 0.3:                      # event-loop-bound: more pods help
            s.concurrency, s.hold_ms, s.db_ms = 1.0, float(np.exp(rng.uniform(np.log(8), np.log(80)))), float(rng.uniform(0, 2))
            kinds.append(s.name)
        elif k < 0.6:                    # database-bound: more pods help little or make it worse
            s.concurrency, s.hold_ms, s.db_ms = 5.0, float(rng.uniform(0.5, 3)), float(np.exp(rng.uniform(np.log(5), np.log(40))))
            kinds.append(s.name)
        s.base_latency_ms += s.hold_ms + s.db_ms
    app.db_servers, app.db_conn_penalty = float(rng.uniform(2, 10)), float(rng.uniform(0.005, 0.08))
    # callers' low-load latency includes that of their callees
    idx = app.index()
    for i in range(len(app.services) - 1, -1, -1):
        u = app.services[i]
        u.base_latency_ms += sum(app.fanout[f"{a}->{b}"] * app.services[idx[b]].base_latency_ms for a, b in app.edges if a == u.name)
    k = min(1.0, 300.0 / max(app.services[0].base_latency_ms, 1e-6))  # the 1 s SLO must be reachable at low load
    for s in app.services:
        s.base_latency_ms, s.hold_ms, s.db_ms = s.base_latency_ms * k, s.hold_ms * k, s.db_ms * k
    for sc in cal.values():
        sc["classes"]["all"]["base_ms"] = float(max(5.0, app.services[0].base_latency_ms))
    return app, cal, kinds


def episode(suite: str, split: str, i: int) -> Tuple[AppSpec, Workload, Optional[Fault], int]:
    seed = SEEDS[split] + {"shop": 0, "load": 20_000, "apps": 40_000, "live": 60_000, "heavy": 80_000}[suite] + i
    rng = np.random.default_rng(seed)
    if suite == "shop":
        app, cal = shop("v9")
        return app, random_workload(app, cal, rng), None, seed
    if suite == "live":
        app, cal = shop("v9")
        return app, build(app, cal, EVALUATION_SCENARIOS[i % 6], peak=25), None, seed
    if suite == "heavy":  # sustained load on a database sized for it (docs/POLICY_V10.md section 7)
        app, cal = shop("v10")
        sc = str(rng.choice(EVALUATION_SCENARIOS))
        wl = build(app, cal, sc, peak=int(rng.integers(50, 111)), duration_s=900.0, ratio_noise=np.exp(rng.normal(0, 0.15, len(app.services))))
        app = copy.deepcopy(app)
        app.db_servers *= max(1.0, _db_peak(app, wl) / float(rng.uniform(0.3, 0.8)))
        return app, wl, None, seed
    if suite == "load":
        app, cal = shop("v10")
        wl = random_workload(app, cal, rng)
        wl = _scale(wl, float(rng.uniform(*DB_UTILISATION)) / max(_db_peak(app, wl), 1e-6))
        fault = None
        if rng.random() < 0.35:
            a = int(rng.integers(12, wl.ticks // 2))
            fault = (a, a + int(rng.integers(12, 36)), str(rng.choice(["payment-service", "inventory-service", "db"])), float(rng.uniform(1.5, 4)))
        return app, wl, fault, seed
    app, cal, kinds = blocking_app(rng)
    wl = _scale(random_workload(app, cal, rng), float(rng.uniform(1.0, 4.0)))
    lam = wl.rates.max(axis=0)
    for i, s in enumerate(app.services):  # an event-loop-bound service must be fixable within its maximum replicas
        if s.concurrency:
            s.hold_ms = min(s.hold_ms, 1000.0 * 0.7 * s.max_replicas * s.concurrency / max(lam[i], 1e-6))
    app.db_servers = max(0.05, _db_peak(app, wl) * app.db_servers / float(rng.uniform(*DB_UTILISATION)))
    fault = None
    if kinds and rng.random() < 0.5:
        a = int(rng.integers(12, wl.ticks // 2))
        fault = (a, a + int(rng.integers(12, 36)), str(rng.choice([*kinds, "db"])), float(rng.uniform(1.5, 4)))
    return app, wl, fault, seed


def run(controller, ep: Tuple[AppSpec, Workload, Optional[Fault], int]) -> TwinSim:
    app, wl, fault, seed = ep
    sim = TwinSim(app, wl, seed=seed)
    controller.reset(sim)
    for t in range(wl.ticks):
        if fault:
            sim.capacity_scale = {fault[2]: fault[3]} if fault[0] <= t < fault[1] else {}
        controller.tick(sim)
        sim.step()
    return sim
