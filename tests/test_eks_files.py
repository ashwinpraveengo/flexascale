import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def cluster(tmp_path):
    s = json.loads((ROOT / "deploy/eks/settings.json").read_text(encoding="utf-8"))
    t = (ROOT / "deploy/eks/cluster.template.yaml").read_text(encoding="utf-8")
    m = {"CLUSTER": s["clusterName"], "REGION": s["region"], "VERSION": s["kubernetesVersion"], "AZS": json.dumps(s["availabilityZones"])}
    for g in ("app", "infra", "load"):
        for k, f in (("TYPE", "instanceType"), ("MIN", "min"), ("MAX", "max"), ("DESIRED", "desired"), ("VOLUME", "volumeGb")):
            m[f"{g.upper()}_{k}"] = s[g][f]
    for k, v in m.items():
        t = t.replace(f"__{k}__", str(v))
    assert "__" not in t
    p = tmp_path / "c.yaml"
    p.write_text(t, encoding="utf-8")
    return p


def test_placement_images_and_pools_are_consistent(tmp_path):
    assert load("validate_eks").check(cluster(tmp_path)) == []


def test_locust_output_is_parsed():
    b = load("eks_benchmark")
    log = ("x\n===STATS===\nType,Name,Request Count,Failure Count,Requests/s,95%,99%\nGET,/a,5,1,1,10,20\n,Aggregated,10,1,2.5,900,1500\n"
           "===HISTORY===\nTimestamp,Name,95%\n1,Aggregated,N/A\n2,Aggregated,900\n3,Aggregated,1200\n===END===\n")
    r = b.parse_locust(log, 1000)
    assert r["requests"] == 10 and r["failure_pct"] == 10 and r["slo_violation_s"] == 1 and r["p99_ms"] == 1500


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
@pytest.mark.parametrize("action", ["create", "images", "monitoring", "opencost", "app", "flexascale", "verify", "nodefailure", "cleanup"])
def test_eks_script_changes_nothing_without_execute(action, tmp_path):
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts/windows/eks.ps1"), action],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "PLAN" in r.stdout and "RUN " not in r.stdout and "Nothing was changed" in r.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
@pytest.mark.parametrize("action,expected", [("all", "minikube start -p flexascale-live"), ("benchmark", "reports/local_live"), ("nodefailure", "docker kill"), ("stop", "minikube stop")])
def test_local_script_changes_nothing_without_execute(action, expected):
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts/windows/local.ps1"), action],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert expected in r.stdout and "RUN " not in r.stdout and "Nothing was changed" in r.stdout
    if action == "all":  # everything the charts need is built, and nothing else is pulled from a private name
        assert r.stdout.count("copy to every node") == 19 and "PLAN demo data" in r.stdout
