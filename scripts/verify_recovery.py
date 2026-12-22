#!/usr/bin/env python3
"""
Failure injection against a real Kubernetes API server with real operator and recovery processes.

    python scripts/verify_recovery.py [--out reports/recovery] [--repeats 3] [--default-timing]

Every scenario has its own namespace and they run side by side (about a minute). An observer reads all HPAs every 0.2 s
and records when each is frozen and by which term; from that record alone the script checks that no HPA is ever left
frozen and that a recovered HPA is never frozen again by the old operator. Short timings are used (lease 6 s, grace 2 s);
--default-timing adds one run with the shipped ones. There is no kubelet here: this is not a node-failure test.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from flexascale.k8s import annotations as A  # noqa: E402
from tests import envtest  # noqa: E402

SERVICES = [f"svc-{i}" for i in range(6)]
FLAGS = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


class Scenario:
    def __init__(self, api, prom, out: Path, name: str, lease: float, poll: float, grace: float, replicas: int = 2) -> None:
        self.api, self.prom, self.name, self.ns = api, prom, name, name
        self.lease, self.poll, self.grace = lease, poll, grace
        self.dir = out / "logs" / name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.kube, self.procs, self.obs = api.client(), {}, []
        envtest.create_app(self.kube, name, SERVICES, hpa={s: (1 + i % 2, 6 + i) for i, s in enumerate(SERVICES)})
        policy = {"name": "app", "namespace": name, "mode": "live", "poll_interval_seconds": poll, "lease_seconds": lease,
                  "prometheus_url": prom.url, "slo_latency_ms": None, "cooldown_seconds": 0, "max_replicas": 10,
                  "stale_after_seconds": 120, "controller_rule": {"type": "limit_target", "target": 0.6, "down": 0.05}}
        (self.dir / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
        self.stop_obs = threading.Event()
        self.thread = threading.Thread(target=self._observe, daemon=True)
        self.thread.start()
        for i in range(replicas):
            self.recovery(i)

    def _spawn(self, key: str, args: list) -> None:
        env = {**os.environ, "KUBECONFIG": str(self.api.kubeconfig), "FLEXASCALE_KUBE_CLIENT": "rest", "OMP_NUM_THREADS": "1"}
        log = (self.dir / f"{key}.log").open("w", encoding="utf-8")
        self.procs[key] = psutil.Popen([sys.executable, *args], cwd=ROOT, env=env, stdout=log, stderr=log, **FLAGS)

    def recovery(self, i: int) -> None:
        self._spawn(f"recovery-{i}", ["-m", "flexascale.recovery", "--namespace", self.ns, "--app", "app", "--identity", f"r{i}",
                                      "--grace-seconds", str(self.grace), "--poll-seconds", "0.5", "--leader-lease-seconds", "3", "--port", "0",
                                      "--audit-log", str(self.dir / "recovery_audit.jsonl")])

    def operator(self, key: str = "operator") -> None:
        self._spawn(key, ["scripts/run_operator.py", "--policy", str(self.dir / "policy.json"),
                          "--decision-log", str(self.dir / f"{key}_decisions.jsonl")])

    def _hpas(self):
        out = {}
        for o in self.kube.list_items("hpa", self.ns) or []:
            ann = o["metadata"].get("annotations") or {}
            out[o["metadata"]["name"]] = (A.ORIGINAL_MIN in ann, ann.get(A.OWNER_TOKEN), o["spec"]["minReplicas"], o["spec"]["maxReplicas"])
        return out

    def _observe(self) -> None:
        self_kube_ok = self.kube
        while not self.stop_obs.is_set():
            t = time.time()
            h = self._hpas() if self_kube_ok else {}
            if h:
                self.obs.append((t, h))
            time.sleep(0.2)

    def wait(self, cond, timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if self.obs and cond(self.obs[-1][1]):
                return True
            time.sleep(0.05)
        return False

    def all_frozen(self, timeout=60) -> bool:
        return self.wait(lambda h: all(v[0] for v in h.values()) and len(h) == len(SERVICES), timeout)

    def none_frozen(self, timeout) -> bool:
        return self.wait(lambda h: not any(v[0] for v in h.values()), timeout)

    def audit(self, event=None):
        p = self.dir / "recovery_audit.jsonl"
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []
        return [r for r in rows if event is None or r["event"] == event]

    def kill(self, key: str) -> float:
        """SIGKILL / TerminateProcess: no handler, no hand-back."""
        t = time.time()
        for c in self.procs[key].children(recursive=True):
            c.kill()
        self.procs[key].kill()
        return t

    def tree(self, key):
        return [self.procs[key], *self.procs[key].children(recursive=True)]

    def bounds_ok(self) -> bool:
        want = {f"{s}-hpa": (1 + i % 2, 6 + i) for i, s in enumerate(SERVICES)}
        return {k: (v[2], v[3]) for k, v in self._hpas().items()} == want

    def close(self) -> None:
        for k, p in self.procs.items():
            if p.is_running():
                for q in self.tree(k):
                    try:
                        q.resume()
                        q.kill()
                    except psutil.Error:
                        pass
        self.stop_obs.set()
        self.thread.join(3)
        (self.dir / "hpa_timeline.jsonl").write_text("\n".join(json.dumps([round(t, 3), h]) for t, h in self.obs), encoding="utf-8")

    def result(self, passed: bool, t0=None, **extra):
        done = self.audit("recovery_complete")
        restored = [r["name"] for r in self.audit("restored")]
        r = {"scenario": self.name, "passed": bool(passed), "original_bounds_restored": self.bounds_ok(),
             "restored_exactly_once": sorted(restored) == sorted(f"{s}-hpa" for s in SERVICES),
             "takeovers": len(self.audit("takeover")), **extra}
        after = [d for d in done if t0 and d["ts"] >= t0]
        if after:
            r["fault_to_recovered_s"] = round(after[0]["ts"] - t0, 2)
        if done:
            r["unprotected_s_since_last_renewal"] = done[-1]["unprotected_seconds"]
        r["passed"] = bool(passed and r["original_bounds_restored"])
        return r


def operator_killed(sc):
    sc.operator()
    ok = sc.all_frozen()
    t = sc.kill("operator")
    ok = ok and sc.none_frozen(sc.lease + sc.grace + 15)
    time.sleep(1)
    r = sc.result(ok, t)
    r["passed"] = r["passed"] and r["restored_exactly_once"]
    return r


def operator_and_active_watchdog_killed(sc):
    sc.operator()
    ok = sc.all_frozen()
    active = next(k for k in ("recovery-0", "recovery-1") if any(a["event"] == "became_active" and a["identity"].endswith(k[-1]) for a in sc.audit()))
    t = sc.kill("operator")
    sc.kill(active)
    ok = ok and sc.none_frozen(sc.lease + sc.grace + 20)
    time.sleep(1)
    return sc.result(ok, t, killed_watchdog=active)


def watchdog_killed_operator_alive(sc):
    sc.operator()
    ok = sc.all_frozen()
    sc.kill("recovery-0")
    time.sleep(sc.lease + sc.grace + 4)
    still = all(v[0] for v in sc.obs[-1][1].values())
    took = len(sc.audit("takeover"))
    sc.kill("operator")
    ok2 = sc.none_frozen(sc.lease + sc.grace + 15)
    return sc.result(ok and still and took == 0 and ok2, operator_undisturbed=still and took == 0)


def paused_operator_resumes(sc):
    """A process frozen past its lease (GC pause, node partition) wakes up after recovery: it must not write as the old owner."""
    sc.operator()
    ok = sc.all_frozen()
    old = {v[1] for v in sc.obs[-1][1].values()}
    t = time.time()
    for p in sc.tree("operator"):
        p.suspend()
    ok = ok and sc.none_frozen(sc.lease + sc.grace + 15)
    t_rec = time.time()
    for p in reversed(sc.tree("operator")):
        p.resume()
    back = sc.all_frozen(30)  # it may come back, but only as a new term
    after = {v[1] for ts, h in sc.obs if ts > t_rec for v in h.values() if v[0]}
    sc.kill("operator")
    ok2 = sc.none_frozen(sc.lease + sc.grace + 15)
    return sc.result(ok and back and ok2 and not (after & old), t, stale_token_reused=bool(after & old), old_term=sorted(old), new_term=sorted(after))


def replacement_operator(sc):
    """The operator dies and its replacement starts at once: either it or recovery restores, and control ends with one owner."""
    sc.operator()
    ok = sc.all_frozen()
    old = {v[1] for v in sc.obs[-1][1].values()}
    t = sc.kill("operator")
    sc.operator("operator2")
    ok = ok and sc.wait(lambda h: all(v[0] and v[1] not in old for v in h.values()), sc.lease + sc.grace + 40)
    new = {v[1] for v in sc.obs[-1][1].values()}
    t2 = time.time()
    sc.kill("operator2")
    ok2 = sc.none_frozen(sc.lease + sc.grace + 15)
    return sc.result(ok and ok2 and len(new) == 1, new_owner_after_s=round(t2 - t, 2))


def nothing_deployed_to_recover(sc):
    """All watchdogs down: HPAs stay frozen (the failure this service exists for); a late watchdog still repairs it."""
    sc.kill("recovery-0"), sc.kill("recovery-1")
    sc.operator()
    ok = sc.all_frozen()
    sc.kill("operator")
    time.sleep(sc.lease + sc.grace + 3)
    stayed = all(v[0] for v in sc.obs[-1][1].values())
    t = time.time()
    sc.recovery(2)
    ok2 = sc.none_frozen(sc.lease + sc.grace + 20)
    return sc.result(ok and stayed and ok2, t, frozen_without_watchdog=stayed)


def api_outage(out, prom, lease, poll, grace):
    """The API server is down longer than the lease. Nobody may treat that as the operator's death."""
    api = envtest.ApiServer().start()
    sc = None
    try:
        sc = Scenario(api, prom, out, "api-outage", lease, poll, grace)
        sc.operator()
        ok = sc.all_frozen()
        api.stop_api()
        time.sleep(lease + grace + 2)
        t_up = time.time()
        api.start_api()
        time.sleep(lease + grace + 3)
        takeovers = len(sc.audit("takeover"))
        settled = sc.all_frozen(20)
        t = sc.kill("operator")
        ok2 = sc.none_frozen(lease + grace + 15)
        r = sc.result(ok and settled and ok2 and takeovers == 0, t, takeovers_caused_by_outage=takeovers, outage_s=lease + grace + 2)
        return r
    finally:
        if sc:
            sc.close()
        api.stop()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="reports/recovery")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--default-timing", action="store_true")
    a = ap.parse_args()
    out = ROOT / a.out
    out.mkdir(parents=True, exist_ok=True)
    for f in (out / "logs").rglob("*") if (out / "logs").exists() else []:
        if f.is_file():
            f.unlink()  # this script's own logs of the previous run
    prom = envtest.StubPrometheus()
    for s in SERVICES:
        prom.set(s, cpu=0.12)
    api = envtest.ApiServer().start()
    lease, poll, grace = 6, 1.5, 2
    jobs = []

    def job(fn, name, timing=(lease, poll, grace)):
        def run():
            sc = Scenario(api, prom, out, name, *timing)
            try:
                return fn(sc)
            except Exception as exc:
                return {"scenario": name, "passed": False, "error": f"{type(exc).__name__}: {exc}"}
            finally:
                sc.close()
        return run

    for i in range(a.repeats):
        jobs.append(job(operator_killed, f"operator-killed-{i + 1}"))
    for fn, name in ((operator_and_active_watchdog_killed, "operator-and-watchdog-killed"), (watchdog_killed_operator_alive, "watchdog-killed"),
                     (paused_operator_resumes, "paused-operator"), (replacement_operator, "replacement-operator"),
                     (nothing_deployed_to_recover, "all-watchdogs-down")):
        jobs.append(job(fn, name))
    if a.default_timing:
        jobs.append(job(operator_killed, "operator-killed-default-timing", (30, 10, 5)))
    jobs.append(lambda: api_outage(out, prom, lease, poll, grace))
    started = time.time()
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:  # each scenario runs three Python processes
            results = list(ex.map(lambda f: f(), jobs))
    finally:
        api.stop()
        prom.stop()
    times = [r["fault_to_recovered_s"] for r in results if r["scenario"].startswith("operator-killed-") and "default" not in r["scenario"] and "fault_to_recovered_s" in r]
    summary = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "environment": "envtest: real kube-apiserver v1.31 + etcd, no kubelet or HPA controller",
               "timing": {"lease_s": lease, "operator_poll_s": poll, "grace_s": grace}, "wall_s": round(time.time() - started, 1),
               "operator_kill_recovery_s": {"n": len(times), "median": statistics.median(times) if times else None, "max": max(times, default=None)},
               "all_passed": all(r["passed"] for r in results), "results": results}
    (out / "recovery_verification.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
