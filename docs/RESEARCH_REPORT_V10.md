# FlexaScale 0.7: research report

*Internal draft, 2026-12-22. Do not publish or submit before patent-cell clearance.*

## Questions and answers

| Question | Answer | Evidence |
|---|---|---|
| Can services return to native autoscaling when the custom controller dies? | Yes, against a real API server with processes, not nodes: 10 of 10 failure scenarios; 8 s after a kill with an 8 s expiry, 35.5 s with the default | `reports/recovery/` |
| Did two controllers ever own one service? | Not in the recorded data: 0 conflicts in 64,307 service-steps of 147 live runs | `reports/ownership/audit.json` |
| Can dependencies be found without a hand-written list? | Where traffic is measured: 24 of 24 exercised calls on the shop and 5 of 5 on a second application, none invented. Without a mesh or traces only 9 of the shop's, and the gaps are reported | `reports/discovery/discovery.json` |
| Does the new controller beat the default HPA? | In simulation (v10.2, third held-out test), yes in four of five workloads: 2-17% fewer replica-hours. In the fifth the saving is not significant, but the SLO is violated 24 s less | [POLICY_V10.md](POLICY_V10.md) §8 |
| Does it beat a tuned HPA? | **Depends on the tuning.** Tuned for the SLO: yes in all five, 3-22% fewer replica-hours. With a custom metric: about level. Tuned for lowest cost: no, that HPA is cheaper but violates the SLO far longer under heavy load | same |
| Does the dependency graph improve scaling? | Hardly: about 1% under load on the shop, nothing measurable elsewhere | same |
| Does reinforcement learning help? | A little over its own starting rule on varied applications in the first test; not over the best HPA | [POLICY_V10.md](POLICY_V10.md) §3 |
| What does the controller cost? | 115 ms and 41 ms CPU per step, 47 MiB (16 services) | `reports/v10/overhead.json` |

## Method

1. Protocol, families, tuning budget and decision rule were written before tuning; six amendments were written before the test.
2. Every controller family got the same search budget. The hybrid had one advantage, disclosed in amendment 5.
3. Tuning on training episodes, selection on validation episodes. Three tests, each run once on its own unseen seeds: v10 (60 episodes per
   workload), v10.1 and v10.2 (120). Each version was designed after seeing the previous results, and every family got another tuning round.
4. Differences are paired by episode, with 95% bootstrap intervals. Every controller is reported.

## Threats to validity

- **Simulation only.** The machine cannot run a cluster at present, so v10 has no live result. Earlier live results (v7, v9) were
  on par with a tuned HPA.
- The simulator was fitted to one shop on one laptop; its heavy-load latencies are off by a factor of 3-4.
- "Random applications" come from this project's generator, not from real systems.
- Recovery was tested with killed processes and cut connections. Loss of a physical node or a cloud zone was not tested.
- Reaction time was measured in simulation only. Energy and cost are model estimates; no Kepler, OpenCost or billing data exists.

## Comparison with DeepScaler (ASE 2023)

Not run; no number in this project represents it. The published prototype (Python 3.6, PyTorch 1.13.1, tested on Kubernetes
1.23) needs Istio, Prometheus, Jaeger and Locust, and a per-service dataset collected on the target cluster before training. No
cluster can run here. No licence file was found in its repository, so its code was neither copied nor redistributed. A fair
comparison needs: the same cluster for all controllers, its own data collection and training, and the authors' permission. An
imitation in our simulator would not be DeepScaler and would be misleading under that name.

Sources: <https://arxiv.org/abs/2309.00859>, <https://github.com/SYSU-Workflow-Lab/DeepScaler>.

## Next experiments, in order

1. Local multi-node cluster (`scripts/windows/local.ps1`, not run yet): repeat the shop comparison live (default, tuned, custom-metric HPA, hybrid) and the node-failure test.
2. Compare the simulator's predictions with those runs before using it for further tuning.
3. EKS, unchanged 16 services, then a larger public application.
