#!/usr/bin/env python3
"""Local checks of the EKS files; no AWS access. ``--images`` lists name|tag|dockerfile|context for eks.ps1."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
HELM = next((str(p) for p in (ROOT / ".tools" / "bin" / "helm.exe", ROOT / ".tools" / "bin" / "helm") if p.is_file()), "helm")
POOL = "flexascale.io/pool"
REG = "111122223333.dkr.ecr.us-east-1.amazonaws.com/flexascale"


def images():
    v = yaml.safe_load((ROOT / "charts" / "shopping-app" / "values.yaml").read_text(encoding="utf-8"))
    for s in v["services"].values():
        ctx = "apps/shopping-frontend" if s["name"] == "shopping-frontend" else f"apps/services/{s['name']}"
        yield s["image"]["repository"], str(s["image"]["tag"]), f"{ctx}/Dockerfile", ctx
    tag = yaml.safe_load((ROOT / "helm" / "flexascale" / "Chart.yaml").read_text(encoding="utf-8"))["appVersion"]
    yield "flexascale", tag, "deploy/flexascale/Dockerfile", "."
    yield "flexascale-recovery", tag, "deploy/recovery/Dockerfile", "."


def render(chart, *args):
    r = subprocess.run([HELM, "template", "x", str(ROOT / chart), *args], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise SystemExit(f"helm template {chart}: {r.stderr}")
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def pod_specs(docs):
    return {d["metadata"]["name"]: d["spec"]["template"]["spec"] for d in docs if d["kind"] in ("Deployment", "Job")}


def check(cluster_file):
    c = yaml.safe_load(Path(cluster_file).read_text(encoding="utf-8"))
    groups = {g["labels"][POOL]: g for g in c["managedNodeGroups"]}
    errors = []

    def need(ok, msg):
        print(("OK   " if ok else "FAIL ") + msg)
        if not ok:
            errors.append(msg)

    need(set(groups) == {"app", "infra", "load"} and "taints" not in groups["app"], "three pools; the application pool has no taint")
    need(all(g["minSize"] <= g["desiredCapacity"] <= g["maxSize"] for g in groups.values()), "node counts are consistent")

    def fits(spec, pool):
        taints = [(t["key"], t["value"], t["effect"]) for t in groups[pool].get("taints", [])]
        tol = [(t.get("key"), t.get("value"), t.get("effect")) for t in spec.get("tolerations") or []]
        return all(t in tol for t in taints) and (spec.get("nodeSelector") or {}).items() <= groups[pool]["labels"].items()

    shop = pod_specs(render("charts/shopping-app", "--set", f"global.imageRegistry={REG},ingress.enabled=false,postgresql.persistence.storageClass=gp3,postgresql.persistence.subPath=pgdata"))
    need(len(shop) == 18 and all(fits(s, "app") and not fits(s, "infra") and not fits(s, "load") for s in shop.values()), "the shop (18 Deployments) can run only on the application pool")
    pushed = {f"{REG}/{n}:{t}" for n, t, _, _ in images()}
    used = {k["image"] for n, s in shop.items() for k in s["containers"] if n != "postgres"}
    fs = pod_specs(render("helm/flexascale", "-f", str(ROOT / "helm/flexascale/values-shop.yaml"), "-f", str(ROOT / "helm/flexascale/values-eks.yaml"), "--set", f"image.registry={REG},policy.mode=live"))
    used |= {k["image"] for s in fs.values() for k in s["containers"]}
    need(used <= pushed, "every image used is one that the images step pushes" + ("" if used <= pushed else f": missing {sorted(used - pushed)}"))
    need(all((ROOT / f).is_file() for _, _, f, _ in images()), "every Dockerfile exists")
    need(all(fits(s, "infra") and s.get("nodeSelector") for n, s in fs.items() if not n.endswith("handback")), "operator and recovery run on the infra pool")
    rec = fs["x-recovery"]
    need("requiredDuringSchedulingIgnoredDuringExecution" in rec["affinity"]["podAntiAffinity"], "recovery replicas never share a node")
    job = yaml.safe_load((ROOT / "deploy/eks/locust-job.template.yaml").read_text(encoding="utf-8"))["spec"]["template"]["spec"]
    need(fits(job, "load") and not fits(job, "app"), "Locust runs on the load pool")
    for f in ("monitoring-values.yaml", "opencost-values.yaml", "storageclass.yaml"):
        yaml.safe_load((ROOT / "deploy" / "eks" / f).read_text(encoding="utf-8"))
    app = groups["app"]
    print(f"INFO application pool: {app['desiredCapacity']} x {app['instanceType']}")
    return errors


if __name__ == "__main__":
    if "--images" in sys.argv:
        print("\n".join("|".join(i) for i in images()))
    else:
        sys.exit(1 if check(sys.argv[1]) else 0)
