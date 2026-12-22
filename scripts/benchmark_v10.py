#!/usr/bin/env python3
"""
v10 comparison on the application twin (docs/POLICY_V10.md): tune every family with one budget, select on
validation, test once.

    python scripts/benchmark_v10.py tune       # -> reports/v10/tuning.json      (~2 min)
    python scripts/benchmark_v10.py test       # -> reports/v10/test_*.{csv,json} (refuses to run twice)
"""
from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import argparse  # noqa: E402
import csv  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from concurrent.futures import ProcessPoolExecutor  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from flexascale.control.hybrid import HybridConfig  # noqa: E402
from flexascale.evaluation.energy import NodeProfile, nodes_needed  # noqa: E402
from flexascale.simulator import suites_v10 as suites  # noqa: E402
from flexascale.simulator.twin import TICK_S  # noqa: E402
from flexascale.simulator.twin_control import V7_GUARDS, HybridPolicy, OperatorLoop, TunedHPA, limit_target_policy  # noqa: E402
from flexascale.simulator.twin_env import RewardConfig, episode_reward  # noqa: E402

OUT = ROOT / "reports" / "v10"
SUITES = ("shop", "load", "apps")
KEYS = ("reward", "replica_hours", "cpu_core_hours", "node_hours", "energy_wh", "p95_ms", "p99_ms", "slo_violation_s", "failure_pct", "scaling_events", "oscillations")
_models = {}


class PerServiceHPA(TunedHPA):
    """CPU targets as a fraction of each service's limit, times a tuned multiplier per named service."""

    def __init__(self, frac, window_s, mult):
        super().__init__({}, window_s)
        self.frac, self.mult = frac, mult

    def reset(self, sim):
        super().reset(sim)
        self.targets = {s.name: 100.0 * self.frac * s.cpu_limit / s.cpu_request * self.mult.get(s.name, 1.0) for s in sim.app.services}


def make(spec):
    k, p = spec["family"], spec.get("params", {})
    if k in ("hpa_default", "hpa_tuned", "hpa_custom"):
        return TunedHPA(p.get("target", 70.0), p.get("window", 300.0), p.get("inflight"))
    if k == "hpa_per_service":
        return PerServiceHPA(p["frac"], p["window"], p["mult"])
    if k == "limit_rule":
        return OperatorLoop(limit_target_policy(p["up"], p["down"]), V7_GUARDS)
    if k.startswith("hybrid"):
        return OperatorLoop(HybridPolicy(HybridConfig.from_dict(p), graph=spec.get("graph", "full"), signal=spec.get("signal", "mean")), V7_GUARDS)
    if k.startswith("rl"):
        import torch
        from stable_baselines3 import PPO
        from flexascale.rl import sb3_compat  # noqa: F401
        from train_v7 import ModelPolicy
        torch.set_num_threads(1)
        if spec["model"] not in _models:
            _models[spec["model"]] = PPO.load(ROOT / spec["model"], device="cpu")
        return OperatorLoop(ModelPolicy(_models[spec["model"]]), V7_GUARDS)
    raise ValueError(k)


