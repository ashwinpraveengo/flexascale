# Progress log

Updated 2026-12-22. Status words: **verified** (ran, passed), **simulated**, **prepared** (written and statically checked, never
run for real), **blocked**.

| Area | Status | Where |
|---|---|---|
| Windows setup without admin rights | verified | [WINDOWS_SETUP.md](WINDOWS_SETUP.md) |
| Independent recovery service, fencing | verified on a real API server; node failure blocked | [OPERATIONS.md](OPERATIONS.md) |
| Dependency discovery | verified on two applications as local processes | `scripts/verify_discovery.py` |
| Latency-aware hybrid controller | simulated; never run live on the shop | [POLICY_V10.md](POLICY_V10.md) |
| Baselines, tuning, three held-out tests, 30-minute runs | simulated, complete | same, §3, §5, §6, §8 |
| RL v10 | simulated, two seeds; not the default | same |
| DeepScaler comparison | blocked: needs a live Istio cluster | [RESEARCH_REPORT_V10.md](RESEARCH_REPORT_V10.md) |
| Energy and cost | estimates work; Kepler and OpenCost never run | `src/flexascale/evaluation/energy.py` |
| Helm chart 0.7.0 | verified: install, upgrade, kill, rollback, uninstall on a real API server, pods as local processes | `reports/helm/lifecycle.json` |
| Container images | blocked: Dockerfiles changed, never built | `deploy/*/Dockerfile` |
| Dashboard page | verified in the browser against a test API server | `dashboard/src/pages/Operations.tsx` |
| One-command live test on local Minikube | prepared; needs Docker | `scripts/windows/local.ps1` |
| Paper draft with figures | local draft, not compiled (no LaTeX here), authors open | `private/paper/` (not in git) |
| EKS files and guide | prepared; nothing created | [AWS_EKS_DEPLOYMENT.md](AWS_EKS_DEPLOYMENT.md) |

**Primary goal** (beat the default HPA consistently and be at least level with a tuned one, at lower cost and equal SLO):
**largely reached in simulation, unproven live.** v10.2 beats the default HPA in four of five workloads and the SLO-tuned HPA in all
five. It is about level with a custom-metric HPA. The cheapest tuned HPA costs less but violates the SLO longer. See POLICY_V10.md §8.

## Decisions

- The hybrid rule is the chart's default, not the RL model: it needs no PyTorch and gives a reason for each decision. It is not a
  claim that it beats a tuned HPA.
- v10.2 (tuned on p95 and with sustained load) is the default; v10.1 is `preset: cost`, v10 is `preset: v10`.
- All three sets of test seeds are used up. Further tuning is worth little before a live check of the simulator.
- The 16 shop services stay unchanged for the first EKS round.

## Defects found and fixed late

- The dashboard always showed 0 frozen HPAs, and its "autoscaling is at risk" banner could not appear, because the `frozen` flag was
  lost when the live view was built. Scaling, recovery and the audit read the flag elsewhere and were not affected.

- The simulated controller compared mean latency with an SLO on p95. This hid a weakness under sustained load until the 30-minute runs.

## Blockers

1. *Virtual Machine Platform* is off, and enabling it needs administrator rights and a restart: no Docker, Minikube, live runs, image
   builds or node-failure test. Commands: WINDOWS_SETUP.md §2.
2. AWS: deliberately not used.
3. Publication: waits for the patent cell. Check that the GitHub repository is private.
