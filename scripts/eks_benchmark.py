#!/usr/bin/env python3
"""
Paired live benchmark on a running cluster (EKS, or local through scripts/windows/local.ps1): Locust runs in the cluster, numbers come from Prometheus and Locust.

    python scripts/eks_benchmark.py plan                         # print the run order and the time it takes
    python scripts/eks_benchmark.py run --prometheus http://localhost:9090 --context-contains flexascale-bench
    python scripts/eks_benchmark.py report

Every repeat is a block with each controller once, in random order, for each scenario; differences are paired by block.
Failed and invalid runs stay in the results with their reason. Not yet run on any cluster.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import random
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import requests

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "eks"
NS = "flexascale-apps"
CONTROLLERS = {  # policy mode, auto, HPA CPU target, HPA scale-down window
    "hpa_default": ("observe", False, 70, 300), "hpa_tuned": ("observe", False, 350, 60),
    "flexascale": ("live", False, 70, 300), "auto": ("live", True, 70, 300)}
SCENARIOS = ("steady_browsing", "gradual_ramp", "flash_sale", "checkout_heavy", "traffic_drop", "payment_degradation")


def sh(*args, check=True, stdin=None):
    r = subprocess.run(args, capture_output=True, text=True, input=stdin, cwd=ROOT)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(args[:4])}: {r.stderr.strip()[:400]}")
    return r.stdout


def order(a):
    rng, runs = random.Random(a.seed), []
    for rep in range(a.repeats):
        for sc in a.scenarios:
            block = list(a.controllers)
            rng.shuffle(block)
            runs += [{"block": f"{sc}-{rep}", "scenario": sc, "controller": c} for c in block]
    return runs


def set_controller(name):
    mode, auto, target, window = CONTROLLERS[name]
    sh("helm", "upgrade", "flexascale", "helm/flexascale", "-n", "flexascale-system", "--reuse-values", "--set", f"policy.mode={mode},operator.auto={str(auto).lower()}", "--wait")
    patch = {"spec": {"metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": target}}}],
                      "behavior": {"scaleDown": {"stabilizationWindowSeconds": window}}}}
    for h in sh("kubectl", "get", "hpa", "-n", NS, "-o", "name").split():
        sh("kubectl", "patch", h, "-n", NS, "--type=merge", "-p", json.dumps(patch))


def settled(timeout=900):
    """No load, every Deployment back at one ready replica."""
    end = time.time() + timeout
    while time.time() < end:
        d = json.loads(sh("kubectl", "get", "deploy", "-n", NS, "-o", "json"))["items"]
        if all(x["spec"]["replicas"] == 1 and x["status"].get("readyReplicas") == 1 for x in d):
            return True
        time.sleep(10)
    return False


def integral(prom, q, t0, t1, step=5):
    """Integral over time of a PromQL sum, in hours; None without data for the whole run."""
    r = requests.get(f"{prom}/api/v1/query_range", params={"query": q, "start": t0, "end": t1, "step": step}, timeout=30).json()
    res = r.get("data", {}).get("result", [])
    if not res:
        return None
    v = [float(x[1]) for x in res[0]["values"]]
    return sum(v) * step / 3600.0 if len(v) >= 0.95 * (t1 - t0) / step else None


def parse_locust(log, slo_ms):
    stats = log.split("===STATS===")[1].split("===HISTORY===")[0].strip()
    hist = log.split("===HISTORY===")[1].split("===END===")[0].strip()
    total = next(r for r in csv.DictReader(io.StringIO(stats)) if r["Name"] == "Aggregated")
    h = [r for r in csv.DictReader(io.StringIO(hist)) if r["Name"] == "Aggregated" and r["95%"] not in ("N/A", "")]
    n = int(total["Request Count"])
    return {"requests": n, "failure_pct": 100.0 * int(total["Failure Count"]) / max(1, n), "throughput_rps": float(total["Requests/s"]),
            "p95_ms": float(total["95%"]), "p99_ms": float(total["99%"]), "slo_violation_s": float(sum(float(r["95%"]) > slo_ms for r in h))}


def one(run, a, idx):
    set_controller(run["controller"])
    if not settled():
        return {**run, "valid": False, "reason": "replicas did not settle at the minimum before the run"}
    name = f"locust-{int(time.time())}-{idx}"
    text = (ROOT / "deploy" / "eks" / "locust-job.template.yaml").read_text(encoding="utf-8")
    for k, v in {"NAME": name, "SCENARIO": run["scenario"], "USERS": a.users, "DURATION": a.duration}.items():
        text = text.replace(f"__{k}__", str(v))
    sh("kubectl", "apply", "-f", "-", stdin=text)
    sh("kubectl", "wait", "--for=condition=Ready", "pod", "-l", f"job-name={name}", "-n", "flexascale-load", "--timeout=180s")
    t0, end = time.time(), time.time() + a.duration + 300
    cond = {}
    while time.time() < end and not cond:
        time.sleep(5)
        cond = {c["type"] for c in json.loads(sh("kubectl", "get", "job", name, "-n", "flexascale-load", "-o", "json"))["status"].get("conditions", [])}
    t1 = min(time.time(), t0 + a.duration)
    log = sh("kubectl", "logs", f"job/{name}", "-n", "flexascale-load", "--tail=-1")
    (OUT / "logs").mkdir(parents=True, exist_ok=True)
    (OUT / "logs" / f"{name}.log").write_text(log, encoding="utf-8")
    row = {**run, "job": name, "t0": t0, "t1": t1, **parse_locust(log, a.slo_ms)}
    pods = f'namespace="{NS}"'
    row["replica_hours"] = integral(a.prometheus, f"sum(kube_deployment_status_replicas_ready{{{pods}}})", t0, t1)
    row["cpu_core_hours"] = integral(a.prometheus, f'sum(rate(container_cpu_usage_seconds_total{{{pods},container!=""}}[1m]))', t0, t1)
    row["memory_gib_hours"] = integral(a.prometheus, f'sum(container_memory_working_set_bytes{{{pods},container!=""}}) / 2^30', t0, t1)
    row["app_nodes_in_use_hours"] = integral(a.prometheus, f'count(count by (node) (kube_pod_info{{{pods}}}))', t0, t1)
    row["controller_cpu_core_hours"] = integral(a.prometheus, 'sum(rate(container_cpu_usage_seconds_total{namespace="flexascale-system",container!=""}[1m]))', t0, t1)
    row["valid"] = row["replica_hours"] is not None
    if not row["valid"]:
        row["reason"] = "Prometheus had no complete replica series"
    return row


def report():
    rows = [json.loads(x) for x in (OUT / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
    ok, rng, out = [r for r in rows if r.get("valid")], np.random.default_rng(0), {"runs": len(rows), "invalid": [r for r in rows if not r.get("valid")], "vs": {}}
    by = {(r["block"], r["controller"]): r for r in ok}
    for ref in ("hpa_default", "hpa_tuned"):
        for c in sorted({r["controller"] for r in ok} - {ref}):
            for k in ("replica_hours", "slo_violation_s", "p95_ms", "p99_ms", "failure_pct", "app_nodes_in_use_hours"):
                d = np.array([by[b, c][k] - by[b, ref][k] for b in {r["block"] for r in ok} if (b, c) in by and (b, ref) in by and by[b, c].get(k) is not None and by[b, ref].get(k) is not None])
                if len(d) >= 3:
                    m = d[rng.integers(0, len(d), (5000, len(d)))].mean(1)
                    out["vs"].setdefault(ref, {}).setdefault(c, {})[k] = {"n": len(d), "mean": float(d.mean()), "ci95": [float(np.percentile(m, 2.5)), float(np.percentile(m, 97.5))]}
    (OUT / "summary.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(json.dumps(out, indent=1))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["plan", "run", "report"])
    ap.add_argument("--controllers", nargs="+", default=list(CONTROLLERS), choices=list(CONTROLLERS))
    ap.add_argument("--scenarios", nargs="+", default=list(SCENARIOS), choices=SCENARIOS)
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--users", type=int, default=100)
    ap.add_argument("--duration", type=int, default=600)
    ap.add_argument("--slo-ms", type=float, default=1000)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--prometheus", default="http://localhost:9090")
    ap.add_argument("--context-contains", default="flexascale-bench")
    ap.add_argument("--out", default="reports/eks", help="result folder, relative to the repository")
    a = ap.parse_args()
    global OUT
    OUT = ROOT / a.out
    if a.action == "report":
        return report()
    runs = order(a)
    if a.action == "plan":
        for r in runs[:12]:
            print(f"{r['block']:24s} {r['controller']}")
        print(f"... {len(runs)} runs of {a.duration} s, about {len(runs) * (a.duration + 420) / 3600:.0f} h including settling")
        return 0
    ctx = sh("kubectl", "config", "current-context").strip()
    if a.context_contains not in ctx:
        sys.exit(f"kubectl points at '{ctx}': refusing to run")
    OUT.mkdir(parents=True, exist_ok=True)
    sh("kubectl", "apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "flexascale-load"}}))
    sh("kubectl", "apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "locust-scripts", "namespace": "flexascale-load"},
        "data": {f: (ROOT / "load-testing" / f).read_text(encoding="utf-8") for f in ("scenarios.py", "locustfile.py")}}))
    path = OUT / "runs.jsonl"
    done = {(r["block"], r["controller"]) for r in map(json.loads, path.read_text(encoding="utf-8").splitlines())} if path.exists() else set()
    for i, r in enumerate(runs):
        if (r["block"], r["controller"]) in done:
            continue
        try:
            row = one(r, a, i)
        except Exception as exc:
            row = {**r, "valid": False, "reason": f"{type(exc).__name__}: {exc}"}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        print(i + 1, "/", len(runs), row.get("controller"), row.get("scenario"), "ok" if row["valid"] else row["reason"], flush=True)


if __name__ == "__main__":
    sys.exit(main())
