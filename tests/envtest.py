"""
A real Kubernetes API server (etcd + kube-apiserver, RBAC on) for tests, without Docker.

Binaries come from scripts/windows/install_tools.ps1 (kubebuilder's envtest bundle). There is no kubelet, scheduler or
controller-manager: objects, optimistic concurrency, leases, admission and RBAC are real; pods never run and the HPA
controller is absent. Nothing verified here counts as verified on a cluster.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

from flexascale.k8s.rest import RestKube

ROOT = Path(__file__).resolve().parents[1]
BIN = Path(os.environ.get("FLEXASCALE_TOOLS", ROOT / ".tools" / "bin"))
EXE = ".exe" if os.name == "nt" else ""


def available() -> bool:
    return all((BIN / f"{n}{EXE}").is_file() for n in ("etcd", "kube-apiserver")) and _openssl() is not None


def _openssl() -> Optional[str]:
    return shutil.which("openssl") or next((p for p in (r"C:\Program Files\Git\usr\bin\openssl.exe",
                                                       r"C:\Program Files\Git\mingw64\bin\openssl.exe") if os.path.isfile(p)), None)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ApiServer:
    def __init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="flexascale-envtest-"))
        self.port, self._etcd, self._api = free_port(), None, None
        self.etcd_port, self.etcd_peer = free_port(), free_port()
        self.url = f"https://127.0.0.1:{self.port}"

    def start(self) -> "ApiServer":
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        subprocess.run([_openssl(), "genrsa", "-out", str(self.dir / "sa.key"), "2048"], check=True, capture_output=True)
        (self.dir / "tokens.csv").write_text('admin-token,admin,admin,"system:masters"\n', encoding="utf-8")
        self._etcd = subprocess.Popen(
            [str(BIN / f"etcd{EXE}"), "--data-dir", str(self.dir / "etcd"), "--unsafe-no-fsync",
             "--listen-client-urls", f"http://127.0.0.1:{self.etcd_port}", "--advertise-client-urls", f"http://127.0.0.1:{self.etcd_port}",
             "--listen-peer-urls", f"http://127.0.0.1:{self.etcd_peer}", "--initial-advertise-peer-urls", f"http://127.0.0.1:{self.etcd_peer}",
             "--initial-cluster", f"default=http://127.0.0.1:{self.etcd_peer}"],
            stdout=subprocess.DEVNULL, stderr=(self.dir / "etcd.log").open("w"), **flags)
        self._flags = flags
        self.start_api()
        self.kubeconfig = self.dir / "kubeconfig"
        self.write_kubeconfig(self.kubeconfig, "admin-token")
        return self

    def start_api(self) -> None:
        """(Re)start only the API server; etcd keeps the data."""
        self._api = subprocess.Popen(
            [str(BIN / f"kube-apiserver{EXE}"), f"--etcd-servers=http://127.0.0.1:{self.etcd_port}", f"--secure-port={self.port}",
             "--bind-address=127.0.0.1", "--advertise-address=127.0.0.1", f"--cert-dir={self.dir / 'certs'}", "--authorization-mode=RBAC",
             f"--token-auth-file={self.dir / 'tokens.csv'}", f"--service-account-key-file={self.dir / 'sa.key'}",
             f"--service-account-signing-key-file={self.dir / 'sa.key'}", "--service-account-issuer=https://kubernetes.default.svc",
             "--service-cluster-ip-range=10.96.0.0/16", "--disable-admission-plugins=ServiceAccount",
             "--allow-privileged=true"],
            stdout=subprocess.DEVNULL, stderr=(self.dir / "apiserver.log").open("a"), **self._flags)
        deadline = time.time() + 60
        while time.time() < deadline:
            if self._api.poll() is not None:
                break
            try:
                if self.client().request("GET", "/readyz").ok:
                    return
            except (OSError, ssl.SSLError):
                pass
            time.sleep(0.25)
        raise RuntimeError("kube-apiserver did not become ready:\n" + (self.dir / "apiserver.log").read_text(encoding="utf-8")[-2000:])

    def stop_api(self) -> None:
        self._api.terminate()
        self._api.wait(20)

    @property
    def ca(self) -> str:
        return str(self.dir / "certs" / "apiserver.crt")

    def client(self, token: str = "admin-token") -> RestKube:
        return RestKube(self.url, ssl.create_default_context(cafile=self.ca), lambda: token, timeout=5.0)

    def write_kubeconfig(self, path: Path, token: str, namespace: str = "default") -> Path:
        ca = self.ca.replace("\\", "/")
        path.write_text(f"""apiVersion: v1