def sample(family, rng):
    win = lambda: float(rng.choice([15, 30, 60, 120, 300]))
    if family == "hpa_tuned":
        return {"target": float(round(np.exp(rng.uniform(np.log(50), np.log(400))))), "window": win()}
    if family == "hpa_custom":
        return {"target": float(round(np.exp(rng.uniform(np.log(50), np.log(400))))), "window": win(),
                "inflight": float(round(np.exp(rng.uniform(np.log(1), np.log(40))), 1))}
    if family == "hpa_per_service":
        names = suites.shop("v9")[0].names
        spread = float(rng.choice([0, 0.3, 0.6]))
        return {"frac": float(round(rng.uniform(0.12, 0.85), 2)), "window": win(),
                "mult": {n: float(round(np.exp(rng.uniform(-spread, spread)), 2)) for n in names}}
    if family == "limit_rule":
        up = float(round(rng.uniform(0.15, 0.9), 2))
        return {"up": up, "down": float(round(rng.uniform(0.1, 0.95) * up, 2))}
    if family == "hybrid":
        up = float(round(rng.uniform(0.2, 0.9), 2))
        down = float(round(rng.uniform(0.2, 0.95) * up, 3))
        ok = float(round(rng.uniform(1.1, 2.0), 2))
        return {"cpu_target": up, "cpu_down": down, "slo_margin": float(rng.choice([0.4, 0.6, 0.8, 1.0])),
                "slo_cpu_target": None if rng.random() < 0.3 else float(round(rng.uniform(down + 0.005, up), 3)),
                "slo_min_excess_ms": float(rng.choice([0, 5, 15, 40])), "capacity_plan": bool(rng.random() < 0.6), "horizon_s": float(rng.choice([0, 20, 40, 60])),
                "max_growth": float(rng.choice([0.5, 1.0])), "latency_ok": ok, "latency_up": float(round(ok * rng.uniform(1.0, 4.0), 2)),
                "min_overlap": float(round(np.exp(rng.uniform(np.log(0.3), np.log(5))), 2)), "min_excess_ms": float(rng.choice([20, 40, 80, 150])),
                "downstream_share": float(round(rng.uniform(0.3, 0.8), 2)), "min_improvement": float(rng.choice([0.1, 0.15, 0.25, 0.4])),
                "backoff_s": float(rng.choice([300, 600, 1200])), "settle_s": float(rng.choice([45, 60, 75])),
                "latency_step": int(rng.choice([1, 2, 3])), "target_inflation": float(rng.choice([1.3, 1.6, 2.0, 2.5])), "down_window_s": float(rng.choice([30, 60, 120])),
                "shared_mode": str(rng.choice(["off", "serial", "block"])), **sample_v101(up, rng)}
    raise ValueError(family)


def sample_v101(up, rng):
    """The v10.1 mechanisms (docs/POLICY_V10.md section 4), each also sampled as switched off."""
    return {"relax_target": None if rng.random() < 0.3 else float(round(rng.uniform(up, 1.0), 2)), "relax_use": float(rng.choice([0.15, 0.25, 0.35])),
            "relax_memory_s": float(rng.choice([60, 300, 900])), "risk_share": float(rng.choice([0, 0.05, 0.1, 0.2, 0.3])),
            "risk_check": bool(rng.random() < 0.5), "risk_improvement": float(rng.choice([0.05, 0.1, 0.2]))}


NODE = NodeProfile()  # t3.large-sized nodes and the default power model: estimates


def node_use(sim):
    """Node-hours (pods packed by CPU request, 128 MiB each) and estimated energy, both from the simulated replicas."""
    ready, cpu = np.array(sim.log["ready"]), np.array(sim.log["cpu"]).reshape(len(sim.log["ready"]), -1).sum(axis=1)
    req, seen, h = [s.cpu_request for s in sim.app.services], {}, TICK_S / 3600.0
    nodes = np.zeros(len(ready))
    for t, r in enumerate(ready):
        k = tuple(int(round(x)) for x in r)
        if k not in seen:
            seen[k] = nodes_needed([(q, 0.125) for q, n in zip(req, k) for _ in range(n)], NODE)
        nodes[t] = seen[k]
    util = np.minimum(1.0, cpu / (nodes * NODE.vcpu))
    watts = nodes * NODE.vcpu * (NODE.watts_min_per_vcpu + (NODE.watts_max_per_vcpu - NODE.watts_min_per_vcpu) * util)
    return float(nodes.sum() * h), float((NODE.pue * (watts + 1000.0 * nodes * NODE.memory_gib * NODE.kwh_per_gib_hour)).sum() * h)


def job(args):
    spec, suite, split, idx = args
    rows = []
    for i in idx:
        sim = suites.run(make(spec), suites.episode(suite, split, i))
        s = sim.summary()
        s["reward"] = episode_reward(sim, RewardConfig())
        s["cpu_core_hours"] = float(np.array(sim.log["cpu"]).sum() * TICK_S / 3600.0)
        s["p99_ms"] = sim.run_quantile(0.99)
        s["node_hours"], s["energy_wh"] = node_use(sim)
        rows.append({k: float(s[k]) for k in KEYS})
    return rows


def evaluate(pool, specs, split, n, which=SUITES, chunk=10):
    """[{suite: [rows]}] per spec, episodes in order."""
    tasks = [(si, su, list(range(a, min(n, a + chunk)))) for si in range(len(specs)) for su in which for a in range(0, n, chunk)]
    res = list(pool.map(job, [(specs[si], su, split, idx) for si, su, idx in tasks], chunksize=1))
    out = [{su: [] for su in which} for _ in specs]
    for (si, su, _), rows in zip(tasks, res):
        out[si][su] += rows
    return out


