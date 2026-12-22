"""
A stand-in for kubelet, scheduler and the Deployment/Job controllers, for one namespace of ``tests/envtest.py``.

It runs each pod's own command as a local process, with the container's arguments, its ConfigMap mounted as files, and the
RBAC-bound token of the pod's ServiceAccount. So the chart's arguments, policy and permissions are exercised for real;
images, probes run by a kubelet, scheduling and node behaviour are not.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List

from tests import envtest

ROOT = envtest.ROOT


class PodRunner:
    def __init__(self, api: envtest.ApiServer, ns: str, workdir: Path) -> None:
        self.api, self.ns, self.dir, self.kube = api, ns, workdir, api.client()
        self.pods: Dict[str, Dict[str, Any]] = {}
        self.finished_jobs: Dict[str, int] = {}
        self.killed: List[str] = []
        """Pods that did not stop within their grace period."""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sync()
            except Exception as exc:
                print("podrunner:", type(exc).__name__, exc, file=sys.stderr)
            self._stop.wait(0.3)

    def sync(self) -> None:
        deps = self.kube.list_items("deployment", self.ns)
        jobs = self.kube.request("GET", f"/apis/batch/v1/namespaces/{self.ns}/jobs")
        if deps is None or not jobs.ok:
            return
        want: Dict[str, Any] = {}
        for d in deps:
            for i in range(int(d["spec"].get("replicas") or 0)):
                want[f"{d['metadata']['name']}-{i}"] = (d["spec"]["template"], None)
        for j in jobs.json()["items"]:
            uid = j["metadata"]["uid"]
            if uid not in self.finished_jobs:
                want[f"job-{uid}"] = (j["spec"]["template"], j)
        for key in [k for k, p in self.pods.items() if k not in want or p["template"] != want[k][0]]:
            self._terminate(key)
        for key, (tpl, job) in want.items():
            if key not in self.pods:
                self._start(key, tpl, job)
            elif job is not None and self.pods[key]["proc"].poll() is not None:
                self._finish_job(key, job)

    def _start(self, key: str, tpl: Dict[str, Any], job: Any) -> None:
        spec, c = tpl["spec"], tpl["spec"]["containers"][0]
        d = self.dir / f"{key}-{uuid.uuid4().hex[:6]}"
        d.mkdir(parents=True)
        mounts = {m["name"]: m["mountPath"] for m in c.get("volumeMounts") or []}
        paths = {}
        for v in spec.get("volumes") or []:
            host = d / v["name"]
            host.mkdir()
            paths[mounts[v["name"]]] = host.as_posix()
            if v.get("configMap"):
                cm = self.kube.get_json("configmap", self.ns, v["configMap"]["name"])
                for name, text in cm["data"].items():
                    (host / name).write_text(text, encoding="utf-8")
        port = envtest.free_port()
        args: List[str] = []
        for a in c.get("args") or []:
            a = f"--port={port}" if a.startswith("--port=") else str(port) if args and args[-1] == "--health-port" else a
            for inside, host in paths.items():
                a = a.replace(inside, host)
            args.append(a)
        cmd = list(c.get("command") or [])
        entry = cmd[1:] if cmd else (["-m", "flexascale.recovery"] if "recovery" in c["image"] else ["scripts/run_operator.py"])
        token = self.api.service_account_token(self.ns, spec["serviceAccountName"])
        kubeconfig = self.api.write_kubeconfig(d / "kubeconfig", token)
        log = (d / "log").open("w", encoding="utf-8")
        # The same console as this process (so no CREATE_NO_WINDOW): CTRL_BREAK, our SIGTERM, does not cross consoles.
        flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
        proc = subprocess.Popen([sys.executable, *entry, *args], cwd=ROOT, stdout=log, stderr=log,
                                env={**os.environ, "KUBECONFIG": str(kubeconfig), "FLEXASCALE_KUBE_CLIENT": "rest", "OMP_NUM_THREADS": "1",
                                     "PYTHONPATH": str(ROOT / "src")}, **flags)
        name = f"p-{uuid.uuid4().hex[:10]}"
        self.kube.create({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": self.ns, "labels": tpl["metadata"]["labels"]},
                          "spec": {"containers": [{"name": c["name"], "image": c["image"]}]}})
        self.pods[key] = {"proc": proc, "name": name, "template": tpl, "port": port, "dir": d, "component": tpl["metadata"]["labels"].get("app.kubernetes.io/component")}

    def _terminate(self, key: str) -> None:
        p = self.pods[key]
        if p["proc"].poll() is None:
            p["proc"].send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            try:
                p["proc"].wait(p["template"]["spec"].get("terminationGracePeriodSeconds", 30))
            except subprocess.TimeoutExpired:
                p["proc"].kill()
                self.killed.append(key)
        self.kube.request("DELETE", self.kube.path("pod", self.ns, p["name"]), {"gracePeriodSeconds": 0})
        del self.pods[key]

    def _finish_job(self, key: str, job: Any) -> None:
        code = self.pods[key]["proc"].returncode
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        kind = [("SuccessCriteriaMet", "CompletionsReached"), ("Complete", "CompletionsReached")] if code == 0 else \
            [("FailureTarget", "BackoffLimitExceeded"), ("Failed", "BackoffLimitExceeded")]
        status: Dict[str, Any] = {"startTime": now, "conditions": [
            {"type": t, "status": "True", "reason": r, "lastTransitionTime": now, "lastProbeTime": now} for t, r in kind]}
        status.update({"succeeded": 1, "completionTime": now} if code == 0 else {"failed": 1})
        res = self.kube.request("PATCH", f"/apis/batch/v1/namespaces/{self.ns}/jobs/{job['metadata']['name']}/status", {"status": status},
                                "application/merge-patch+json")
        if res.ok or res.code == 404:
            self.finished_jobs[job["metadata"]["uid"]] = code
            self._terminate(key)
        else:
            print("podrunner: job status:", res.stderr, file=sys.stderr)

    # -- for tests -------------------------------------------------------

    def of(self, component: str) -> List[Dict[str, Any]]:
        return [p for p in list(self.pods.values()) if p["component"] == component and p["proc"].poll() is None]

    def get(self, component: str, path: str, i: int = 0) -> tuple:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.of(component)[i]['port']}{path}", timeout=2) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, ""
        except (OSError, IndexError):
            return 0, ""

    def kill(self, component: str) -> None:
        for p in self.of(component):
            p["proc"].kill()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(60)
        for key in list(self.pods):
            self.pods[key]["proc"].kill()