kind: Config
current-context: envtest
clusters: [{{name: envtest, cluster: {{server: "{self.url}", certificate-authority: "{ca}"}}}}]
users: [{{name: u, user: {{token: "{token}"}}}}]
contexts: [{{name: envtest, context: {{cluster: envtest, user: u, namespace: "{namespace}"}}}}]
""", encoding="utf-8")
        return path

    def service_account_token(self, namespace: str, name: str) -> str:
        """A real, RBAC-bound token for a ServiceAccount (TokenRequest API)."""
        res = self.client().request("POST", f"/api/v1/namespaces/{namespace}/serviceaccounts/{name}/token",
                                    {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {}})
        if not res.ok:
            raise RuntimeError(res.stderr)
        return res.json()["status"]["token"]

    def stop(self) -> None:
        for p in (self._api, self._etcd):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(20)
                except subprocess.TimeoutExpired:
                    p.kill()
        shutil.rmtree(self.dir, ignore_errors=True)


def create_app(kube: RestKube, ns: str, services: List[str], replicas: int = 2, hpa: Optional[Dict[str, tuple]] = None,
               cpu: str = "100m", cpu_limit: str = "500m") -> None:
    """Namespace + Deployments (status set to ready) + HPAs. ``hpa`` maps service -> (min, max); missing = (1, 10); None = no HPA."""
    kube.create({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns, "namespace": ""}})
    for s in services:
        res = kube.create({
            "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": s, "namespace": ns, "labels": {"app": s}},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": s}},
                     "template": {"metadata": {"labels": {"app": s}}, "spec": {"containers": [{
                         "name": s, "image": "example/app:1",
                         "resources": {"requests": {"cpu": cpu, "memory": "64Mi"}, "limits": {"cpu": cpu_limit, "memory": "128Mi"}}}]}}}})
        if not res.ok:
            raise RuntimeError(res.stderr)
        set_ready(kube, ns, s, replicas)
        bounds = (hpa or {}).get(s, (1, 10))
        if bounds:
            res = kube.create({
                "apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler", "metadata": {"name": f"{s}-hpa", "namespace": ns},
                "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": s},
                         "minReplicas": bounds[0], "maxReplicas": bounds[1],
                         "metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": 70}}}]}})
            if not res.ok:
                raise RuntimeError(res.stderr)


def set_ready(kube: RestKube, ns: str, name: str, n: int) -> None:
    """Play the Deployment controller: report ``n`` ready pods."""
    kube.request("PATCH", kube.path("deployment", ns, name, "status"),
                 {"status": {"replicas": n, "readyReplicas": n, "availableReplicas": n, "updatedReplicas": n}}, "application/merge-patch+json")


class StubPrometheus:
    """Answers the operator's PromQL with settable per-Deployment numbers (one pod per Deployment replica)."""

    def __init__(self) -> None:
        self.values: Dict[str, Dict[str, float]] = {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                import json

                url = urlsplit(self.path)
                q = parse_qs(url.query).get("query", [""])[0]
                body = json.dumps({"status": "success", "data": {"resultType": "vector", "result": outer.answer(q)}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def set(self, service: str, **v: float) -> None:
        self.values[service] = {**{"cpu": 0.05, "mem": 5e7, "rps": 5.0, "latency": 0.05}, **self.values.get(service, {}), **v}

    def answer(self, q: str) -> List[Dict[str, Any]]:
        def rows(f):
            return [{"metric": {"pod": f"{s}-abcde12345-{i:05d}"}, "value": [time.time(), str(f(v))]}
                    for i, (s, v) in enumerate(self.values.items())]
        if "container=\"\"" in q or "status=~" in q or "bucket" in q:
            return []
        if "timestamp(" in q:
            return rows(lambda v: 1.0)
        if "cpu_usage" in q:
            return rows(lambda v: v["cpu"])
        if "working_set" in q:
            return rows(lambda v: v["mem"])
        if re.search(r"http_requests_total", q):
            return rows(lambda v: v["rps"])
        if "duration_seconds_sum" in q:
            return rows(lambda v: v["rps"] * v["latency"])
        if "duration_seconds_count" in q:
            return rows(lambda v: v["rps"])
        if q.startswith("max by (pod) (up"):
            return rows(lambda v: 1)
        return []

    def stop(self) -> None:
        self.server.shutdown()
