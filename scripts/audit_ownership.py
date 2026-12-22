#!/usr/bin/env python3
"""
Did every service have exactly one controller at every moment? Checked in the recorded evidence, not by assumption.

    python scripts/audit_ownership.py      # -> reports/ownership/audit.json

* Decision logs (reports/experiments/*/decisions.jsonl, live steps): one owner per service and step; nothing applied for
  a service that HPA owned.
* Observed HPA timelines of the failure tests (reports/recovery/logs/*/hpa_timeline.jsonl, read every 0.2 s): one owner
  token per HPA at a time, and no token ever returns after another one or a recovery replaced it.

"Mixed ownership" in a step means different services had different owners. It is how Auto mode works, and it is counted
here separately from a conflict, which is two owners for one service.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List

ROOT = Path(__file__).resolve().parents[1]


def audit_decisions(lines: Iterable[str]) -> Dict[str, Any]:
    owners: Dict[tuple, set] = defaultdict(set)
    dup: Counter = Counter()
    wrong: List[Dict[str, Any]] = []
    unreadable = applied = 0
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if d.get("type") != "decision" or d.get("mode") != "live":
            continue
        key = (d["ts"], d["step"], d["service"])
        owners[key].add(d.get("controller"))
        dup[key] += 1
        if d.get("applied"):
            applied += 1
            auto = d.get("auto") or {}
            if d.get("controller") != "flexascale" or auto.get("owner", "flexascale") != "flexascale":
                wrong.append({"step": d["step"], "service": d["service"], "controller": d.get("controller"), "auto_owner": auto.get("owner")})
    steps: Dict[tuple, set] = defaultdict(set)
    for (ts, step, _), who in owners.items():
        steps[ts, step] |= who
    return {"service_steps": len(owners), "steps": len(steps), "mixed_steps": sum(len(w) > 1 for w in steps.values()), "applied": applied,
            "conflicts": [list(k) for k, w in owners.items() if len(w) != 1 or None in w or dup[k] != 1], "applied_without_ownership": wrong,
            "unreadable_lines": unreadable}


def audit_timeline(lines: Iterable[str]) -> Dict[str, Any]:
    last: Dict[str, Any] = {}
    gone: Dict[str, set] = defaultdict(set)
    n, back = 0, []
    for line in lines:
        t, hpas = json.loads(line)
        for name, (frozen, token, *_rest) in hpas.items():
            n += 1
            token = token if frozen else None
            if token != last.get(name):
                if last.get(name):
                    gone[name].add(last[name])
                if token in gone[name]:
                    back.append({"t": t, "hpa": name, "token": token})
                last[name] = token
    return {"observations": n, "returned_tokens": back}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default="reports/experiments")
    ap.add_argument("--timelines", default="reports/recovery/logs")
    ap.add_argument("--out", default="reports/ownership/audit.json")
    a = ap.parse_args()
    runs, total = {}, Counter()
    for p in sorted((ROOT / a.runs).glob("*/decisions.jsonl")):
        with p.open(encoding="utf-8") as f:
            r = audit_decisions(f)
        if not r["service_steps"]:
            continue
        total.update({k: r[k] if isinstance(r[k], int) else len(r[k]) for k in r})
        total["runs"] += 1
        if r["mixed_steps"] or r["conflicts"] or r["applied_without_ownership"]:
            runs[p.parent.name] = r
    lines = {}
    for p in sorted((ROOT / a.timelines).glob("*/hpa_timeline.jsonl")):
        with p.open(encoding="utf-8") as f:
            lines[p.parent.name] = audit_timeline(x for x in f if x.strip())
    ok = not total["conflicts"] and not total["applied_without_ownership"] and not any(t["returned_tokens"] for t in lines.values())
    out = {"passed": ok, "live_runs": dict(total), "failure_test_timelines": lines, "runs_with_mixed_steps_or_findings": runs}
    dst = ROOT / a.out
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(json.dumps({"passed": ok, "live_runs": dict(total), "timeline_observations": sum(t["observations"] for t in lines.values()),
                      "returned_tokens": sum(len(t["returned_tokens"]) for t in lines.values())}, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
