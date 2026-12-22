"""
Direct Kubernetes API client with the ``Kube`` interface (standard library only).

``kubectl`` starts one process per call. A live operator step makes dozens of calls, which was measured to cost about
half a host core (docs/V7_REPORT.md §4.1) and disturbed the comparison with HPA. This client keeps one HTTPS
connection per thread, and it reports HTTP status codes, so "does not exist" and "cannot reach the API" are never
confused. Exec/auth-provider kubeconfigs (e.g. ``aws eks get-token``) are not handled here: ``make_kube`` falls back to
kubectl for them. Inside the cluster the pod's service-account token is used, re-read as the kubelet rotates it.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import ssl
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from flexascale.k8s.kube import Kube, KubeResult

logger = logging.getLogger(__name__)

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
KINDS = {
    "deployment": ("/apis/apps/v1", "deployments"),
    "hpa": ("/apis/autoscaling/v2", "horizontalpodautoscalers"),
    "horizontalpodautoscaler": ("/apis/autoscaling/v2", "horizontalpodautoscalers"),
    "lease": ("/apis/coordination.k8s.io/v1", "leases"),
    "configmap": ("/api/v1", "configmaps"),
    "service": ("/api/v1", "services"),
    "pod": ("/api/v1", "pods"),
    "event": ("/api/v1", "events"),
    "node": ("/api/v1", "nodes"),
    "namespace": ("/api/v1", "namespaces"),
}
CLUSTER_SCOPED = {"nodes", "namespaces"}


class RestKube(Kube):
    def __init__(self, server: str, context: Optional[ssl.SSLContext] = None,
                 token: Optional[Callable[[], Optional[str]]] = None, timeout: float = 5.0) -> None:
        super().__init__(timeout=timeout)
        url = urllib.parse.urlsplit(server)
        self.host, self.port = url.hostname or "", url.port or (443 if url.scheme == "https" else 80)
        self.https, self.prefix = url.scheme == "https", url.path.rstrip("/")
        self.context, self._token = context, token or (lambda: None)
        self._local = threading.local()

    # -- construction ----------------------------------------------------

    @classmethod
    def in_cluster(cls, timeout: float = 5.0) -> "RestKube":
        host, port = os.environ["KUBERNETES_SERVICE_HOST"], os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if ":" in host:
            host = f"[{host}]"
        ctx = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))
        cache: Dict[str, Any] = {"t": -1e9, "v": None}

        def token() -> str:
            if time.monotonic() - cache["t"] > 60:
                cache.update(t=time.monotonic(), v=(SA_DIR / "token").read_text(encoding="utf-8").strip())
            return cache["v"]

        return cls(f"https://{host}:{port}", ctx, token, timeout)

    @classmethod
    def from_kubeconfig(cls, path: Optional[str] = None, context: Optional[str] = None, timeout: float = 5.0) -> "RestKube":
        import yaml

        file = Path(path or os.environ.get("KUBECONFIG") or Path.home() / ".kube" / "config")
        cfg = yaml.safe_load(file.read_text(encoding="utf-8")) or {}

        def named(key: str, name: str, inner: str) -> Dict[str, Any]:
            return next((e.get(inner) or {} for e in cfg.get(key) or [] if e.get("name") == name), {})

        c = named("contexts", context or cfg.get("current-context", ""), "context")
        cluster, user = named("clusters", c.get("cluster", ""), "cluster"), named("users", c.get("user", ""), "user")
        if not cluster.get("server"):
            raise ValueError(f"no usable context in {file}")
        if user.get("exec") or user.get("auth-provider"):
            raise ValueError("kubeconfig uses an exec/auth-provider plugin")
        ctx = None
        if cluster["server"].startswith("https"):
            ca = base64.b64decode(cluster["certificate-authority-data"]).decode() if cluster.get("certificate-authority-data") else None
            ctx = ssl.create_default_context(cafile=cluster.get("certificate-authority"), cadata=ca)
            if cluster.get("insecure-skip-tls-verify"):
                raise ValueError("insecure-skip-tls-verify is not supported")
            cls._client_cert(ctx, user)
        tok = user.get("token")
        return cls(cluster["server"], ctx, (lambda: tok) if tok else None, timeout)

    @staticmethod
    def _client_cert(ctx: ssl.SSLContext, user: Dict[str, Any]) -> None:
        if user.get("client-certificate"):
            ctx.load_cert_chain(user["client-certificate"], user.get("client-key"))
        elif user.get("client-certificate-data"):
            with tempfile.TemporaryDirectory() as d:  # ssl can only load key pairs from files
                crt, key = Path(d) / "c.pem", Path(d) / "k.pem"
                crt.write_bytes(base64.b64decode(user["client-certificate-data"]))
                key.write_bytes(base64.b64decode(user["client-key-data"]))
                ctx.load_cert_chain(crt, key)

    # -- transport -------------------------------------------------------

    def _connection(self, fresh: bool) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if conn is None or fresh:
            if conn is not None:
                conn.close()
            conn = (http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=self.context) if self.https
                    else http.client.HTTPConnection(self.host, self.port, timeout=self.timeout))
            self._local.conn = conn
        return conn

    def request(self, method: str, path: str, body: Any = None, content_type: str = "application/json") -> KubeResult:
        headers = {"Accept": "application/json", "User-Agent": "flexascale"}
        payload = None
        if body is not None:
            payload, headers["Content-Type"] = json.dumps(body), content_type
        # A kept-alive connection may have been closed by the server. Reads are retried once on a new connection;
        # writes are not, because the first attempt may have been applied.
        attempts = 2 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                token = self._token()
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                conn = self._connection(fresh=attempt > 0 or method != "GET")
                conn.request(method, self.prefix + path, body=payload, headers=headers)
                resp = conn.getresponse()
                text = resp.read().decode("utf-8", "replace")
                if 200 <= resp.status < 300:
                    return KubeResult(True, text, "", resp.status)
                try:
                    st = json.loads(text)
                    msg = f"{st.get('reason', '')}: {st.get('message', '')}"
                except ValueError:
                    msg = f"HTTP {resp.status}: {text[:200]}"
                return KubeResult(False, "", msg, resp.status)
            except (OSError, http.client.HTTPException) as exc:
                self._local.conn = None
                if attempt + 1 == attempts:
                    return KubeResult(False, "", f"Kubernetes API unreachable: {type(exc).__name__}: {exc}")
        raise AssertionError("unreachable")

    @staticmethod
    def path(kind: str, namespace: str, name: str = "", sub: str = "") -> str:
        k = kind.lower()
        k = k if k in KINDS else k[:-1]  # accept plurals
        if k not in KINDS:
            raise ValueError(f"unsupported kind {kind}")
        api, plural = KINDS[k]
        ns = "" if plural in CLUSTER_SCOPED else f"/namespaces/{urllib.parse.quote(namespace)}"
        return f"{api}{ns}/{plural}" + (f"/{urllib.parse.quote(name)}" if name else "") + (f"/{sub}" if sub else "")

    # -- Kube interface --------------------------------------------------

    def get_json(self, kind: str, namespace: str, name: str = "", selector: str = "") -> Optional[Any]:
        q = f"?labelSelector={urllib.parse.quote(selector)}" if selector else ""
        res = self.request("GET", self.path(kind, namespace, name) + q)
        return res.json() if res.ok else None

    def lookup(self, kind: str, namespace: str, name: str):
        res = self.request("GET", self.path(kind, namespace, name))
        if res.ok:
            return res.json(), None
        return (None, None) if res.code == 404 else (None, res.stderr or "unknown error")

    def patch(self, kind: str, name: str, namespace: str, patch: Dict[str, Any], patch_type: str = "merge") -> KubeResult:
        ctype = {"merge": "application/merge-patch+json", "strategic": "application/strategic-merge-patch+json",
                 "json": "application/json-patch+json"}[patch_type]
        return self.request("PATCH", self.path(kind, namespace, name), patch, ctype)

    def scale(self, deployment: str, namespace: str, replicas: int, resource_version: Optional[str] = None) -> KubeResult:
        body: Dict[str, Any] = {"spec": {"replicas": int(replicas)}}
        if resource_version:
            body["metadata"] = {"resourceVersion": resource_version}
        return self.request("PATCH", self.path("deployment", namespace, deployment, "scale"), body, "application/merge-patch+json")

    def create(self, manifest: Dict[str, Any]) -> KubeResult:
        return self.request("POST", self.path(manifest["kind"], manifest["metadata"].get("namespace", "default")), manifest)

    def replace(self, manifest: Dict[str, Any]) -> KubeResult:
        m = manifest["metadata"]
        return self.request("PUT", self.path(manifest["kind"], m.get("namespace", "default"), m["name"]), manifest)

    def apply(self, manifest: Dict[str, Any]) -> KubeResult:
        """Create, or merge-patch the existing object (enough for the small objects FlexaScale owns)."""
        res = self.create(manifest)
        if not res.conflict:
            return res
        m = manifest["metadata"]
        return self.patch(manifest["kind"], m["name"], m.get("namespace", "default"), manifest)


def make_kube(timeout: float = 5.0) -> Kube:
    """REST in the cluster or with a plain kubeconfig, else kubectl. ``FLEXASCALE_KUBE_CLIENT=kubectl|rest`` forces one."""
    choice = os.environ.get("FLEXASCALE_KUBE_CLIENT", "auto")
    if choice != "kubectl":
        try:
            if os.environ.get("KUBERNETES_SERVICE_HOST") and (SA_DIR / "token").is_file():
                return RestKube.in_cluster(timeout)
            return RestKube.from_kubeconfig(timeout=timeout)
        except Exception as exc:
            if choice == "rest":
                raise
            logger.info("[KUBE] direct API client unavailable (%s); using kubectl", exc)
    return Kube(timeout=max(timeout, 10.0))