def score(res, ref):
    return float(np.mean([np.mean([r["reward"] for r in res[su]]) / abs(np.mean([r["reward"] for r in ref[su]])) for su in res]))


def cost_at_slo(res, ref, allowed=1.0):
    """Selection 2 (lower is better): replica-hours / default HPA's, plus 3x the relative excess of SLO-violation time over
    the default HPA's (with 1% of slack). Mean over suites."""
    m = lambda rows, k: np.mean([r[k] for r in rows])
    out = []
    for su in res:
        hours = m(res[su], "replica_hours") / m(ref[su], "replica_hours")
        slo, slo0 = m(res[su], "slo_violation_s"), m(ref[su], "slo_violation_s")
        out.append(hours + 3.0 * max(0.0, slo - 1.01 * allowed * slo0 - 1.0) / max(slo0, 20.0))
    return float(np.mean(out))


def tune(pool):
    DEFAULT = {"family": "hpa_default"}
    N1, N2, NV = 12, 32, 40
    refs = {("train", n): evaluate(pool, [DEFAULT], "train", n)[0] for n in (N1, N2)}
    ref_val = evaluate(pool, [DEFAULT], "val", NV)[0]
    crit = {"reward": lambda r, ref: score(r, ref), "cost_at_slo": lambda r, ref: -cost_at_slo(r, ref)}
    out = {"protocol": "docs/POLICY_V10.md", "criteria": "higher is better; the default HPA scores -1 on both", "families": {}}
    for f_i, fam in enumerate(("hpa_tuned", "hpa_per_service", "hpa_custom", "limit_rule", "hybrid")):
        t0 = time.time()
        rng = np.random.default_rng(20261222 + f_i)
        specs = [{"family": fam, "params": sample(fam, rng)} for _ in range(80)]
        r1 = evaluate(pool, specs, "train", N1, chunk=12)
        s1 = {c: [f(r, refs["train", N1]) for r in r1] for c, f in crit.items()}
        half = [i for c in crit for i in np.argsort(s1[c])[::-1][:10]]          # 10 best by each criterion
        top = [specs[i] for i in dict.fromkeys(half)]
        r2 = evaluate(pool, top, "train", N2, chunk=16)
        s2 = {c: [f(r, refs["train", N2]) for r in r2] for c, f in crit.items()}
        fin = list(dict.fromkeys(int(i) for c in crit for i in np.argsort(s2[c])[::-1][:4]))
        rv = evaluate(pool, [top[i] for i in fin], "val", NV)
        sv = {c: [f(r, ref_val) for r in rv] for c, f in crit.items()}
        out["families"][fam] = {
            "selected": {c: {**top[fin[int(np.argmax(sv[c]))]], "val": max(sv[c])} for c in crit},
            "finalists": [{"params": top[i]["params"], **{f"train_{c}": s2[c][i] for c in crit}, **{f"val_{c}": sv[c][k] for c in crit}}
                          for k, i in enumerate(fin)],
            "first_round": [{"params": sp["params"], **{c: s1[c][i] for c in crit}} for i, sp in enumerate(specs)]}
        for c in crit:
            b = out["families"][fam]["selected"][c]
            print(f"{fam:16s} {c:12s} val {b['val']:7.3f} { {k: v for k, v in b['params'].items() if k != 'mult'} }", flush=True)
        print(f"   {time.time() - t0:.0f}s", flush=True)
    (OUT / "tuning.json").write_text(json.dumps(out, indent=1), encoding="utf-8")


HYBRID_SEEDS = [dict(horizon_s=0.0, shared_mode="block", latency_up=2.5, latency_ok=1.5, min_overlap=0.7, cpu_target=0.76, cpu_down=0.13,
                     slo_cpu_target=0.25, slo_margin=0.4, slo_min_excess_ms=x) for x in (0.0, 15.0)]
"""Found by hand on training episodes (docs/POLICY_V10.md, amendment 5)."""


def mutate(fam, base, rng):
    """Resample about a third of the parameters."""
    for _ in range(50):
        new = sample(fam, rng)
        p = {k: (new[k] if k not in base or rng.random() < 0.33 else base[k]) for k in new}
        if "mult" in p and "mult" in base:
            p["mult"] = {n: (new["mult"][n] if rng.random() < 0.33 else v) for n, v in base["mult"].items()}
        if fam == "limit_rule" and p["down"] >= p["up"]:
            continue
        if fam == "hybrid" and HybridConfig.from_dict(p).validate():
            continue
        return p
    return dict(base)


