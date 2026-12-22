#!/usr/bin/env python3
"""
What the controller itself costs: time per control step, CPU and memory, against a real API server.

    python scripts/measure_overhead.py      # -> reports/v10/overhead.json (about a minute)

16 services, hybrid rule and discovery, observe mode; once with the REST client and once through kubectl. Prometheus is a
local stub, so real query time is not included.
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
from tests import envtest  # noqa: E402

CHILD = r"""
import json, sys, time, psutil
from flexascale.config.app_policy import AppPolicy
from flexascale.operator.app_operator import AppOperator
from pathlib import Path
op = AppOperator(AppPolicy.load(sys.argv[1]), decision_log=Path(sys.argv[2]))
p, times = psutil.Process(), []
op.step()
c0, t0 = p.cpu_times(), time.perf_counter()
for _ in range(int(sys.argv[3])):
    t = time.perf_counter(); op.step(); times.append(time.perf_counter() - t)
c1 = p.cpu_times()
print("RESULT" + json.dumps({"times": times, "cpu_s": c1.user + c1.system - c0.user - c0.system, "rss_mib": p.memory_info().rss / 2**20, "torch": "torch" in sys.modules}))
"""


def main() -> int:
    api, prom = envtest.ApiServer().start(), envtest.StubPrometheus()
    out = ROOT / "reports" / "v10"
    try:
        names = [f"svc-{i:02d}" for i in range(16)]
        for i, s in enumerate(names):
            prom.set(s, cpu=0.03 + 0.01 * i)
        envtest.create_app(api.client(), "overhead", names)
        res = {}
        for client, steps in (("rest", 30), ("kubectl", 8)):
            pol = api.dir / "p.json"
            pol.write_text(json.dumps({"name": "o", "namespace": "overhead", "mode": "observe", "prometheus_url": prom.url,
                                       "controller_rule": {"type": "hybrid"}, "discovery": {"enabled": True, "refresh_seconds": 1}}), encoding="utf-8")
            env = {**os.environ, "KUBECONFIG": str(api.kubeconfig), "FLEXASCALE_KUBE_CLIENT": client, "PYTHONPATH": str(ROOT / "src"),
                   "PATH": os.environ["PATH"] + os.pathsep + str(envtest.BIN)}
            r = subprocess.run([sys.executable, "-c", CHILD, str(pol), str(api.dir / f"{client}.jsonl"), str(steps)], env=env, cwd=ROOT, capture_output=True, text=True, timeout=120)
            if "RESULT" not in r.stdout:
                raise RuntimeError(r.stderr[-1500:])
            d = json.loads(r.stdout.split("RESULT")[1])
            t = sorted(d["times"])
            res[client] = {"steps": steps, "step_ms_median": round(1000 * statistics.median(t), 1), "step_ms_max": round(1000 * t[-1], 1),
                           "cpu_ms_per_step": round(1000 * d["cpu_s"] / steps, 1), "cpu_cores_at_10s_interval": round(d["cpu_s"] / steps / 10, 5),
                           "rss_mib": round(d["rss_mib"]), "pytorch_loaded": d["torch"]}
    finally:
        api.stop()
        prom.stop()
    doc = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "services": 16, "environment": "envtest API server and stub Prometheus on the same laptop; other work was running", "clients": res,
           "note": "kubectl's own CPU time is in child processes and not counted in cpu_ms_per_step"}
    (out / "overhead.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
    print(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
