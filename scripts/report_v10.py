#!/usr/bin/env python3
"""Tables of a held-out test as Markdown (argument: test or test2). Decides nothing."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
D = json.loads((ROOT / f"reports/v10/{sys.argv[1] if len(sys.argv) > 1 else 'test'}_summary.json").read_text(encoding="utf-8"))
NAMES = {"live": "Shop, as in the live runs", "shop": "Shop, mixed scenarios", "load": "Shop, heavy load, shared database", "apps": "Random other applications", "heavy": "Shop, sustained heavy load"}


def cell(ci, base=None, unit="", d=1):
    m, lo, hi = (100 * x / base for x in ci) if base else ci
    s = f"{m:+.{d}f}{unit} [{lo:+.{d}f}, {hi:+.{d}f}]"
    return f"**{s}**" if lo > 0 or hi < 0 else s


for su, arms in D["suites"].items():
    ref = arms["hpa_default"]["mean"]
    print(f"\n**{NAMES[su]}**\n\n| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |\n|---|---|---|---|---|---|---|---|")
    for c, v in arms.items():
        m, d = v["mean"], v["minus"].get("hpa_default")
        print(f"| {c} | {m['replica_hours']:.2f} | {cell(d['replica_hours'], ref['replica_hours'], '%') if d else 'reference'} | {m['slo_violation_s']:.1f} | "
              f"{cell(d['slo_violation_s']) if d else 'reference'} | {m['p95_ms']:.0f} / {m['p99_ms']:.0f} | {m['node_hours']:.3f} | {m['energy_wh']:.2f} |")
print("\n**Hybrid (`hybrid/slo`) against each alternative**\n\n| workload | against | replica-hours | SLO violation (s) | p95 (ms) | failures (pp) |\n|---|---|---|---|---|---|")
for su, arms in D["suites"].items():
    for ref, d in arms["hybrid/slo"]["minus"].items():
        print(f"| {NAMES[su]} | {ref} | {cell(d['replica_hours'], arms[ref]['mean']['replica_hours'], '%')} | {cell(d['slo_violation_s'])} | {cell(d['p95_ms'], d=0)} | {cell(d['failure_pct'], d=2)} |")
