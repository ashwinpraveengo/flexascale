#!/usr/bin/env python3
"""Watch who owns the HPAs of a live namespace (read-only) and report how long they stayed frozen after a failure.

    python scripts/watch_recovery.py --namespace flexascale-apps --seconds 600 --out reports/eks/node_failure.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from flexascale.k8s import annotations as A  # noqa: E402
from flexascale.k8s.rest import make_kube  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--namespace", required=True)
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--require-frozen", action="store_true", help="only check that something is frozen now")
    ap.add_argument("--out")
    a = ap.parse_args()
    kube, t0, rows, last = make_kube(), time.time(), [], None
    while time.time() - t0 < a.seconds:
        items = kube.list_items("hpa", a.namespace)
        if items is not None:
            tokens = {o["metadata"]["name"]: (o["metadata"].get("annotations") or {}).get(A.OWNER_TOKEN) for o in items
                      if (o["metadata"].get("annotations") or {}).get(A.FROZEN_BY)}
            if tokens != last:
                rows.append({"t": round(time.time() - t0, 2), "frozen": tokens})
                print(f"{rows[-1]['t']:7.1f}s frozen: {len(tokens)}", flush=True)
                last = tokens
            if a.require_frozen and tokens:
                return 0
            if not a.require_frozen and not tokens and any(r["frozen"] for r in rows):
                break
        time.sleep(0.5)
    if a.require_frozen:
        return 1
    ok = bool(rows) and not rows[-1]["frozen"] and any(r["frozen"] for r in rows)
    res = {"restored": ok, "seconds_until_nothing_frozen": rows[-1]["t"] if ok else None, "timeline": rows}
    if a.out:
        (ROOT / a.out).parent.mkdir(parents=True, exist_ok=True)
        (ROOT / a.out).write_text(json.dumps(res, indent=1), encoding="utf-8")
    print(json.dumps({k: res[k] for k in ("restored", "seconds_until_nothing_frozen")}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