def refine(pool):
    """Second round, the same for every family: 64 mutations of its finalists, then the first round's selection steps."""
    tun = json.loads((OUT / "tuning.json").read_text(encoding="utf-8"))
    DEFAULT, N1, N2, NV = {"family": "hpa_default"}, 12, 32, 40
    refs = {n: evaluate(pool, [DEFAULT], "train", n)[0] for n in (N1, N2)}
    ref_val = evaluate(pool, [DEFAULT], "val", NV)[0]
    crit = {"reward": lambda r, ref: score(r, ref), "cost_at_slo": lambda r, ref: -cost_at_slo(r, ref)}
    for f_i, (fam, d) in enumerate(tun["families"].items()):
        t0, rng = time.time(), np.random.default_rng(777 + f_i)
        parents = [f["params"] for f in d["finalists"]] + (HYBRID_SEEDS if fam == "hybrid" else [])
        cand = ([{"family": fam, "params": dict(p)} for p in HYBRID_SEEDS] if fam == "hybrid" else [])
        cand += [{"family": fam, "params": mutate(fam, parents[int(rng.integers(len(parents)))], rng)} for _ in range(64 - len(cand))]
        r1 = evaluate(pool, cand, "train", N1, chunk=12)
        s1 = {c: [f(r, refs[N1]) for r in r1] for c, f in crit.items()}
        top = [cand[i] for i in dict.fromkeys(int(i) for c in crit for i in np.argsort(s1[c])[::-1][:8])]
        r2 = evaluate(pool, top, "train", N2, chunk=16)
        s2 = {c: [f(r, refs[N2]) for r in r2] for c, f in crit.items()}
        fin = list(dict.fromkeys(int(i) for c in crit for i in np.argsort(s2[c])[::-1][:4]))
        rv = evaluate(pool, [top[i] for i in fin], "val", NV)
        for c, f in crit.items():
            sv = [f(r, ref_val) for r in rv]
            k = int(np.argmax(sv))
            if sv[k] > d["selected"][c]["val"]:
                d["selected"][c] = {**top[fin[k]], "val": sv[k], "round": 2}
            b = d["selected"][c]
            print(f"{fam:16s} {c:12s} val {b['val']:7.3f} round {b.get('round', 1)} { {x: v for x, v in b['params'].items() if x != 'mult'} }", flush=True)
        d["refinement"] = [{"params": top[i]["params"], **{c: s2[c][i] for c in crit}} for i in range(len(top))]
        print(f"   {time.time() - t0:.0f}s", flush=True)
    (OUT / "tuning.json").write_text(json.dumps(tun, indent=1), encoding="utf-8")


def round3(pool):
    """v10.1: 192 mutations of the earlier finalists and winners for every family, 40 training episodes for the best, all
    of the best eight and the earlier winners on 80 validation episodes. -> tuning_v101.json"""
    tun = json.loads((OUT / "tuning.json").read_text(encoding="utf-8"))
    DEFAULT, N1, N2, NV = {"family": "hpa_default"}, 16, 48, 80
    refs = {n: evaluate(pool, [DEFAULT], "train", n)[0] for n in (N1, N2)}
    ref_val = evaluate(pool, [DEFAULT], "val", NV)[0]
    crit = {"reward": lambda r, ref: score(r, ref), "cost_at_slo": lambda r, ref: -cost_at_slo(r, ref)}
    out = {"protocol": "docs/POLICY_V10.md section 4", "families": {}}
    for f_i, (fam, d) in enumerate(tun["families"].items()):
        t0, rng = time.time(), np.random.default_rng(4242 + f_i)
        old = [d["selected"][c]["params"] for c in crit]
        parents = [f["params"] for f in d["finalists"]] + 3 * old
        cand = [{"family": fam, "params": mutate(fam, parents[int(rng.integers(len(parents)))], rng)} for _ in range(192)]
        s1 = {c: [f(r, refs[N1]) for r in r1] for r1 in [evaluate(pool, cand, "train", N1, chunk=8)] for c, f in crit.items()}
        top = [cand[i] for i in dict.fromkeys(int(i) for c in crit for i in np.argsort(s1[c])[::-1][:16])]
        s2 = {c: [f(r, refs[N2]) for r in r2] for r2 in [evaluate(pool, top, "train", N2, chunk=8)] for c, f in crit.items()}
        fin = [top[i] for i in dict.fromkeys(int(i) for c in crit for i in np.argsort(s2[c])[::-1][:4])] + [{"family": fam, "params": p} for p in old]
        rv = evaluate(pool, fin, "val", NV, chunk=8)
        sel = {}
        for c, f in crit.items():
            sv = [f(r, ref_val) for r in rv]
            sel[c] = {**fin[int(np.argmax(sv))], "val": max(sv), "val_v10": sv[len(fin) - 2 + list(crit).index(c)]}
            print(f"{fam:16s} {c:12s} val {sel[c]['val']:7.3f} (v10 {sel[c]['val_v10']:7.3f}) { {x: v for x, v in sel[c]['params'].items() if x != 'mult'} }", flush=True)
        out["families"][fam] = {"selected": sel, "finalists": [{"params": x["params"], **{c: f(r, ref_val) for c, f in crit.items()}} for x, r in zip(fin, rv)]}
        print(f"   {time.time() - t0:.0f}s", flush=True)
    (OUT / "tuning_v101.json").write_text(json.dumps(out, indent=1), encoding="utf-8")


