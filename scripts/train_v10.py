#!/usr/bin/env python3
"""
Train the v10 graph policy on the v10 training suites (docs/POLICY_V10.md): the v7 network, features and per-service PPO,
warm-started from the tuned CPU-limit rule, on blocking and database-bound services with injected faults.

The reward weights SLO violation more than v7 did (``--slo-weight``), because the question is cost at an unchanged SLO.
Checkpoints are selected by cost at SLO on the validation split. CPU only, 2 threads.

    python scripts/train_v10.py --seed 1 --steps 1500000     # -> models/flexascale_v10/s1/, reports/v10/rl_s1.json
    python scripts/train_v10.py --select                     # best seed on validation -> reports/v10/rl_v10.json
"""
from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "2")

import argparse  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

import benchmark_v10 as B  # noqa: E402
from flexascale.rl import features_v3 as fv  # noqa: E402
from flexascale.simulator import suites_v10 as suites  # noqa: E402
from flexascale.simulator.twin import TwinSim  # noqa: E402
from flexascale.simulator.twin_control import SYNC_TICKS_OPERATOR, V7_GUARDS, OperatorLoop, limit_target_policy  # noqa: E402
from flexascale.simulator.twin_env import N_MAX, RewardConfig, TwinAgentsVecEnv, TwinEnv  # noqa: E402

MODELS, REPORT = ROOT / "models" / "flexascale_v10", ROOT / "reports" / "v10"
N_TRAIN = 4000
"""Training episodes per suite: seeds 100000 + suite offset + [0, 4000); disjoint from validation and test."""


class SuiteEnv(TwinEnv):
    def reset(self, *, seed=None, options=None):
        if seed is not None:
            self.rng = np.random.default_rng(seed)
        suite = B.SUITES[int(self.rng.choice(3, p=[0.25, 0.35, 0.4]))]
        self.app, wl, self.fault, sim_seed = suites.episode(suite, "train", int(self.rng.integers(N_TRAIN)))
        self.wl, self.sim = wl, TwinSim(self.app, wl, seed=sim_seed)
        self.loop = OperatorLoop(lambda *a: None, self.guards)
        self.loop.reset(self.sim)
        self.tracker = fv.FeatureTracker(self.app.names, max_replicas=int(max(s.max_replicas for s in self.app.services)))
        self.floor = np.array([s.min_replicas for s in self.app.services])
        step = self.sim.step

        def faulty_step():
            f, t = self.fault, self.sim.t
            self.sim.capacity_scale = {f[2]: f[3]} if f and f[0] <= t < f[1] else {}
            return step()
        self.sim.step = faulty_step
        for _ in range(SYNC_TICKS_OPERATOR):
            self.sim.step()
        return self._obs(), {"workload": wl.name, "app": self.app.name}


def train(seed: int, steps: int, slo_weight: float, bc_episodes: int) -> None:
    import torch
    from stable_baselines3 import PPO
    from stable_baselines3.common.callbacks import BaseCallback
    from stable_baselines3.common.policies import ActorCriticPolicy
    from train_v7 import FINETUNE_KW, FOCAL_PPO_KW, ModelPolicy

    from flexascale.rl.graph_policy import GraphFocalExtractor
    from flexascale.rl.imitation_v7 import warm_start_focal

    torch.set_num_threads(2)
    out = MODELS / f"s{seed}"
    out.mkdir(parents=True, exist_ok=True)
    cfg = RewardConfig(slo=slo_weight)
    app, cal = suites.shop("v9")
    rule = json.loads((REPORT / "tuning.json").read_text(encoding="utf-8"))["families"]["limit_rule"]["selected"]["cost_at_slo"]["params"]
    venv = TwinAgentsVecEnv(app, cal, n_sims=4, n_max=N_MAX, reward=cfg, seed=seed)
    venv.envs = [SuiteEnv(app, cal, n_max=N_MAX, reward=cfg, seed=seed * 1000 + k) for k in range(4)]
    model = PPO(ActorCriticPolicy, venv, seed=seed, verbose=0, device="cpu",
                policy_kwargs={"features_extractor_class": GraphFocalExtractor,
                               "features_extractor_kwargs": {"n_max": N_MAX, "hidden": 64, "rounds": 2, "use_graph": True},
                               "net_arch": {"pi": [64], "vf": [64]}, "ortho_init": False}, **{**FOCAL_PPO_KW, **FINETUNE_KW})
    t0 = time.time()
    bc = warm_start_focal(model, lambda sd: SuiteEnv(app, cal, n_max=N_MAX, reward=cfg, seed=sd), limit_target_policy(rule["up"], rule["down"]),
                          episodes=bc_episodes, epochs=10, seed=seed * 7919, target=rule["up"], down=rule["down"])
    print(f"warm start {time.time() - t0:.0f}s {bc}", flush=True)
    n_val = 20
    ref = {su: B.job(({"family": "hpa_default"}, su, "val", range(n_val))) for su in B.SUITES}
    hist, best = [], [1e9]

    def evaluate(step):
        torch.set_num_threads(1)
        res = {}
        for su in B.SUITES:
            res[su] = []
            for i in range(n_val):
                sim = suites.run(OperatorLoop(ModelPolicy(model), V7_GUARDS), suites.episode(su, "val", i))
                s = sim.summary()
                res[su].append({"replica_hours": s["replica_hours"], "slo_violation_s": s["slo_violation_s"]})
        torch.set_num_threads(2)
        c = B.cost_at_slo(res, ref)
        row = {"steps": step, "cost_at_slo": c, **{su: {k: float(np.mean([r[k] for r in v])) for k in v[0]} for su, v in res.items()}}
        hist.append(row)
        if c < best[0]:
            best[0] = c
            model.save(out / "best_model")
        print(f"{time.time() - t0:6.0f}s {step:8d} cost at SLO {c:.3f} (best {best[0]:.3f})", flush=True)
        (REPORT / f"rl_s{seed}.json").write_text(json.dumps({"seed": seed, "slo_weight": slo_weight, "warm_start": rule, "history": hist}, indent=1), encoding="utf-8")

    class Eval(BaseCallback):
        nxt = steps // 8

        def _on_step(self):
            if self.num_timesteps >= self.nxt:
                self.nxt += steps // 8
                evaluate(self.num_timesteps)
            return True
    evaluate(0)
    model.learn(steps, callback=Eval())


def select() -> None:
    rows = {p.stem[4:]: json.loads(p.read_text(encoding="utf-8")) for p in REPORT.glob("rl_s*.json")}
    best = min(rows, key=lambda k: min(h["cost_at_slo"] for h in rows[k]["history"]))
    out = {"selected": f"models/flexascale_v10/s{best}/best_model.zip" if not best.startswith("s") else f"models/flexascale_v10/{best}/best_model.zip",
           "validation": {k: min(v["history"], key=lambda h: h["cost_at_slo"]) for k, v in rows.items()}}
    (REPORT / "rl_v10.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--steps", type=int, default=1_500_000)
    ap.add_argument("--slo-weight", type=float, default=30.0)
    ap.add_argument("--bc-episodes", type=int, default=250)
    ap.add_argument("--select", action="store_true")
    a = ap.parse_args()
    select() if a.select else train(a.seed, a.steps, a.slo_weight, a.bc_episodes)
