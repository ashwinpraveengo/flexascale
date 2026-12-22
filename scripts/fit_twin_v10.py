#!/usr/bin/env python3
"""
Fit the v10 twin's blocking/shared-database model to the recorded 75-user runs (docs/POLICY_V8.md), about a minute.

The CPU side is the v7 twin (config/twin/shopping.json, the laptop those runs were made on). Added are four numbers for
the whole application, not per service, because six runs cannot support more:
    share    part of a database service's own low-load latency spent in the database (the rest holds the pod otherwise)
    hold     multiplier turning own low-load latency into the time a request blocks the pod's event loop
    servers  queries the database can run in parallel
    penalty  slowdown of all queries per open request beyond that
Fitted to per-service mean latency (log error, weighted by request rate) with replicas and request rates as recorded.
Leave-one-run-out error is reported next to the error of the v7 twin, which has no such model.
"""

from __future__ import annotations

import copy
import csv
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from flexascale.simulator.twin import AppSpec, TwinSim, Workload  # noqa: E402

RUNS = ["20261028-081453", "20261028-082203", "20261028-085107", "20261028-090340", "20261028-091931", "20261028-093052"]
DB_SERVICES = {"user-service", "catalog-service", "cart-service", "order-service", "inventory-service", "payment-service",
               "review-service", "wishlist-service"}  # services with a synchronous SQLAlchemy session (apps/services/*/src/database.py)
BASE = json.loads((ROOT / "config/twin/shopping.json").read_text(encoding="utf-8"))


def observed(run: str):
    d = next((ROOT / "reports/experiments_demo").glob(run + "*"))
    acc = {}
    for x in csv.DictReader((d / "telemetry.csv").open(encoding="utf-8")):
        if float(x["elapsed"]) < 90 or not x["request_rate"] or not x["latency_ms"]:
            continue
        acc.setdefault(x["service"], []).append((float(x["ready"] or 0), float(x["request_rate"]), float(x["latency_ms"])))
    out = {}
    for s, v in acc.items():
        a = np.array(v)
        if a[:, 1].mean() > 1.0:
            out[s] = (max(1, int(round(a[:, 0].mean()))), a[:, 1].mean(), float((a[:, 1] * a[:, 2]).sum() / a[:, 1].sum()))
    return out


def own_base(app: AppSpec):
    lat = {s.name: s.base_latency_ms for s in app.services}
    down = {s.name: 0.0 for s in app.services}
    for u, v in app.edges:
        down[u] += min(1.0, app.fanout.get(f"{u}->{v}", 1.0)) * lat[v]
    return {n: max(0.15 * lat[n], lat[n] - down[n]) for n in lat}


def build(params) -> AppSpec:
    share, hold, servers, penalty = params
    app = AppSpec.from_json({k: v for k, v in copy.deepcopy(BASE).items() if k not in ("scenarios", "fit")})
    own = own_base(app)
    for s in app.services:
        if s.name in DB_SERVICES:
            block = hold * own[s.name]
            s.concurrency, s.db_ms, s.hold_ms = 1.0, share * block, (1 - share) * block
    app.db_servers, app.db_conn_penalty = servers, penalty
    return app


def predict(app: AppSpec, obs):
    names = app.names
    rate = np.array([obs.get(n, (1, 0.0, 0))[1] for n in names])
    ticks = 36
    wl = Workload("fit", np.repeat(rate[None], ticks, 0), np.full(ticks, max(rate[names.index("api-gateway")], 1.0)), np.full(ticks, 75.0))
    sim = TwinSim(app, wl, seed=0)
    for i, n in enumerate(names):
        sim.pods[i] = [-10] * obs.get(n, (1,))[0]
    for _ in range(ticks):
        sim.step()
    lat = np.array(sim.log["lat"][ticks // 2:]).mean(axis=0)
    return dict(zip(names, lat))


def errors(params, runs, blocking=True):
    app = build(params) if blocking else AppSpec.from_json({k: v for k, v in BASE.items() if k not in ("scenarios", "fit")})
    out = []
    for r in runs:
        o = OBS[r]
        p = predict(app, o)
        w = np.array([o[s][1] for s in o])
        e = np.array([np.log(max(p[s], 1.0) / max(o[s][2], 1.0)) for s in o])
        out.append(float(np.sqrt((np.sqrt(w) * e ** 2).sum() / np.sqrt(w).sum())))
    return out


OBS = {r: observed(r) for r in RUNS}
OBS = {r: o for r, o in OBS.items() if o}


def _job(p):
    return p, errors(p, list(OBS))


def main() -> int:
    rng = np.random.default_rng(7)

    def draw(n):
        return [(float(rng.uniform(0.1, 0.95)), float(np.exp(rng.uniform(np.log(0.3), np.log(4)))),
                 float(np.exp(rng.uniform(np.log(0.5), np.log(12)))), float(np.exp(rng.uniform(np.log(0.001), np.log(0.5))))) for _ in range(n)]

    def around(p, n, w):
        lo, hi = (0.05, 0.2, 0.3, 0.0005), (0.98, 6, 20, 1.0)
        return [tuple(float(np.clip(v * np.exp(rng.normal(0, w)), a, b)) for v, a, b in zip(p, lo, hi)) for _ in range(n)]

    with ProcessPoolExecutor(4) as ex:
        res = list(ex.map(_job, draw(500), chunksize=10))
        for w in (0.35, 0.15):
            top = sorted(res, key=lambda r: np.mean(r[1]))[:5]
            res += list(ex.map(_job, [q for p, _ in top for q in around(p, 40, w)], chunksize=10))
    runs = list(OBS)
    best, err = min(res, key=lambda r: np.mean(r[1]))
    loo = []
    for i in range(len(runs)):  # parameters chosen without run i, error on run i
        p, e = min(res, key=lambda r: np.mean([x for j, x in enumerate(r[1]) if j != i]))
        loo.append(e[i])
    old = errors(best, runs, blocking=False)
    app = build(best)
    data = app.to_json()
    data["scenarios"] = BASE["scenarios"]
    data["fit"] = {**BASE["fit"], "v10": {
        "params": dict(zip(("share", "hold", "servers", "penalty"), [round(v, 4) for v in best])), "runs": runs,
        "typical_error_factor": {"fitted": round(float(np.exp(np.mean(err))), 2), "leave_one_run_out": round(float(np.exp(np.mean(loo))), 2),
                                 "v7_twin_same_runs": round(float(np.exp(np.mean(old))), 2)}}}
    (ROOT / "config/twin/shopping_v10.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(json.dumps(data["fit"]["v10"], indent=1))
    for r in (runs[0], runs[-1]):
        p, o = predict(app, OBS[r]), OBS[r]
        print(r, "service: replicas, observed ms, twin ms")
        for s in sorted(o):
            print(f"   {s:24s} {o[s][0]:2d} {o[s][2]:8.0f} {p[s]:8.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
