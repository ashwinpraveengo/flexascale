"""
Hand control back before Helm changes or removes FlexaScale (chart hook: pre-upgrade, pre-rollback, pre-delete).

Scales the operator to 0 and waits until its pods are gone: it restores its HPAs and releases the Lease while it still has
its permissions. Then checks that no HPA or Deployment of the application is still frozen. If one is, the recovery service
gets time to restore it; if it remains, this exits with 1, so Helm stops instead of leaving a frozen HPA behind.

    python -m flexascale.recovery.handback --release-namespace flexascale-system --operator fs-operator --namespace shop --app shop
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Callable, List, Optional

from flexascale.k8s import annotations as A
from flexascale.k8s.kube import Kube
from flexascale.k8s.rest import make_kube


def frozen(kube: Kube, ns: str, app: str) -> Optional[List[str]]:
    out: List[str] = []
    for kind in ("hpa", "deployment"):
        items = kube.list_items(kind, ns)
        if items is None:
            return None
        out += [f"{kind}/{o['metadata']['name']}" for o in items
                if ((o["metadata"].get("annotations") or {}).get(A.FROZEN_BY)) == f"flexascale-{app}"]
    return out


def run(kube: Kube, release_ns: str, operator: str, selector: str, ns: str, app: str, timeout: float,
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> int:
    end = clock() + timeout
    obj, err = kube.lookup("deployment", release_ns, operator)
    if err:
        print(f"cannot read the operator Deployment: {err}")
        return 1
    if obj is not None:
        res = kube.scale(operator, release_ns, 0)
        if not res.ok:
            print(f"cannot scale the operator to 0: {res.stderr}")
            return 1
        while clock() < end:
            pods = kube.get_json("pod", release_ns, selector=selector)
            if pods is not None and not pods.get("items"):
                print("operator stopped")
                break
            sleep(1)
    while True:
        left = frozen(kube, ns, app)
        if left == []:
            print("hand-back complete: nothing is frozen")
            return 0
        if clock() >= end:
            print(f"still frozen after {timeout:.0f} s: {left if left is not None else 'cannot read the application namespace'}. "
                  "Not continuing: see docs/OPERATIONS.md, 'Restore by hand'")
            return 1
        sleep(1)


def main() -> int:
    ap = argparse.ArgumentParser(prog="flexascale.recovery.handback")
    for a in ("release-namespace", "operator", "namespace", "app"):
        ap.add_argument(f"--{a}", required=True)
    ap.add_argument("--selector", default="")
    ap.add_argument("--timeout", type=float, default=90)
    a = ap.parse_args()
    return run(make_kube(), a.release_namespace, a.operator, a.selector, a.namespace, a.app, a.timeout)


if __name__ == "__main__":
    sys.exit(main())
