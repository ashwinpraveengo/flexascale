#!/usr/bin/env python3
"""
Longer, heavier simulated runs with unchanged settings (docs/POLICY_V10.md section 6).

    python scripts/long_run_v10.py            # the shop's database as fitted -> reports/v10/long_runs.csv, long_summary.json
    python scripts/long_run_v10.py --sized-db # database sized so that its peak load is 60% of capacity -> long_sizeddb_*
    add --v102 for the v10.2 settings (section 7)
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
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import benchmark_v10 as B  # noqa: E402
from flexascale.simulator.twin import TICK_S, TwinSim  # noqa: E402
from flexascale.simulator.twin_workloads import EVALUATION_SCENARIOS, build  # noqa: E402

USERS, REPEATS, DURATION, SLACK_S = (50, 75, 100), 10, 1800.0, 18.0
ARMS = ("hpa_default", "hpa_tuned", "hpa_tuned/slo", "hpa_per_service/slo", "hpa_custom/slo", "limit_rule/slo", "hybrid/slo", "hybrid_v10/slo", "rl_v10")
KEYS = ("replica_hours", "node_hours", "energy_wh", "p95_ms", "p99_ms", "slo_violation_s", "failure_pct", "scaling_events", "oscillations")


def arms():
    a = B.arms("tuning_v101.json")
    a["hybrid_v10/slo"] = B.arms()["hybrid/slo"]
    if "--v102" in sys.argv:  # section 7: every family as tuned for v10.2
        a["hybrid_v10.1/slo"] = a["hybrid/slo"]
        for k, v in json.loads((B.OUT / "tuning_v102.json").read_text(encoding="utf-8"))["families"].items():
            a[f"{k}/slo"] = v["selected"]["cost_at_slo"]
        return {k: a[k] for k in (*ARMS[:7], "hybrid_v10.1/slo", "rl_v10")}
    return {k: a[k] for k in ARMS}


def job(args):
    name, spec, users, sc, sized = args
    rows = []
    for rep in range(REPEATS):
        seed = 5_000_000 + 10_000 * users + 100 * EVALUATION_SCENARIOS.index(sc) + rep
        app, cal = B.suites.shop("v10")
        noise = np.exp(np.random.default_rng(seed).normal(0, 0.15, len(app.services)))
        wl = build(app, cal, sc, peak=users, duration_s=DURATION, ratio_noise=noise)
        if sized:
            app = copy.deepcopy(app)  # shop() is cached
            app.db_servers *= max(1.0, B.suites._db_peak(app, wl) / 0.6)
        sim, ctl = TwinSim(app, wl, seed=seed), B.make(spec)
        ctl.reset(sim)
        for _ in range(wl.ticks):
            ctl.tick(sim)
            sim.step()
        s = sim.summary()
        s["p99_ms"] = sim.run_quantile(0.99)
        s["node_hours"], s["energy_wh"] = B.node_use(sim)
        react = ""
        if sc == "flash_sale":
            d = np.array(sim.log["desired"]).sum(axis=1)
            k = int(np.argmax(np.diff(wl.users) > 0.1 * users)) if users else 0
            k = max(k, int(0.2 * wl.ticks) + int(np.argmax(np.diff(wl.users[int(0.2 * wl.ticks):]) > 0)))
            up = np.nonzero(d[k:k + int(300 / TICK_S)] > d[k])[0]
            react = float(up[0] * TICK_S) if len(up) else "none"
        rows.append({"controller": name, "users": users, "scenario": sc, "rep": rep, "reaction_s": react, **{x: round(float(s[x]), 5) for x in KEYS}})
    return rows


def main():
    a = arms()
    out, sized = ROOT / "reports" / "v10", "--sized-db" in sys.argv
    name = ("long_sizeddb" if sized else "long") + ("_v102" if "--v102" in sys.argv else "")
    with ProcessPoolExecutor(7) as pool:
        rows = [r for part in pool.map(job, [(n, sp, u, sc, sized) for u in USERS for sc in EVALUATION_SCENARIOS for n, sp in a.items()]) for r in part]
    with open(out / f"{name}_runs.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    val = {}
    for r in rows:
        val.setdefault((r["controller"], r["users"]), []).append(r)
    rng, doc = np.random.default_rng(0), {}
    for u in USERS:
        doc[u] = {}
        for n in a:
            rs = val[n, u]
            react = [r["reaction_s"] for r in rs if r["scenario"] == "flash_sale"]
            hit = [x for x in react if x != "none"]
            m = {k: float(np.mean([r[k] for r in rs])) for k in KEYS}
            m.update(reaction_s_median=float(np.median(hit)) if hit else None, no_reaction=len(react) - len(hit))
            minus = {}
            if n != "hybrid/slo":  # the controller under test minus this one
                for k in ("replica_hours", "slo_violation_s", "p95_ms"):
                    minus[k] = B.ci([x[k] - y[k] for x, y in zip(val["hybrid/slo", u], rs)], rng)
                minus["better"] = minus["replica_hours"][2] < 0 and minus["slo_violation_s"][2] <= SLACK_S
            doc[u][n] = {"mean": m, "hybrid_minus": minus}
    (out / f"{name}_summary.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
    for u in USERS:
        print(f"\n**{u} users, 30 minutes**\n\n| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |\n|---|---|---|---|---|---|---|---|---|")
        for n, v in doc[u].items():
            m, d = v["mean"], v["hybrid_minus"]
            re = "-" if m["reaction_s_median"] is None else f"{m['reaction_s_median']:.0f}"
            re += f" ({m['no_reaction']} of {REPEATS} none)" if m["no_reaction"] else ""
            pc = 100 / m["replica_hours"]
            c = (f"{d['replica_hours'][0] * pc:+.1f}% [{d['replica_hours'][1] * pc:+.1f}, {d['replica_hours'][2] * pc:+.1f}]{' **better**' if d['better'] else ''} | "
                 f"{d['slo_violation_s'][0]:+.0f} [{d['slo_violation_s'][1]:+.0f}, {d['slo_violation_s'][2]:+.0f}]") if d else "- | -"
            print(f"| {n} | {m['replica_hours']:.2f} | {m['node_hours']:.2f} | {m['p95_ms']:.0f} / {m['p99_ms']:.0f} | {m['slo_violation_s']:.0f} | {m['failure_pct']:.2f}% | {re} | {c} |")


if __name__ == "__main__":
    main()