def round4(pool):
    """v10.2 (docs/POLICY_V10.md section 7): every family again, with the heavy suite. -> tuning_v102.json"""
    tun = json.loads((OUT / "tuning_v101.json").read_text(encoding="utf-8"))
    which, DEFAULT, N1, N2, NV = (*SUITES, "heavy"), {"family": "hpa_default"}, 10, 24, 50
    ref = {k: evaluate(pool, [DEFAULT], sp, n, which, 5)[0] for k, sp, n in (("t1", "train", N1), ("t2", "train", N2), ("v", "val", NV))}
    f = lambda r, k: -cost_at_slo(r, ref[k], 0.85)
    out = {"protocol": "docs/POLICY_V10.md section 7", "families": {}}
    for f_i, (fam, d) in enumerate(tun["families"].items()):
        t0, rng = time.time(), np.random.default_rng(9000 + f_i)
        extra = {"signal": "p95"} if fam == "hybrid" else {}
        old = d["selected"]["cost_at_slo"]["params"]
        parents = [x["params"] for x in d["finalists"]] + 3 * [old]
        cand = []
        if fam == "hybrid":
            hand = {**old, "slo_cpu_target": 0.12, "cpu_down": 0.1, "slo_margin": 0.6, "slo_min_excess_ms": 5.0, "risk_share": 0.05}
            parents, cand = parents + 6 * [hand], [{"family": fam, "params": hand, **extra}]
        while len(cand) < 72:
            p = mutate(fam, parents[int(rng.integers(len(parents)))], rng)
            if fam == "hybrid" and p["slo_cpu_target"] is not None and rng.random() < 0.5:
                p["slo_cpu_target"], p["cpu_down"] = float(round(rng.uniform(0.09, 0.22), 3)), float(round(rng.uniform(0.05, 0.085), 3))
            cand.append({"family": fam, "params": p, **extra})
        s1 = [f(r, "t1") for r in evaluate(pool, cand, "train", N1, which, 5)]
        top = [cand[i] for i in np.argsort(s1)[::-1][:14]]
        s2 = [f(r, "t2") for r in evaluate(pool, top, "train", N2, which, 6)]
        fin = [top[i] for i in np.argsort(s2)[::-1][:7]] + [{"family": fam, "params": old, **extra}]
        rv = evaluate(pool, fin, "val", NV, which, 5)
        sv = [f(r, "v") for r in rv]
        k = int(np.argmax(sv))
        out["families"][fam] = {"selected": {"cost_at_slo": {**fin[k], "val": sv[k], "val_before": sv[-1]}}, "finalists": [{**x, "val": v} for x, v in zip(fin, sv)]}
        m = lambda key: " ".join(f"{su} {np.mean([x[key] for x in rv[k][su]]):.2f}" for su in which)
        print(f"{fam:16s} val {sv[k]:7.3f} (before {sv[-1]:7.3f}) rh {m('replica_hours')} | slo {m('slo_violation_s')} | {time.time() - t0:.0f}s\n   { {x: v for x, v in fin[k]['params'].items() if x != 'mult'} }", flush=True)
    print("default HPA: rh " + " ".join(f"{su} {np.mean([x['replica_hours'] for x in ref['v'][su]]):.2f}" for su in which) + " | slo " + " ".join(f"{su} {np.mean([x['slo_violation_s'] for x in ref['v'][su]]):.2f}" for su in which))
    (OUT / "tuning_v102.json").write_text(json.dumps(out, indent=1), encoding="utf-8")


