"""``python -m flexascale.recovery --namespace shop --app shopping`` (see service.py)."""

from __future__ import annotations

import argparse
import signal
import sys

from flexascale.k8s.probes import serve
from flexascale.k8s.rest import make_kube
from flexascale.recovery.service import RecoveryService


def main() -> int:
    ap = argparse.ArgumentParser(prog="flexascale.recovery")
    ap.add_argument("--namespace", required=True, help="namespace of the target application")
    ap.add_argument("--app", required=True, help="application (policy) name")
    ap.add_argument("--identity")
    ap.add_argument("--grace-seconds", type=float, default=5.0)
    ap.add_argument("--poll-seconds", type=float, default=2.0)
    ap.add_argument("--leader-lease-seconds", type=int, default=10)
    ap.add_argument("--audit-log")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8081, help="0 disables the HTTP endpoint")
    a = ap.parse_args()
    service = RecoveryService(a.namespace, a.app, make_kube(), a.identity, grace_seconds=a.grace_seconds,
                              poll_seconds=a.poll_seconds, leader_lease_seconds=a.leader_lease_seconds, audit_path=a.audit_log)
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: service.stop())
    if a.port:
        serve(a.host, a.port, alive=service.alive, ready=service.ready, metrics=service.metrics, status=service.status)
    service.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
