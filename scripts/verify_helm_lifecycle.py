#!/usr/bin/env python3
"""
Install, go live, break, upgrade, roll back and uninstall the Helm chart against a real Kubernetes API server.

    python scripts/verify_helm_lifecycle.py            # about a minute -> reports/helm/lifecycle.json

``helm`` itself does every change. Pods run as local processes with their ServiceAccount's own token (tests/podrunner.py),
so arguments, policy, hooks and RBAC are tested; container images, scheduling and kubelet probes are not.
The application is called 'orders' with invented service names: nothing here depends on the bundled shop.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
from flexascale.k8s import annotations as A  # noqa: E402
from tests import envtest  # noqa: E402
from tests.podrunner import PodRunner  # noqa: E402

HELM = str(envtest.BIN / f"helm{envtest.EXE}")
NS, APP, SERVICES = "scaler", "orders-prod", ["edge", "billing", "stock"]
results = []


def check(name, ok, **info):
    results.append({"check": name, "passed": bool(ok), **info})
    print(("PASS " if ok else "FAIL ") + name, info or "", flush=True)


def wait(cond, timeout=60.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.25)
    return False


def main() -> int:
    t0 = time.time()
    prom, api = envtest.StubPrometheus(), envtest.ApiServer().start()
    kube, tmp = api.client(), Path(tempfile.mkdtemp(prefix="flexascale-helm-"))
    for s in SERVICES:
        prom.set(s, cpu=0.1)
    envtest.create_app(kube, APP, SERVICES, hpa={"edge": (2, 9), "billing": (1, 4), "stock": (1, 6)})
    kube.create({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS, "namespace": ""}})
    run = PodRunner(api, NS, tmp)
    env = {**os.environ, "KUBECONFIG": str(api.kubeconfig), "HELM_CACHE_HOME": str(tmp / "hc"), "HELM_CONFIG_HOME": str(tmp / "hg"), "HELM_DATA_HOME": str(tmp / "hd")}

    def helm(*args):
        r = subprocess.run([HELM, *args, "-n", NS], capture_output=True, text=True, env=env, timeout=150)
        return r.returncode, (r.stdout + r.stderr).strip()

    sets = ["--set", f"policy.name=orders,policy.namespace={APP},policy.prometheus_url={prom.url},policy.poll_interval_seconds=1.5,"
            "policy.lease_seconds=6,recovery.graceSeconds=2,recovery.pollSeconds=0.5,recovery.leaderLeaseSeconds=3"]

    def bounds():
        return {o["spec"]["scaleTargetRef"]["name"]: (o["spec"]["minReplicas"], o["spec"]["maxReplicas"],
                                                      (o["metadata"].get("annotations") or {}).get(A.FROZEN_BY)) for o in kube.list_items("hpa", APP)}
    original = {"edge": (2, 9, None), "billing": (1, 4, None), "stock": (1, 6, None)}
    frozen = lambda: all(v[2] == "flexascale-orders" for v in bounds().values())

    def can(sa, verb, group, res, ns, name="", sub=""):
        r = kube.request("POST", "/apis/authorization.k8s.io/v1/subjectaccessreviews", {
            "apiVersion": "authorization.k8s.io/v1", "kind": "SubjectAccessReview", "spec": {
                "user": f"system:serviceaccount:{NS}:{sa}", "groups": ["system:serviceaccounts"],
                "resourceAttributes": {"verb": verb, "group": group, "resource": res, "namespace": ns, "name": name, "subresource": sub}}})
        return r.json()["status"]["allowed"]
    try:
        rc, out = helm("install", "fs", "helm/flexascale")
        check("install without the required values is refused", rc != 0 and "policy.name" in out)
        rc, out = helm("install", "fs", "helm/flexascale", *sets)
        check("install in observe mode", rc == 0, detail=out.splitlines()[0] if rc == 0 else out[-300:])
        ok = wait(lambda: run.get("operator", "/readyz")[0] == 200)
        st = json.loads(run.get("operator", "/status")[1] or "{}")
        check("observe: operator is ready and sees every service", ok and st.get("services") == sorted(SERVICES))
        time.sleep(4)
        check("observe: nothing is changed", bounds() == original and not run.of("recovery"))
        check("observe: the operator's account cannot write", not any([
            can("fs-operator", "patch", "autoscaling", "horizontalpodautoscalers", APP), can("fs-operator", "patch", "apps", "deployments", APP),
            can("fs-operator", "patch", "apps", "deployments", APP, sub="scale"), can("fs-operator", "update", "coordination.k8s.io", "leases", APP, "flexascale-orders")]))

        rc, out = helm("upgrade", "fs", "helm/flexascale", *sets, "--set", "policy.mode=live")
        check("upgrade to live", rc == 0, detail="" if rc == 0 else out[-300:])
        ok = wait(frozen)
        check("live: every HPA is owned by FlexaScale", ok, seen=bounds())
        check("live: two recovery replicas, one active", wait(lambda: len(run.of("recovery")) == 2 and sorted(
            json.loads(run.get("recovery", "/status", i)[1] or "{}").get("active", None) is True for i in (0, 1)) == [False, True], 20))
        secrets = [can(sa, "get", "", "secrets", ns) for sa in ("fs-operator", "fs-recovery") for ns in (APP, NS)]
        elsewhere = [can(sa, v, "apps", "deployments", "default") for sa in ("fs-operator", "fs-recovery") for v in ("get", "patch")]
        other = [can(sa, "update", "coordination.k8s.io", "leases", APP, "another-controller") for sa in ("fs-operator", "fs-recovery")]
        dele = [can(sa, "delete", g, r, APP) for sa in ("fs-operator", "fs-recovery") for g, r in (("apps", "deployments"), ("autoscaling", "horizontalpodautoscalers"))]
        check("live: no access to secrets, other namespaces, other leases, or delete", not any(secrets + elsewhere + other + dele))

        t, was = time.time(), frozen()
        run.kill("operator")
        ok = was and wait(lambda: bounds() == original, 25)
        check("operator killed: recovery restores every HPA (chart's own RBAC)", ok, seconds=round(time.time() - t, 1))
        ev = kube.list_items("event", APP) or []
        check("recovery wrote Kubernetes events", any(e["reason"] == "FlexaScaleRecovered" for e in ev))
        # the kubelet would restart the pod; the runner does it when the process is gone
        for key in [k for k, p in run.pods.items() if p["component"] == "operator"]:
            run._terminate(key)
        check("restarted operator takes over again as a new term", wait(frozen, 40))

        rc, out = helm("upgrade", "fs", "helm/flexascale", *sets, "--set", "policy.mode=live,operator.auto=true")
        ok = rc == 0 and wait(lambda: json.loads(run.get("operator", "/status")[1] or "{}").get("auto") is True, 40)
        check("upgrade to Auto mode", ok, detail="" if rc == 0 else out[-300:])
        rc, out = helm("rollback", "fs", "1")
        check("rollback to observe hands everything back", rc == 0 and bounds() == original, detail="" if rc == 0 else out[-300:])

        rc, _ = helm("upgrade", "fs", "helm/flexascale", *sets, "--set", "policy.mode=live")
        ok = rc == 0 and wait(frozen, 40)
        rc, out = helm("uninstall", "fs")
        left = [k for k in ("deployment", "configmap", "service") for o in (kube.list_items(k, NS) or []) if o["metadata"]["name"].startswith("fs-")]
        check("uninstall while live leaves the application as it was", ok and rc == 0 and bounds() == original and not left, seen=bounds(), detail="" if rc == 0 else out[-300:])
        clean = [json.loads(line) for f in tmp.glob("fs-operator*/logs/decisions.jsonl") for line in f.read_text(encoding="utf-8").splitlines()
                 if "operator_shutdown" in line]
        # Two stops had frozen HPAs (Auto was rolled back before it owned a service).
        check("every Helm change stopped the operator cleanly, and the operator itself restored the HPAs", not run.killed and
              sum(len(e["restored_hpas"]) == 3 for e in clean) >= 2, killed=run.killed, shutdowns=[len(e["restored_hpas"]) for e in clean])
        reps = {d["metadata"]["name"]: d["spec"]["replicas"] for d in kube.list_items("deployment", APP)}
        check("the application's Deployments still exist", sorted(reps) == sorted(SERVICES), replicas=reps)
    finally:
        run.close()
        api.stop()
        prom.stop()
    out = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "environment": "helm v3.16 against a real kube-apiserver v1.31 (envtest); pods as local processes",
           "not_verified": ["container images", "scheduling and anti-affinity", "kubelet probes", "node failure"],
           "wall_s": round(time.time() - t0, 1), "all_passed": all(r["passed"] for r in results), "checks": results}
    (ROOT / "reports" / "helm").mkdir(parents=True, exist_ok=True)
    (ROOT / "reports" / "helm" / "lifecycle.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print("wall", out["wall_s"], "s; logs in", tmp)
    return 0 if out["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
