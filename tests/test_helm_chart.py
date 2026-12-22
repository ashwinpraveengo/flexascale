"""Helm charts: least-privilege operator RBAC (write verbs only in live mode) and the shop's HPAs matching its chart."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


REQUIRED = {"policy.name": "shopping", "policy.namespace": "flexascale-apps", "policy.prometheus_url": "http://prometheus:9090"}


def render(chart, namespace, *sets, release="t", files=()):
    args = ["helm", "template", release, str(ROOT / chart), "-n", namespace]
    for f in files:
        args += ["-f", str(ROOT / "helm" / "flexascale" / f)]
    if chart == "helm/flexascale" and not files:
        for k, v in REQUIRED.items():
            args += ["--set", f"{k}={v}"]
    for s in sets:
        args += ["--set", s]
    out = subprocess.run(args, capture_output=True, text=True, timeout=60, check=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def operator_role(docs):
    return next(d for d in docs if d["kind"] == "Role" and d["metadata"]["name"].endswith("-operator"))


def verbs(docs):
    out = {}
    for rule in operator_role(docs)["rules"]:
        for group in rule["apiGroups"]:
            for res in rule["resources"]:
                out.setdefault((group, res), set()).update(rule["verbs"])
    return out


def test_operator_default_is_observe_read_only_and_namespaced():
    docs = render("helm/flexascale", "flexascale-system")
    kinds = {d["kind"] for d in docs}
    assert not kinds & {"ClusterRole", "ClusterRoleBinding"}
    assert operator_role(docs)["metadata"]["namespace"] == "flexascale-apps"
    for key, v in verbs(docs).items():
        assert v <= {"get", "list", "watch"}, key
    policy = next(d for d in docs if d["kind"] == "ConfigMap")["data"]
    assert any(yaml.safe_load(text).get("mode") == "observe" for text in policy.values())


def test_live_mode_adds_only_the_write_verbs_it_needs():
    v = verbs(render("helm/flexascale", "flexascale-system", "policy.mode=live"))
    assert "patch" in v[("autoscaling", "horizontalpodautoscalers")]
    assert {"update", "patch"} <= v[("apps", "deployments/scale")]
    assert {"create", "update"} <= v[("coordination.k8s.io", "leases")]
    assert "delete" not in set().union(*v.values())
    assert ("", "secrets") not in v and ("", "pods") not in v


def test_role_follows_the_target_application_namespace():
    docs = render("helm/flexascale", "ops", "policy.namespace=shop-prod", "policy.name=shop")
    assert operator_role(docs)["metadata"]["namespace"] == "shop-prod"
    binding = next(d for d in docs if d["kind"] == "RoleBinding" and d["metadata"]["name"].endswith("-operator"))
    assert binding["metadata"]["namespace"] == "shop-prod"
    assert binding["subjects"][0]["namespace"] == "ops"


def test_every_shop_hpa_targets_a_chart_deployment_with_cpu_requests():
    deployments = {d["metadata"]["name"]: d for d in render("charts/shopping-app", "flexascale-apps") if d["kind"] == "Deployment"}
    hpas = [d for d in yaml.safe_load_all((ROOT / "deploy" / "kubernetes" / "hpa.yaml").read_text())
            if d and d["kind"] == "HorizontalPodAutoscaler"]
    assert len(hpas) >= 1
    for h in hpas:
        target = h["spec"]["scaleTargetRef"]["name"]
        assert target in deployments, target
        for c in deployments[target]["spec"]["template"]["spec"]["containers"]:
            assert c.get("resources", {}).get("requests", {}).get("cpu"), (target, c["name"])


def test_handback_hook_runs_before_upgrade_rollback_and_uninstall():
    # Found in-cluster: Helm changes the Role while it replaces the pod, so a live operator lost its write
    # permissions before it could restore frozen HPAs. The hook scales the operator to 0 first.
    docs = render("helm/flexascale", "ops", "policy.mode=live")
    hooks = [d for d in docs if (d["metadata"].get("annotations") or {}).get("helm.sh/hook")]
    assert {d["kind"] for d in hooks} == {"ServiceAccount", "Role", "RoleBinding", "Job"}
    for d in hooks:
        assert set(d["metadata"]["annotations"]["helm.sh/hook"].split(",")) == {"pre-upgrade", "pre-rollback", "pre-delete"}
        # The read-only check for frozen HPAs is the only part in the application's namespace.
        assert d["metadata"]["namespace"] == ("flexascale-apps" if d["metadata"]["name"].endswith("-handback-check") else "ops")
        if d["metadata"]["name"].endswith("-handback-check") and d["kind"] == "Role":
            assert {v for r in d["rules"] for v in r["verbs"]} == {"list"}
    weights = {d["kind"]: int(d["metadata"]["annotations"]["helm.sh/hook-weight"]) for d in hooks}
    assert weights["Role"] < weights["Job"] and weights["RoleBinding"] < weights["Job"]
    job = next(d for d in hooks if d["kind"] == "Job")
    c = job["spec"]["template"]["spec"]["containers"][0]
    assert c["command"][-1] == "flexascale.recovery.handback" and "--operator=t-operator" in c["args"] and "--app=shopping" in c["args"]


def test_handback_hook_only_touches_the_operator_deployment():
    docs = render("helm/flexascale", "ops")
    role = next(d for d in docs if d["kind"] == "Role" and d["metadata"]["name"].endswith("-handback"))
    for rule in role["rules"]:
        if rule["apiGroups"] == ["apps"]:
            assert rule["resourceNames"] == ["t-operator"]
        assert "delete" not in rule["verbs"]
    assert not any(d["kind"] == "Job" for d in render("helm/flexascale", "ops", "operator.handbackHook=false"))


def test_null_latency_slo_reaches_the_operator_as_null():
    """Helm drops keys set to null; the template must keep 'no SLO' instead of the operator's 100 ms default."""
    for args in ([], ["policy.slo_latency_ms=250"]):
        docs = render("helm/flexascale", "ops", *args)
        policy = yaml.safe_load(next(d for d in docs if d["kind"] == "ConfigMap")["data"]["policy.yaml"])
        assert ("slo_latency_ms" in policy) and (policy["slo_latency_ms"] is None) == (not args)
    v7 = ROOT / "helm" / "flexascale" / "values-v7.yaml"
    if v7.exists():
        cm = next(d for d in render("helm/flexascale", "ops", files=[v7.name]) if d["kind"] == "ConfigMap")
        policy = yaml.safe_load(cm["data"]["policy.yaml"])
        assert policy["slo_latency_ms"] is None and policy["max_step"] == 3


