#!/usr/bin/env python3
"""
Dependency discovery against real applications: the 16-service shop and the 5-service bookstore, code unchanged.

    python scripts/verify_discovery.py      # about a minute -> reports/discovery/discovery.json

Each service runs as a local process; its Deployment and Service objects are in a real API server. Service names resolve
through a small forward proxy with one credential per service, which counts caller and callee like a mesh sidecar (shop).
The bookstore is discovered from its own OpenTelemetry client metric instead. No topology is given to discovery; the
hand-written one is used only afterwards, to compare.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
from flexascale.discovery.graph_discovery import DiscoveryConfig, GraphDiscovery  # noqa: E402
from tests import envtest  # noqa: E402

FLAGS = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


class Mesh:
    """Forward proxy: service name -> local port; counts (caller, callee)."""

    def __init__(self) -> None:
        self.ports, self.calls = {}, Counter()
        mesh = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do(self):
                m = re.match(r"http://([^/:]+)(?::\d+)?(/.*)?$", self.path)
                caller = base64.b64decode(self.headers.get("Proxy-Authorization", "Basic Og==").split()[1]).decode().split(":")[0]
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else None
                mesh.calls[caller, m.group(1)] += 1
                try:
                    c = http.client.HTTPConnection("127.0.0.1", mesh.ports[m.group(1)], timeout=15)
                    c.request(self.command, m.group(2) or "/", body, {k: v for k, v in self.headers.items() if k.lower() not in ("proxy-authorization", "connection", "proxy-connection")})
                    r = c.getresponse()
                    data, status, ctype = r.read(), r.status, r.getheader("Content-Type", "application/json")
                except (OSError, KeyError) as exc:
                    data, status, ctype = str(exc).encode(), 502, "text/plain"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do

            def log_message(self, *a):
                pass

            def handle(self):
                try:
                    super().handle()
                except ConnectionError:  # a pooled client went away
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def env(self, caller):
        url = f"http://{caller}:x@127.0.0.1:{self.server.server_port}"
        return {"HTTP_PROXY": url, "http_proxy": url, "NO_PROXY": ""}


def get(port, path):
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
        return r.read().decode()


def scrape(port, metric, label):
    out = Counter()
    for line in get(port, "/metrics").splitlines():
        m = re.match(metric + r"\{(.*)\} ([\d.e+]+)$", line)
        if m:
            out[re.search(label + r'="([^"]*)"', m.group(1)).group(1)] += float(m.group(2))
    return out


def apply(kube, ns, docs):
    kube.create({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns, "namespace": ""}})
    names = []
    for d in docs:
        if d and d["kind"] in ("Deployment", "Service"):
            d["metadata"]["namespace"] = ns
            r = kube.create(d)
            if not r.ok:
                raise RuntimeError(f"{d['kind']} {d['metadata']['name']}: {r.stderr}")
            if d["kind"] == "Deployment":
                names.append(d["metadata"]["name"])
    return names


def report(name, snap, before, documented, calls, source):
    found = {tuple(e) for e in snap.pairs() if snap.edges[e].state == "observed"}
    doc = {tuple(e) for e in documented}
    really = {(u, v) for (u, v) in calls if u in snap.services and v in snap.services}
    r = {"application": name, "services": len(snap.services), "source": source,
         "edges_before_traffic": [list(e) for e in before.pairs() if before.edges[e].state == "observed"],
         "calls_made_between_services": len(really), "edges_observed": len(found),
         "missed": sorted(map(list, really - found)), "invented": sorted(map(list, found - really)),
         "in_hand_written_topology_but_not_exercised": sorted(map(list, doc - found)),
         "observed_but_missing_from_hand_written_topology": sorted(map(list, found - doc)),
         "no_evidence": snap.unknown, "datastores": snap.datastores}
    r["passed"] = bool(found) and not r["missed"] and not r["invented"] and not r["edges_before_traffic"]
    return r


def shop(kube, tmp, procs):
    ns = "shop-discovery"
    out = subprocess.run([str(envtest.BIN / f"helm{envtest.EXE}"), "template", "s", "charts/shopping-app", "-n", ns], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    names = apply(kube, ns, list(yaml.safe_load_all(out)))
    svcs = [n for n in names if (ROOT / "apps" / "services" / n / "src" / "main.py").is_file()]
    mesh, db = Mesh(), f"sqlite:///{(tmp / 'shop.db').as_posix()}"
    for n in svcs:
        mesh.ports[n] = envtest.free_port()
        env = {**os.environ, **mesh.env(n), "DATABASE_URL": db, "SERVICE_NAME": n, "JWT_SECRET": "local-test-only-secret-0123456789abcdef", "PAYMENT_DEFAULT_DELAY_MS": "5"}
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "src.main:app", "--port", str(mesh.ports[n]), "--log-level", "warning"],
                                      cwd=ROOT / "apps" / "services" / n, env=env, stdout=(tmp / f"{n}.log").open("w"), stderr=subprocess.STDOUT, **FLAGS))
    end = time.time() + 60
    for n in svcs:
        while True:
            try:
                get(mesh.ports[n], "/healthz")
                break
            except OSError:
                if time.time() > end:
                    raise RuntimeError(f"{n} did not start: " + (tmp / f"{n}.log").read_text()[-800:])
                time.sleep(0.3)
    seed = subprocess.run([sys.executable, "apps/database/seed.py"], cwd=ROOT, env={**os.environ, "DATABASE_URL": db, "PYTHONIOENCODING": "utf-8"}, capture_output=True, text=True)
    if seed.returncode:
        raise RuntimeError(seed.stderr[-800:])
    # The seed relies on PostgreSQL's column defaults for timestamps; SQLite has none.
    con = sqlite3.connect(tmp / "shop.db")
    for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for col in [c[1] for c in con.execute(f"PRAGMA table_info({table})") if c[1] in ("created_at", "updated_at")]:
            con.execute(f"UPDATE {table} SET {col}='2026-01-01 00:00:00' WHERE {col} IS NULL")
    con.commit()
    con.close()
    t0 = [time.time()]

    def query(q):
        dt = max(1.0, time.time() - t0[0])
        if "istio_requests_total" in q:
            return [{"metric": {"source_workload": u, "destination_workload": v}, "value": [0, str(c / dt)]} for (u, v), c in list(mesh.calls.items()) if u]
        if "gateway_forward_total" in q:
            return [{"metric": {"target_service": t}, "value": [0, str(c / dt)]} for t, c in scrape(mesh.ports["api-gateway"], "gateway_forward_total", "target_service").items()]
        return []
    values = yaml.safe_load((ROOT / "helm" / "flexascale" / "values-shop.yaml").read_text(encoding="utf-8"))
    g = GraphDiscovery(ns, DiscoveryConfig.from_dict(values["policy"]["discovery"]), kube, query)
    before = g.refresh(svcs, force=True)
    load = subprocess.run([sys.executable, "-m", "locust", "-f", "load-testing/scenarios.py", "--headless", "--only-summary", "--host", f"http://127.0.0.1:{mesh.ports['api-gateway']}"],
                          cwd=ROOT, env={**os.environ, "FLEXASCALE_SCENARIO": "checkout_heavy", "FLEXASCALE_USERS": "12", "FLEXASCALE_DURATION": "35"}, capture_output=True, text=True, timeout=120)
    (tmp / "locust.log").write_text(load.stdout + load.stderr, encoding="utf-8")
    snap = g.refresh(svcs, force=True)
    doc = yaml.safe_load((ROOT / "config" / "apps" / "shopping.yaml").read_text(encoding="utf-8"))["topology"]
    r = report("shop", snap, before, doc, mesh.calls, "per-service call counts in Istio's format; the gateway's own counter")
    gw = GraphDiscovery(ns, DiscoveryConfig(enabled=True, sources=[], edge_metrics=values["policy"]["discovery"]["edge_metrics"]), kube, query).refresh(svcs, force=True)
    m = re.search(r"Aggregated\s+(\d+)\s+(\d+)", load.stdout + load.stderr)
    r["load"] = {"requests": int(m.group(1)), "failed": int(m.group(2))} if m else None
    r["without_a_mesh"] = {"edges_observed": len(gw.edges), "all_true": set(gw.pairs()) <= set(snap.pairs()), "reported_without_evidence": len(gw.unknown)}
    return r


def bookstore(kube, tmp, procs):
    ns = "flexascale-bookstore"
    docs = list(yaml.safe_load_all((ROOT / "examples" / "bookstore" / "k8s.yaml").read_text(encoding="utf-8")))
    names = apply(kube, ns, docs)
    routes = next(d for d in docs if d and d["kind"] == "ConfigMap" and "topology" in d["metadata"]["name"])["data"]
    mesh = Mesh()  # here only for name resolution, and as the ground truth
    for n in names:
        mesh.ports[n] = envtest.free_port()
        procs.append(subprocess.Popen([sys.executable, "examples/bookstore/app.py"], cwd=ROOT, stdout=(tmp / f"b-{n}.log").open("w"), stderr=subprocess.STDOUT,
                                      env={**os.environ, **mesh.env(n), "SERVICE_NAME": n, "ROUTES": routes[n], "WORK_MS": "1", "PORT": str(mesh.ports[n])}, **FLAGS))
    for n in names:
        for _ in range(60):
            try:
                get(mesh.ports[n], "/healthz")
                break
            except OSError:
                time.sleep(0.3)

    def query(q):
        if "http_client_request_duration" not in q:
            return []
        return [{"metric": {"pod": f"{n}-6d4b75cb6d-abcde", "server_address": t}, "value": [0, str(c / 10)]}
                for n in names for t, c in scrape(mesh.ports[n], "http_client_request_duration_seconds_count", "server_address").items()]
    g = GraphDiscovery(ns, DiscoveryConfig(enabled=True), kube, query)
    before = g.refresh(names, force=True)
    for _ in range(10):
        for op in ("/", "/api/search", "/api/cart"):
            get(mesh.ports["storefront"], op)
    documented = [[u, v] for u in routes for part in routes[u].split(";") if "=" in part for v in part.split("=")[1].split(",")]
    return report("bookstore", g.refresh(names, force=True), before, documented, mesh.calls, "the services' own OpenTelemetry HTTP client metric")


def main() -> int:
    t0, tmp, procs = time.time(), Path(tempfile.mkdtemp(prefix="flexascale-disc-")), []
    api = envtest.ApiServer().start()
    try:
        with ThreadPoolExecutor(2) as ex:
            res = [f.result() for f in (ex.submit(shop, api.client(), tmp, procs), ex.submit(bookstore, api.client(), tmp, procs))]
    finally:
        for p in procs:
            p.kill()
        api.stop()
    out = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "environment": "services as local processes, objects in a real kube-apiserver v1.31 (envtest); a counting proxy stands in for the mesh",
           "all_passed": all(r["passed"] for r in res), "wall_s": round(time.time() - t0, 1), "results": res}
    (ROOT / "reports" / "discovery").mkdir(parents=True, exist_ok=True)
    (ROOT / "reports" / "discovery" / "discovery.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(json.dumps(out, indent=1), "\nlogs:", tmp)
    return 0 if out["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