def ci(d, rng, n=4000):
    d = np.asarray(d)
    b = d[rng.integers(0, len(d), (n, len(d)))].mean(axis=1)
    return [float(d.mean()), float(np.percentile(b, 2.5)), float(np.percentile(b, 97.5))]


def arms(tuning="tuning.json"):
    fam = json.loads((OUT / tuning).read_text(encoding="utf-8"))["families"]
    a = {"hpa_default": {"family": "hpa_default"}}
    for k, v in fam.items():
        a[k], a[k + "/slo"] = v["selected"]["reward"], v["selected"]["cost_at_slo"]
    a["hybrid_no_graph/slo"] = {**fam["hybrid"]["selected"]["cost_at_slo"], "graph": "none"}
    a["rl_v9"] = {"family": "rl_v9", "model": "models/flexascale_v9/focal_bc_s1/best_model.zip"}
    sel = OUT / "rl_v10.json"
    if sel.exists():
        a["rl_v10"] = {"family": "rl_v10", "model": json.loads(sel.read_text(encoding="utf-8"))["selected"]}
    return a


def test2(pool):
    a = arms("tuning_v101.json")
    a["hybrid_v10/slo"] = arms()["hybrid/slo"]
    test(pool, 120, "test2", a, "test2_")


def test3(pool):
    new = json.loads((OUT / "tuning_v102.json").read_text(encoding="utf-8"))["families"]
    prev = arms("tuning_v101.json")
    a = {"hpa_default": prev["hpa_default"], "hpa_tuned": prev["hpa_tuned"], **{f"{k}/slo": v["selected"]["cost_at_slo"] for k, v in new.items()}}
    a["hybrid_no_graph/slo"] = {**a["hybrid/slo"], "graph": "none"}
    a["hybrid_v10.1/slo"], a["hybrid_v10/slo"], a["rl_v10"] = prev["hybrid/slo"], arms()["hybrid/slo"], prev["rl_v10"]
    test(pool, 120, "test3", a, "test3_", ("live", *SUITES, "heavy"))


def test(pool, n=60, split="test", a=None, name="test_", which=("live", *SUITES)):
    if (OUT / f"{name}summary.json").exists():
        sys.exit(f"reports/v10/{name}summary.json exists: a held-out test runs once (docs/POLICY_V10.md)")
    a = a or arms()
    res = dict(zip(a, evaluate(pool, list(a.values()), split, n, which)))
    with open(OUT / f"{name}episodes.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["controller", "suite", "episode", *KEYS])
        for c, r in res.items():
            for su in which:
                for i, row in enumerate(r[su]):
                    w.writerow([c, su, i, *(round(row[k], 5) for k in KEYS)])
    rng = np.random.default_rng(0)
    out = {"n_per_suite": n, "arms": a, "suites": {}}
    for su in which:
        out["suites"][su] = {c: {"mean": {k: float(np.mean([x[k] for x in r[su]])) for k in KEYS},
                                 "minus": {ref: {k: ci([x[k] - y[k] for x, y in zip(r[su], res[ref][su])], rng) for k in KEYS}
                                           for ref in ("hpa_default", "hpa_tuned", "hpa_tuned/slo", "hpa_per_service/slo", "hpa_custom/slo", "limit_rule/slo") if ref != c and ref in res}}
                             for c, r in res.items()}
        print(f"== {su}")
        for c, v in out["suites"][su].items():
            m = v["mean"]
            print(f"{c:20s} R {m['reward']:8.1f} rh {m['replica_hours']:6.3f} p95 {m['p95_ms']:7.0f} slo {m['slo_violation_s']:6.1f}s "
                  f"fail {m['failure_pct']:5.2f}% events {m['scaling_events']:5.1f}")
    (OUT / f"{name}summary.json").write_text(json.dumps(out, indent=1), encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["tune", "refine", "test", "round3", "test2", "round4", "test3"])
    ap.add_argument("--procs", type=int, default=9)
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(args.procs) as pool:
        {"tune": tune, "refine": refine, "test": test, "round3": round3, "test2": test2, "round4": round4, "test3": test3}[args.stage](pool)