def test_operator_selector_is_release_specific_for_new_installs():
    """Two releases in one namespace must not select each other's pods (found in-cluster 2026-10-31)."""
    for release in ("a", "b"):
        dep = next(d for d in render("helm/flexascale", "flexascale-system", release=release) if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-operator"))
        sel = dep["spec"]["selector"]["matchLabels"]
        assert sel["app.kubernetes.io/instance"] == release
        assert sel.items() <= dep["spec"]["template"]["metadata"]["labels"].items()


# -- chart 0.7.0: recovery service, placement, registry, generic defaults -----------------------------------------------


def test_defaults_name_no_application():
    out = subprocess.run(["helm", "template", "t", str(ROOT / "helm/flexascale")], capture_output=True, text=True, timeout=60)
    assert out.returncode != 0 and "policy.name" in out.stderr
    text = (ROOT / "helm" / "flexascale" / "values.yaml").read_text(encoding="utf-8")
    values = yaml.safe_load(text)
    assert not values["policy"]["name"] and not values["policy"]["exclude"] and not values["policy"]["topology"]


def one(docs, kind, suffix):
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"].endswith(suffix))


def test_recovery_service_only_when_something_can_be_frozen():
    names = lambda docs: {d["metadata"]["name"] for d in docs}
    assert "t-recovery" not in names(render("helm/flexascale", "ops"))
    assert "t-recovery" in names(render("helm/flexascale", "ops", "policy.mode=live"))


def test_recovery_is_independent_of_the_operator():
    docs = render("helm/flexascale", "ops", "policy.mode=live", "recovery.antiAffinity=required")
    rec, op = one(docs, "Deployment", "-recovery")["spec"], one(docs, "Deployment", "-operator")["spec"]
    pod = rec["template"]["spec"]
    assert rec["replicas"] == 2
    term = pod["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
    assert term["topologyKey"] == "kubernetes.io/hostname"
    assert term["labelSelector"]["matchLabels"].items() <= rec["template"]["metadata"]["labels"].items()
    assert pod["serviceAccountName"] != op["template"]["spec"]["serviceAccountName"]
    assert pod["containers"][0]["image"] != op["template"]["spec"]["containers"][0]["image"]
    assert one(docs, "PodDisruptionBudget", "-recovery")["spec"]["maxUnavailable"] == 1
    role = one(docs, "Role", "-recovery")
    assert not any(v in ("delete", "*") for r in role["rules"] for v in r["verbs"])
    named = [r for r in role["rules"] if r["resources"] == ["leases"] and "update" in r["verbs"]]
    assert named and all(r["resourceNames"] == ["flexascale-shopping", "flexascale-shopping-recovery"] for r in named)


def test_registry_prefix_and_pull_secrets_apply_everywhere():
    docs = render("helm/flexascale", "ops", "policy.mode=live", "image.registry=1.dkr.ecr.eu-west-1.amazonaws.com", "imagePullSecrets[0].name=x")
    specs = [d["spec"]["template"]["spec"] for d in docs if d["kind"] in ("Deployment", "Job")]
    assert len(specs) == 3
    for s in specs:
        assert s["containers"][0]["image"].startswith("1.dkr.ecr.eu-west-1.amazonaws.com/flexascale")
        assert s["imagePullSecrets"] == [{"name": "x"}]
        assert s["securityContext"]["runAsNonRoot"] and s["containers"][0]["securityContext"]["readOnlyRootFilesystem"]


def test_every_long_running_pod_has_probes_and_placement():
    docs = render("helm/flexascale", "ops", "policy.mode=live", "operator.nodeSelector.role=infra", "recovery.nodeSelector.role=infra")
    for d in docs:
        if d["kind"] == "Deployment":
            s = d["spec"]["template"]["spec"]
            assert {"readinessProbe", "livenessProbe"} <= set(s["containers"][0]) and s["nodeSelector"] == {"role": "infra"}


@pytest.mark.parametrize("bad", [["operator.auto=true"], ["recovery.antiAffinity=maybe"], ["policy.mode=dry"]])
def test_invalid_combinations_are_refused(bad):
    with pytest.raises(subprocess.CalledProcessError):
        render("helm/flexascale", "ops", *bad)


@pytest.mark.parametrize("values", ["values-shop.yaml", "values-bookstore.yaml", "values-v7.yaml", "values-v9.yaml"])
def test_bundled_values_give_a_valid_policy(values):
    from flexascale.config.app_policy import AppPolicy

    cm = one(render("helm/flexascale", "ops", files=[values]), "ConfigMap", "-policy")
    policy = AppPolicy.from_dict(yaml.safe_load(cm["data"]["policy.yaml"]))
    assert policy.validate() == [] and policy.mode == "observe"
    assert bool(policy.controller_rule) == (values in ("values-shop.yaml", "values-bookstore.yaml"))
