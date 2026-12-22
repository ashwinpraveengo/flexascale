# v10: latency- and dependency-aware control. Protocol and results

## 1. Protocol (written on 2026-12-22, before any tuning run)

**Question.** Does FlexaScale v10 use fewer replica-hours than a default HPA and a *tuned* HPA at the same or better SLO?

**Where.** The application twin (`simulator/twin.py`), because no cluster can run on this machine at present
(virtualisation is switched off, docs/WINDOWS_SETUP.md). A twin result is a prediction, not a live result.

**Workloads** (`simulator/suites_v10.py`): `live` (test only), `shop`, `load`, `apps`. Seeds of the training, validation and
test splits are disjoint. `load` and half of `apps` contain services that wait on a shared database and injected
downstream or database slowdowns. The `load` twin is coarse: absolute latencies are typically off by 3-4x.

**Families, each tuned with the same budget** (80 random configurations, the 20 best again on all training episodes, the
8 best on validation, one winner):

| family | tuned |
|---|---|
| HPA default | nothing: 70% of request, 300 s |
| HPA tuned | one CPU target, scale-down window |
| HPA per service | CPU target relative to each limit, a multiplier for each shop service, window |
| HPA custom metric | CPU target, requests in progress per pod, window |
| CPU-limit rule | the v7/v9 rule: up target, down threshold |
| Hybrid v10 | the parameters of `control/hybrid.py` |

RL v9 is the shipped model, unchanged. RL v10 is trained on the training split and its checkpoint selected on validation.

**Score**: mean over the training suites of (v7 episode reward / |mean reward of the default HPA in that suite|). The reward
charges replicas, p95 inflation, SLO violation, failures and replica changes (docs/POLICY_V7.md).

**Test**: 60 episodes per suite, run once. Differences are paired by episode, with 95% bootstrap intervals. "Better"
needs the interval to exclude 0 on replica-hours **and** SLO-violation time not worse. Every controller is reported,
whichever wins. Nothing is changed after the test and then tested again on the same seeds.

## 2. Amendments (all before the test split was used)

1. **Workload generator.** The first tuning run (kept as `reports/v10/tuning_before_amendment1.json`) showed SLO violations
   for 60-97% of the time under *every* controller in `load` and `apps`. Holding every service at its maximum showed
   why: the database was asked for 2-14x its capacity, or the unloaded latency already exceeded the SLO. Such episodes
   cannot separate controllers. The database now peaks at 0.2-1.2x its capacity, event-loop-bound services are fixable
   within their maximum, and the unloaded latency of a random application is at most 300 ms. All families are tuned again.
2. **Hybrid.** On training episodes it lost replicas as soon as they had fixed the latency, because scale-down looked at
   CPU only. It now learns a service's request capacity from a successful experiment (`capacity_plan`), and services
   sharing a datastore do not repeat each other's failed experiments (`shared_mode`).
3. **Second selection rule.** The v7 reward trades SLO violations against replicas; the question in §1 does not. Every
   family is therefore selected twice from the same search: by reward, and by *cost at SLO* (replica-hours relative to the
   default HPA, with a penalty for more SLO-violation time than the default HPA's). The second is marked `/slo`.
4. **Hybrid.** It is given the end-to-end SLO of the entry service (`slo_margin`, `slo_cpu_target`).
5. **Second tuning round, for every family.** After round 1 the hybrid was level with the CPU-limit rule on validation
   (reward -0.508 against -0.495, cost at SLO 0.897 against 0.894). Training episodes showed why: tightening the CPU target
   while the SLO is at risk pays off, but not for services that do not cause the delay (`slo_min_excess_ms`). Every family
   then got 64 more configurations around its own finalists with the same selection steps. The hybrid's round also starts
   from two settings found by hand on training episodes; that is an advantage the HPA families did not get.
6. **Fixed before the test.** (a) p99, node-hours (pods packed on t3.large-sized nodes) and energy (a published linear
   power model) are also recorded; they are not used for any choice. (b) The controller that ships as the chart's default is
   the hybrid selected by cost at SLO. On validation it is level with the CPU-limit rule and the custom-metric HPA; it is
   preferred because it needs no per-application tuning run to know which services not to scale. That preference is not a
   performance claim. (c) RL v10 has two seeds of 1.2 million steps, warm-started from the CPU-limit rule.

## 3. Results of the held-out test (2026-12-22, run once, simulation)

**Answer to the question in §1: only in part.** Judged by the rule in §1 (replica-hours interval excludes 0, and SLO-violation
time not worse), for the shipped setting `hybrid/slo`:

| workload | against default HPA | against tuned HPA (cheapest setting) | against tuned HPA (SLO setting) |
|---|---|---|---|
| shop, live scenarios | **better**: 7.5% fewer | worse: 2.2% more | **better**: 4.7% fewer |
| shop, mixed | 12.7% fewer, but 0.6 s more violation on average (interval 0 to 1.5 s): not met on a strict reading | 4.2% more; violation 1.3 s shorter (interval includes 0) | 5.6% fewer, same 0.6 s caveat |
| heavy load, shared database | **no difference** | worse: 7.5% more | worse: 3.0% more |
| random applications | **better**: 12.9% fewer, 20 s less violation | a trade: twice the replicas, 83 s less violation | same replicas, 26 s less violation |

1. **The hybrid does not consistently beat a tuned HPA.** On the shop, the reward-tuned HPA is level with the cheapest
   controllers, and its SLO result cannot be told apart from the hybrid's. Most of the available gain there comes from tuning.
2. **It pays off where applications differ.** On random applications a tuned HPA is either cheap and violates the SLO much
   longer, or costs as much as the hybrid with 26 s more violation. The custom-metric HPA is the strongest alternative:
   17% more replicas than the hybrid, lower p95, and 24 s less violation (interval includes 0).
3. **With heavy load on a shared database, no controller shows a clear SLO gain over the default HPA**: every interval of the
   violation time includes 0. The hybrid uses more replicas than the tuned HPAs there, probably because of scale-up
   experiments that do not help (not analysed further).
4. **The dependency graph gives little.** Without it the hybrid gives identical results in all 120 `live` and `shop` episodes.
   Under heavy load the graph saves 0.05 replica-hours (2%, interval 0.01 to 0.10); on random applications nothing measurable.
5. **RL v10 is a small gain over the rule it was cloned from.** On random applications it uses 4% fewer replica-hours than
   `limit_rule/slo` with no more violation. Validation was best at 300,000 steps for seed 1; seed 2 never beat its starting
   point. It is not shipped as a default.

Points 4 and 5 were computed after the test from the same episodes; they were not planned as decision rules.

**Limits.** One simulator, written by this project, produced training, validation and test episodes: disjoint seeds do not
protect against errors of the simulator itself. The `load` twin is coarse. The intervals are not corrected for the number of
comparisons. The shop leaves little room: in steady browsing every listed controller stays at the minimum. Reaction time is not
recorded in the simulation. Energy and node-hours are estimates. **None of this has been confirmed on a cluster.**

Bold cells: the 95% interval excludes 0. Differences are absolute, or in % of the reference mean. Raw data:
`reports/v10/test_episodes.csv`.

**Shop, as in the live runs**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 1.48 | reference | 0.0 | reference | 167 / 256 | 0.100 | 0.63 |
| hpa_tuned | 1.34 | **-9.5% [-12.5, -6.8]** | 0.0 | +0.0 [+0.0, +0.0] | 176 / 267 | 0.083 | 0.54 |
| hpa_tuned/slo | 1.43 | **-2.9% [-4.0, -1.9]** | 0.0 | +0.0 [+0.0, +0.0] | 170 / 260 | 0.099 | 0.63 |
| hpa_per_service | 1.34 | **-9.5% [-12.5, -6.8]** | 0.0 | +0.0 [+0.0, +0.0] | 176 / 267 | 0.083 | 0.54 |
| hpa_per_service/slo | 1.46 | **-1.5% [-2.4, -0.5]** | 0.0 | +0.0 [+0.0, +0.0] | 167 / 256 | 0.100 | 0.63 |
| hpa_custom | 1.34 | **-9.4% [-12.4, -6.7]** | 0.0 | +0.0 [+0.0, +0.0] | 174 / 266 | 0.083 | 0.54 |
| hpa_custom/slo | 1.34 | **-9.4% [-12.3, -6.6]** | 0.0 | +0.0 [+0.0, +0.0] | 174 / 265 | 0.083 | 0.54 |
| limit_rule | 1.33 | **-9.8% [-13.0, -6.9]** | 0.0 | +0.0 [+0.0, +0.0] | 178 / 268 | 0.083 | 0.54 |
| limit_rule/slo | 1.40 | **-5.6% [-7.5, -3.7]** | 0.0 | +0.0 [+0.0, +0.0] | 170 / 259 | 0.089 | 0.57 |
| hybrid | 1.34 | **-9.4% [-12.4, -6.6]** | 0.0 | +0.0 [+0.0, +0.0] | 173 / 264 | 0.083 | 0.54 |
| hybrid/slo | 1.37 | **-7.5% [-9.7, -5.5]** | 0.0 | +0.0 [+0.0, +0.0] | 171 / 262 | 0.090 | 0.57 |
| hybrid_no_graph/slo | 1.37 | **-7.5% [-9.7, -5.5]** | 0.0 | +0.0 [+0.0, +0.0] | 171 / 262 | 0.090 | 0.57 |
| rl_v9 | 1.34 | **-9.6% [-12.7, -6.8]** | 0.0 | +0.0 [+0.0, +0.0] | 176 / 268 | 0.083 | 0.54 |
| rl_v10 | 1.41 | **-4.4% [-5.9, -3.0]** | 0.0 | +0.0 [+0.0, +0.0] | 170 / 259 | 0.092 | 0.59 |

**Shop, mixed scenarios**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 2.43 | reference | 0.0 | reference | 165 / 250 | 0.180 | 1.12 |
| hpa_tuned | 2.04 | **-16.2% [-21.7, -11.4]** | 1.9 | +1.9 [+0.0, +4.4] | 229 / 340 | 0.127 | 0.84 |
| hpa_tuned/slo | 2.25 | **-7.5% [-10.5, -5.0]** | 0.0 | +0.0 [+0.0, +0.0] | 166 / 252 | 0.157 | 1.00 |
| hpa_per_service | 2.04 | **-16.2% [-21.7, -11.4]** | 1.9 | +1.9 [+0.0, +4.5] | 229 / 340 | 0.128 | 0.84 |
| hpa_per_service/slo | 2.31 | **-5.0% [-7.4, -3.0]** | 0.0 | +0.0 [+0.0, +0.0] | 165 / 251 | 0.163 | 1.03 |
| hpa_custom | 2.05 | **-15.9% [-21.4, -11.4]** | 1.4 | +1.4 [+0.0, +3.3] | 218 / 333 | 0.128 | 0.85 |
| hpa_custom/slo | 2.06 | **-15.3% [-20.4, -10.9]** | 0.9 | +0.9 [+0.0, +2.2] | 194 / 323 | 0.130 | 0.86 |
| limit_rule | 2.04 | **-16.3% [-21.6, -11.6]** | 1.5 | +1.5 [+0.0, +3.5] | 223 / 335 | 0.127 | 0.84 |
| limit_rule/slo | 2.21 | **-9.0% [-12.3, -6.1]** | 0.0 | +0.0 [+0.0, +0.0] | 166 / 252 | 0.149 | 0.96 |
| hybrid | 2.05 | **-15.9% [-21.4, -11.2]** | 0.9 | +0.9 [+0.0, +2.1] | 194 / 326 | 0.128 | 0.85 |
| hybrid/slo | 2.12 | **-12.7% [-17.1, -9.0]** | 0.6 | +0.6 [+0.0, +1.5] | 175 / 293 | 0.136 | 0.89 |
| hybrid_no_graph/slo | 2.12 | **-12.7% [-16.9, -9.1]** | 0.6 | +0.6 [+0.0, +1.5] | 175 / 293 | 0.136 | 0.89 |
| rl_v9 | 2.04 | **-16.2% [-21.8, -11.2]** | 1.5 | +1.5 [+0.0, +3.5] | 222 / 335 | 0.127 | 0.84 |
| rl_v10 | 2.21 | **-9.2% [-12.6, -6.2]** | 0.0 | +0.0 [+0.0, +0.0] | 167 / 252 | 0.148 | 0.96 |

**Shop, heavy load, shared database**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 2.15 | reference | 28.2 | reference | 655 / 2380 | 0.147 | 0.90 |
| hpa_tuned | 2.00 | **-7.0% [-9.4, -5.0]** | 24.2 | -4.0 [-11.9, +1.2] | 780 / 2173 | 0.125 | 0.78 |
| hpa_tuned/slo | 2.09 | **-3.0% [-4.0, -2.1]** | 28.5 | +0.2 [-0.2, +0.8] | 668 / 2400 | 0.138 | 0.86 |
| hpa_per_service | 2.00 | **-7.0% [-9.4, -5.0]** | 24.2 | -4.0 [-12.3, +1.1] | 780 / 2173 | 0.125 | 0.78 |
| hpa_per_service/slo | 2.10 | **-2.6% [-3.5, -1.7]** | 24.7 | -3.6 [-10.3, +0.3] | 676 / 2357 | 0.138 | 0.86 |
| hpa_custom | 2.01 | **-6.5% [-8.6, -4.6]** | 25.8 | -2.5 [-7.6, +1.1] | 781 / 2216 | 0.127 | 0.79 |
| hpa_custom/slo | 2.18 | +1.3% [-1.2, +4.2] | 23.6 | -4.7 [-13.8, +0.5] | 567 / 2202 | 0.145 | 0.89 |
| limit_rule | 2.00 | **-7.0% [-9.4, -5.0]** | 24.2 | -4.0 [-12.4, +1.1] | 780 / 2173 | 0.125 | 0.78 |
| limit_rule/slo | 2.08 | **-3.4% [-4.4, -2.5]** | 28.7 | +0.4 [-0.1, +1.1] | 694 / 2393 | 0.138 | 0.85 |
| hybrid | 2.03 | **-5.5% [-7.7, -3.7]** | 26.6 | -1.7 [-6.3, +1.6] | 686 / 2286 | 0.128 | 0.80 |
| hybrid/slo | 2.15 | -0.1% [-2.5, +2.5] | 27.8 | -0.5 [-2.4, +0.9] | 640 / 2180 | 0.147 | 0.90 |
| hybrid_no_graph/slo | 2.20 | +2.1% [-1.2, +6.3] | 27.7 | -0.6 [-2.4, +0.9] | 634 / 2181 | 0.150 | 0.92 |
| rl_v9 | 2.00 | **-6.9% [-9.3, -5.0]** | 24.2 | -4.0 [-12.3, +1.0] | 780 / 2173 | 0.125 | 0.78 |
| rl_v10 | 2.10 | **-2.5% [-3.6, -1.6]** | 23.4 | -4.8 [-13.2, +0.1] | 631 / 2348 | 0.141 | 0.87 |

**Random other applications**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 3.48 | reference | 164.2 | reference | 3761 / 8535 | 0.242 | 2.13 |
| hpa_tuned | 1.52 | **-56.3% [-69.3, -44.4]** | 227.0 | **+62.8 [+37.6, +90.9]** | 6831 / 12445 | 0.133 | 1.24 |
| hpa_tuned/slo | 2.99 | **-14.0% [-18.0, -10.7]** | 169.9 | **+5.7 [+0.8, +11.9]** | 3994 / 8764 | 0.222 | 1.98 |
| hpa_per_service | 1.49 | **-57.2% [-70.8, -45.7]** | 228.4 | **+64.2 [+40.0, +90.8]** | 7189 / 12977 | 0.130 | 1.21 |
| hpa_per_service/slo | 3.08 | **-11.5% [-15.4, -8.3]** | 167.9 | +3.7 [-0.4, +9.3] | 3891 / 8673 | 0.223 | 2.00 |
| hpa_custom | 2.03 | **-41.8% [-51.9, -32.8]** | 199.7 | **+35.4 [+12.7, +59.5]** | 4279 / 9474 | 0.159 | 1.53 |
| hpa_custom/slo | 3.54 | +1.7% [-8.7, +12.2] | 119.5 | **-44.8 [-78.5, -14.3]** | 2056 / 6773 | 0.253 | 2.29 |
| limit_rule | 1.50 | **-57.0% [-70.0, -45.6]** | 224.8 | **+60.6 [+36.5, +86.2]** | 6951 / 12589 | 0.130 | 1.22 |
| limit_rule/slo | 2.92 | **-16.2% [-20.0, -12.6]** | 175.5 | +11.2 [-0.8, +26.2] | 3658 / 8408 | 0.222 | 1.98 |
| hybrid | 1.70 | **-51.0% [-63.3, -40.2]** | 208.0 | **+43.8 [+18.2, +71.8]** | 5658 / 10744 | 0.143 | 1.35 |
| hybrid/slo | 3.03 | **-12.9% [-18.2, -7.7]** | 143.8 | **-20.4 [-31.0, -11.3]** | 2912 / 7457 | 0.225 | 2.05 |
| hybrid_no_graph/slo | 3.02 | **-13.3% [-18.2, -8.8]** | 148.5 | **-15.8 [-23.0, -8.8]** | 2929 / 7532 | 0.226 | 2.05 |
| rl_v9 | 1.63 | **-53.2% [-65.5, -41.6]** | 215.8 | **+51.6 [+27.9, +78.6]** | 5753 / 11105 | 0.135 | 1.27 |
| rl_v10 | 2.80 | **-19.5% [-24.6, -14.9]** | 174.2 | +10.0 [-1.3, +24.7] | 3571 / 8418 | 0.215 | 1.94 |

**Hybrid (`hybrid/slo`) against each alternative**

| workload | against | replica-hours | SLO violation (s) | p95 (ms) | failures (pp) |
|---|---|---|---|---|---|
| Shop, as in the live runs | hpa_default | **-7.5% [-9.7, -5.5]** | +0.0 [+0.0, +0.0] | **+4 [+1, +6]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_tuned | **+2.2% [+1.2, +3.2]** | +0.0 [+0.0, +0.0] | **-5 [-8, -3]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_tuned/slo | **-4.7% [-6.0, -3.5]** | +0.0 [+0.0, +0.0] | **+1 [+0, +2]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_per_service/slo | **-6.2% [-7.9, -4.5]** | +0.0 [+0.0, +0.0] | **+4 [+2, +6]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_custom/slo | **+2.0% [+1.1, +3.0]** | +0.0 [+0.0, +0.0] | **-3 [-5, -1]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | limit_rule/slo | **-2.1% [-2.8, -1.5]** | +0.0 [+0.0, +0.0] | **+1 [+0, +2]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_default | **-12.7% [-17.1, -9.0]** | +0.6 [+0.0, +1.5] | **+10 [+2, +23]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_tuned | **+4.2% [+2.8, +5.7]** | -1.3 [-3.2, +0.0] | **-54 [-122, -4]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_tuned/slo | **-5.6% [-7.5, -4.0]** | +0.6 [+0.0, +1.5] | **+9 [+1, +22]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_per_service/slo | **-8.1% [-10.5, -5.8]** | +0.6 [+0.0, +1.5] | **+10 [+2, +23]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_custom/slo | **+3.1% [+2.1, +4.1]** | -0.3 [-0.8, +0.0] | **-19 [-48, -3]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | limit_rule/slo | **-4.1% [-5.6, -2.8]** | +0.6 [+0.0, +1.5] | **+9 [+1, +22]** | +0.00 [+0.00, +0.00] |
| Shop, heavy load, shared database | hpa_default | -0.1% [-2.5, +2.5] | -0.5 [-2.4, +0.9] | -15 [-63, +30] | +0.00 [-0.00, +0.01] |
| Shop, heavy load, shared database | hpa_tuned | **+7.5% [+4.5, +11.1]** | +3.5 [-0.8, +10.4] | **-140 [-273, -44]** | +0.02 [-0.02, +0.07] |
| Shop, heavy load, shared database | hpa_tuned/slo | **+3.0% [+0.7, +5.8]** | -0.8 [-2.6, +0.6] | -28 [-79, +15] | +0.00 [-0.02, +0.02] |
| Shop, heavy load, shared database | hpa_per_service/slo | **+2.6% [+0.4, +5.1]** | +3.1 [-0.3, +9.1] | -36 [-120, +16] | +0.01 [-0.00, +0.03] |
| Shop, heavy load, shared database | hpa_custom/slo | -1.3% [-3.6, +1.0] | +4.2 [-0.2, +11.5] | **+73 [+2, +165]** | +0.01 [-0.00, +0.03] |
| Shop, heavy load, shared database | limit_rule/slo | **+3.4% [+1.0, +6.2]** | -0.9 [-2.6, +0.3] | -54 [-132, +3] | +0.01 [-0.02, +0.04] |
| Random other applications | hpa_default | **-12.9% [-18.2, -7.7]** | **-20.4 [-31.0, -11.3]** | **-849 [-1281, -472]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_tuned | **+99.5% [+76.3, +125.3]** | **-83.2 [-110.2, -57.4]** | **-3918 [-5315, -2720]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_tuned/slo | +1.3% [-3.6, +6.8] | **-26.1 [-38.5, -15.1]** | **-1082 [-1549, -694]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_per_service/slo | -1.6% [-6.6, +3.8] | **-24.1 [-35.7, -13.8]** | **-978 [-1400, -611]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_custom/slo | **-14.3% [-22.0, -7.3]** | +24.3 [-4.2, +54.8] | **+856 [+433, +1339]** | +0.00 [+0.00, +0.00] |
| Random other applications | limit_rule/slo | +3.9% [-0.7, +9.0] | **-31.7 [-48.8, -16.7]** | **-746 [-1136, -400]** | +0.00 [+0.00, +0.00] |

## 4. Version 10.1: protocol (written before its tuning on validation and before any use of the new test seeds)

**Why.** §3 showed two weaknesses: more replicas than a tuned HPA on the shop, and wasted replicas under heavy load. New, each optional:

1. *Headroom* (`relax_*`): CPU may run higher while the application is far from its SLO.
2. *Blame* (`risk_share`): when the SLO is at risk, only services that cause a minimum share of all waiting time are tightened.
3. *Check* (`risk_check`): tightening is an experiment on the whole application and stops for a while if it did not help.

They were designed on training episodes. The ideas come from the first test's results, so its seeds are not used again.

**Tuning.** Every family gets the same third round (192 mutations of its earlier finalists, then 48 training episodes, then 80 validation
episodes) and keeps its earlier winner if that is still better. Two selections as before: reward and cost at SLO.

**Test.** 120 new episodes per workload (seeds `test2`), once, all controllers, paired by episode, 95% bootstrap intervals.
The controller under test is `hybrid/slo`. "Better" than a reference: the replica-hours interval is below 0, and SLO-violation time is not
worse. *Not worse* now has a definition: the upper end of the interval is at most 3 s per episode (1% of a 5-minute run). The first test
lacked one. §1's strict reading (average not above the reference) is reported too.

## 5. Version 10.1: results (2026-12-22, second held-out test, run once, simulation)

`hybrid/slo` by the rule in §4. Replica-hours, then SLO-violation time per episode:

| workload | default HPA | tuned HPA, cheapest | tuned HPA, SLO setting | custom-metric HPA, SLO setting | v10 |
|---|---|---|---|---|---|
| shop, live | **better**: -9.1% | +0.5%, same | **better**: -4.1% | +0.3%, same | **better**: -1.5% |
| shop, mixed | **better**: -13.6%, +0.6 s | +1.6%, -0.5 s | **better**: -5.7%, +0.5 s | +0.5%, +0.1 s | **better**: -1.7%, +0.3 s |
| heavy load | -4.5%, +2.7 s (up to +6.8): *not worse* fails | +2.3%, **9.2 s less** | level | -4.8%, but 4.8 s more | -3.5%, -3.2 s (up to +6.1) |
| random apps | -19.4%, -2.1 s (up to +4.0): fails the 3 s limit, passes the strict reading | +80%, **62 s less** | level, **15 s less** | -17.8%, but 44 s more | -8.4%, but 9.4 s more |

1. **The goal of §1 is closer, not reached.** Against the default HPA the rule is met in two of four workloads. On average it needs
   fewer replicas in all four. Against the cheapest tuned HPA it still needs 0.5-1.6% more on the shop (v10: 2.2-4.2%).
2. **One setting works across workloads.** Each HPA setting has a workload where it does badly: the cheapest one violates the SLO 60 s longer
   on random applications, the SLO setting costs 4-6% more on the shop. The hybrid is close to the better one in each case.
3. **The custom-metric HPA is the strongest rival.** It protects the SLO clearly better on random applications, for more replicas.
4. **v10.1 is not better than v10 everywhere.** On random applications it saves replicas and violates the SLO 9.4 s longer. The v10 setting
   is therefore kept as `controller_rule: {type: hybrid, preset: v10}` (v10.1 itself is now `preset: cost`; the default is v10.2, §8).
5. **What helped is headroom.** In the selected setting the tighter target at risk, and with it blame and check, is switched off. The dependency
   graph changes replica-hours by 0.8% under heavy load and by nothing measurable elsewhere.

After the test two things were added that the simulation cannot show: a fixed CPU target when no SLO is configured
(`target_without_slo`; 40 test episodes were recomputed, none changed) and the presets. The limits of §3 apply unchanged.


**Shop, as in the live runs**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 1.48 | reference | 0.0 | reference | 167 / 256 | 0.100 | 0.63 |
| hpa_tuned | 1.34 | **-9.5% [-11.6, -7.6]** | 0.0 | +0.0 [+0.0, +0.0] | 176 / 268 | 0.083 | 0.54 |
| hpa_tuned/slo | 1.40 | **-5.3% [-6.5, -4.1]** | 0.0 | +0.0 [+0.0, +0.0] | 171 / 261 | 0.090 | 0.58 |
| hpa_per_service | 1.34 | **-9.5% [-11.7, -7.6]** | 0.0 | +0.0 [+0.0, +0.0] | 176 / 268 | 0.083 | 0.54 |
| hpa_per_service/slo | 1.43 | **-3.2% [-3.9, -2.5]** | 0.0 | +0.0 [+0.0, +0.0] | 167 / 256 | 0.100 | 0.63 |
| hpa_custom | 1.34 | **-9.4% [-11.5, -7.4]** | 0.0 | +0.0 [+0.0, +0.0] | 175 / 266 | 0.083 | 0.54 |
| hpa_custom/slo | 1.34 | **-9.4% [-11.4, -7.4]** | 0.0 | +0.0 [+0.0, +0.0] | 174 / 265 | 0.083 | 0.54 |
| limit_rule | 1.33 | **-9.8% [-12.1, -7.7]** | 0.0 | +0.0 [+0.0, +0.0] | 178 / 268 | 0.083 | 0.54 |
| limit_rule/slo | 1.40 | **-5.6% [-6.9, -4.3]** | 0.0 | +0.0 [+0.0, +0.0] | 170 / 259 | 0.090 | 0.58 |
| hybrid | 1.34 | **-9.6% [-11.7, -7.6]** | 0.0 | +0.0 [+0.0, +0.0] | 175 / 267 | 0.083 | 0.54 |
| hybrid/slo | 1.34 | **-9.1% [-11.1, -7.2]** | 0.0 | +0.0 [+0.0, +0.0] | 173 / 264 | 0.083 | 0.54 |
| hybrid_no_graph/slo | 1.34 | **-9.1% [-11.1, -7.2]** | 0.0 | +0.0 [+0.0, +0.0] | 173 / 264 | 0.083 | 0.54 |
| rl_v9 | 1.34 | **-9.6% [-11.8, -7.5]** | 0.0 | +0.0 [+0.0, +0.0] | 176 / 268 | 0.083 | 0.54 |
| rl_v10 | 1.41 | **-4.3% [-5.3, -3.4]** | 0.0 | +0.0 [+0.0, +0.0] | 170 / 259 | 0.091 | 0.58 |
| hybrid_v10/slo | 1.36 | **-7.8% [-9.3, -6.3]** | 0.0 | +0.0 [+0.0, +0.0] | 172 / 263 | 0.089 | 0.57 |

**Shop, mixed scenarios**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 2.39 | reference | 0.2 | reference | 167 / 272 | 0.164 | 1.03 |
| hpa_tuned | 2.03 | **-15.0% [-19.5, -11.0]** | 1.3 | **+1.1 [+0.1, +2.4]** | 209 / 321 | 0.127 | 0.83 |
| hpa_tuned/slo | 2.19 | **-8.4% [-11.2, -6.2]** | 0.3 | +0.0 [+0.0, +0.1] | 172 / 279 | 0.145 | 0.93 |
| hpa_per_service | 2.03 | **-14.9% [-19.5, -11.0]** | 1.3 | **+1.1 [+0.1, +2.4]** | 209 / 321 | 0.127 | 0.83 |
| hpa_per_service/slo | 2.21 | **-7.4% [-9.9, -5.4]** | 0.2 | +0.0 [+0.0, +0.0] | 167 / 272 | 0.146 | 0.93 |
| hpa_custom | 2.04 | **-14.7% [-19.2, -10.9]** | 1.1 | **+0.8 [+0.1, +1.8]** | 207 / 320 | 0.127 | 0.83 |
| hpa_custom/slo | 2.05 | **-14.1% [-18.2, -10.4]** | 0.7 | **+0.5 [+0.1, +1.0]** | 189 / 306 | 0.131 | 0.85 |
| limit_rule | 2.03 | **-15.2% [-19.7, -11.1]** | 1.2 | **+1.0 [+0.1, +2.1]** | 211 / 324 | 0.127 | 0.83 |
| limit_rule/slo | 2.19 | **-8.5% [-11.4, -6.1]** | 0.2 | -0.1 [-0.2, +0.0] | 165 / 261 | 0.145 | 0.93 |
| hybrid | 2.03 | **-15.0% [-19.5, -11.1]** | 0.6 | **+0.3 [+0.0, +0.7]** | 181 / 315 | 0.127 | 0.83 |
| hybrid/slo | 2.06 | **-13.6% [-17.6, -10.2]** | 0.8 | **+0.6 [+0.0, +1.3]** | 184 / 304 | 0.134 | 0.87 |
| hybrid_no_graph/slo | 2.06 | **-13.6% [-17.6, -10.2]** | 0.8 | **+0.6 [+0.0, +1.3]** | 184 / 304 | 0.134 | 0.87 |
| rl_v9 | 2.03 | **-15.1% [-19.7, -11.0]** | 1.3 | **+1.1 [+0.1, +2.5]** | 209 / 320 | 0.127 | 0.83 |
| rl_v10 | 2.20 | **-8.0% [-10.7, -5.8]** | 0.2 | -0.1 [-0.2, +0.0] | 165 / 261 | 0.148 | 0.94 |
| hybrid_v10/slo | 2.10 | **-12.2% [-15.8, -9.2]** | 0.5 | +0.2 [+0.0, +0.6] | 173 / 292 | 0.140 | 0.90 |

**Shop, heavy load, shared database**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 2.11 | reference | 24.0 | reference | 703 / 2224 | 0.143 | 0.87 |
| hpa_tuned | 1.97 | **-6.7% [-8.4, -5.1]** | 36.0 | **+12.0 [+3.5, +23.0]** | 725 / 2113 | 0.123 | 0.76 |
| hpa_tuned/slo | 2.03 | **-3.8% [-4.8, -2.9]** | 25.6 | **+1.5 [+0.0, +3.4]** | 678 / 2112 | 0.133 | 0.81 |
| hpa_per_service | 1.97 | **-6.7% [-8.4, -5.1]** | 36.0 | **+12.0 [+3.5, +23.5]** | 725 / 2113 | 0.123 | 0.76 |
| hpa_per_service/slo | 2.02 | **-4.6% [-5.8, -3.4]** | 23.9 | -0.2 [-1.5, +1.0] | 676 / 1997 | 0.127 | 0.79 |
| hpa_custom | 1.99 | **-5.7% [-7.2, -4.4]** | 35.5 | **+11.4 [+3.0, +23.0]** | 744 / 2233 | 0.125 | 0.78 |
| hpa_custom/slo | 2.12 | +0.3% [-1.8, +2.8] | 21.9 | -2.1 [-4.6, +0.2] | 592 / 2027 | 0.137 | 0.84 |
| limit_rule | 1.97 | **-6.7% [-8.5, -5.1]** | 36.0 | **+12.0 [+3.5, +23.5]** | 725 / 2113 | 0.123 | 0.76 |
| limit_rule/slo | 2.03 | **-3.8% [-4.8, -2.9]** | 25.1 | +1.0 [-0.7, +3.3] | 681 / 2155 | 0.131 | 0.81 |
| hybrid | 1.99 | **-5.7% [-7.3, -4.3]** | 33.4 | **+9.4 [+1.9, +20.6]** | 713 / 2063 | 0.125 | 0.78 |
| hybrid/slo | 2.02 | **-4.5% [-5.6, -3.5]** | 26.8 | +2.7 [-0.1, +6.8] | 676 / 2085 | 0.128 | 0.79 |
| hybrid_no_graph/slo | 2.04 | **-3.7% [-5.0, -2.3]** | 26.8 | +2.8 [-0.2, +6.5] | 676 / 2089 | 0.129 | 0.80 |
| rl_v9 | 1.97 | **-6.6% [-8.2, -5.1]** | 36.0 | **+12.0 [+3.6, +23.6]** | 725 / 2113 | 0.123 | 0.76 |
| rl_v10 | 2.05 | **-3.1% [-4.0, -2.3]** | 24.1 | +0.1 [-1.1, +1.2] | 728 / 2247 | 0.133 | 0.82 |
| hybrid_v10/slo | 2.09 | -1.1% [-3.0, +1.3] | 30.0 | +6.0 [-1.7, +17.8] | 701 / 2140 | 0.136 | 0.84 |

**Random other applications**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 3.46 | reference | 160.7 | reference | 3430 / 7307 | 0.251 | 2.13 |
| hpa_tuned | 1.55 | **-55.2% [-62.8, -47.8]** | 220.4 | **+59.7 [+43.4, +77.5]** | 6202 / 11550 | 0.136 | 1.22 |
| hpa_tuned/slo | 2.74 | **-20.6% [-23.5, -18.0]** | 173.7 | **+13.0 [+6.8, +20.3]** | 3791 / 8015 | 0.207 | 1.83 |
| hpa_per_service | 1.52 | **-56.0% [-63.8, -48.5]** | 224.2 | **+63.5 [+45.7, +82.7]** | 6421 / 11770 | 0.134 | 1.20 |
| hpa_per_service/slo | 3.02 | **-12.6% [-14.9, -10.5]** | 166.4 | **+5.7 [+2.0, +10.4]** | 3653 / 7808 | 0.224 | 1.95 |
| hpa_custom | 2.04 | **-40.9% [-46.9, -35.1]** | 189.6 | **+28.9 [+13.5, +44.0]** | 4163 / 9057 | 0.165 | 1.52 |
| hpa_custom/slo | 3.39 | -2.0% [-7.9, +4.3] | 114.5 | **-46.2 [-66.3, -27.5]** | 2091 / 6374 | 0.247 | 2.19 |
| limit_rule | 1.52 | **-56.1% [-63.9, -48.6]** | 220.2 | **+59.5 [+42.5, +78.2]** | 6584 / 12216 | 0.134 | 1.21 |
| limit_rule/slo | 2.81 | **-18.7% [-21.5, -16.2]** | 170.0 | **+9.2 [+3.2, +16.2]** | 3492 / 7791 | 0.211 | 1.87 |
| hybrid | 1.66 | **-52.1% [-59.7, -45.0]** | 214.6 | **+53.9 [+35.9, +72.8]** | 5654 / 10820 | 0.140 | 1.27 |
| hybrid/slo | 2.79 | **-19.4% [-22.4, -16.3]** | 158.6 | -2.1 [-8.3, +4.2] | 3117 / 7424 | 0.210 | 1.89 |
| hybrid_no_graph/slo | 2.80 | **-19.0% [-22.0, -16.1]** | 158.1 | -2.6 [-8.0, +2.8] | 3140 / 7428 | 0.211 | 1.89 |
| rl_v9 | 1.61 | **-53.3% [-60.9, -45.9]** | 211.7 | **+51.0 [+35.5, +67.7]** | 5462 / 10513 | 0.138 | 1.25 |
| rl_v10 | 2.74 | **-20.8% [-23.9, -17.9]** | 165.3 | +4.6 [-0.5, +10.5] | 3400 / 7598 | 0.207 | 1.84 |
| hybrid_v10/slo | 3.04 | **-12.0% [-15.4, -8.8]** | 149.2 | **-11.5 [-19.8, -3.9]** | 2892 / 7085 | 0.227 | 2.01 |

**Hybrid (`hybrid/slo`) against each alternative**

| workload | against | replica-hours | SLO violation (s) | p95 (ms) | failures (pp) |
|---|---|---|---|---|---|
| Shop, as in the live runs | hpa_default | **-9.1% [-11.1, -7.2]** | +0.0 [+0.0, +0.0] | **+5 [+4, +7]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_tuned | **+0.5% [+0.3, +0.7]** | +0.0 [+0.0, +0.0] | **-3 [-5, -2]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_tuned/slo | **-4.1% [-4.9, -3.2]** | +0.0 [+0.0, +0.0] | **+2 [+1, +3]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_per_service/slo | **-6.1% [-7.5, -4.8]** | +0.0 [+0.0, +0.0] | **+6 [+4, +8]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_custom/slo | **+0.3% [+0.1, +0.4]** | +0.0 [+0.0, +0.0] | **-1 [-2, -1]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | limit_rule/slo | **-3.8% [-4.5, -3.0]** | +0.0 [+0.0, +0.0] | **+3 [+2, +4]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_default | **-13.6% [-17.6, -10.2]** | **+0.6 [+0.0, +1.3]** | **+18 [+5, +34]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_tuned | **+1.6% [+1.0, +2.4]** | -0.5 [-1.2, +0.0] | **-25 [-53, -6]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_tuned/slo | **-5.7% [-7.2, -4.2]** | +0.5 [+0.0, +1.3] | **+12 [+1, +28]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_per_service/slo | **-6.7% [-8.8, -4.9]** | **+0.6 [+0.0, +1.3]** | **+17 [+5, +33]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_custom/slo | **+0.5% [+0.3, +0.9]** | +0.1 [-0.1, +0.4] | -5 [-20, +7] | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | limit_rule/slo | **-5.6% [-7.2, -4.1]** | **+0.7 [+0.1, +1.4]** | **+19 [+6, +35]** | +0.00 [+0.00, +0.00] |
| Shop, heavy load, shared database | hpa_default | **-4.5% [-5.6, -3.5]** | +2.7 [-0.1, +6.8] | -27 [-81, +17] | **-0.02 [-0.04, -0.00]** |
| Shop, heavy load, shared database | hpa_tuned | **+2.3% [+1.3, +3.7]** | **-9.2 [-20.5, -1.7]** | **-49 [-85, -14]** | +0.00 [-0.01, +0.01] |
| Shop, heavy load, shared database | hpa_tuned/slo | -0.7% [-1.6, +0.3] | +1.2 [-1.1, +4.7] | -2 [-30, +25] | -0.00 [-0.02, +0.01] |
| Shop, heavy load, shared database | hpa_per_service/slo | +0.1% [-0.7, +1.1] | +2.9 [-0.4, +7.8] | +0 [-33, +28] | **+0.02 [+0.00, +0.04]** |
| Shop, heavy load, shared database | hpa_custom/slo | **-4.8% [-7.0, -2.8]** | **+4.8 [+1.5, +9.5]** | +84 [-4, +231] | +0.01 [-0.00, +0.03] |
| Shop, heavy load, shared database | limit_rule/slo | -0.7% [-1.6, +0.3] | +1.7 [-0.3, +5.3] | -5 [-44, +28] | -0.01 [-0.03, +0.01] |
| Random other applications | hpa_default | **-19.4% [-22.4, -16.3]** | -2.1 [-8.3, +4.2] | **-313 [-511, -121]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_tuned | **+79.8% [+67.1, +93.8]** | **-61.8 [-78.1, -46.0]** | **-3085 [-3889, -2358]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_tuned/slo | +1.5% [-1.0, +4.0] | **-15.1 [-22.8, -8.2]** | **-674 [-924, -453]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_per_service/slo | **-7.8% [-10.3, -5.4]** | **-7.8 [-15.2, -1.2]** | **-535 [-760, -342]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_custom/slo | **-17.8% [-23.3, -12.7]** | **+44.2 [+27.0, +63.2]** | **+1027 [+671, +1433]** | +0.00 [+0.00, +0.00] |
| Random other applications | limit_rule/slo | -0.8% [-3.1, +1.4] | **-11.3 [-18.8, -4.4]** | **-375 [-573, -207]** | +0.00 [+0.00, +0.00] |

## 6. Longer and heavier runs: protocol (written before running)

The reviewers asked for more than 25-40 users and 5 minutes. `scripts/long_run_v10.py`, simulation: the shop twin with the shared database
(`shopping_v10`), all six scenarios, 50, 75 and 100 users, **30 minutes** each, 10 repetitions with a varied request mix (180 runs per
controller). Settings are exactly those of §5; nothing is tuned for these runs. Paired by run, 95% bootstrap intervals, per user
level. The rule for *better* is that of §4 with 1% of the longer run (18 s) as the limit for the violation time. *Reaction time*: from the flash-sale step to
the first higher replica request, in flash-sale runs; runs without a scale-up within 5 minutes are counted separately. 75 and 100 users
are beyond the range in which the twin was fitted against live runs, so these are predictions with an unknown error.

**Added after the first of these runs.** With the fitted database, its peak demand was 0.8-15 times its capacity, and every controller violated
the SLO for more than half of the time. Those runs are reported, but they cannot show how a controller scales the services. A second
condition was therefore added before it was run: the same runs with a database sized so that its peak load is 60% of its capacity, as one
would provision it on a real cluster. Settings, runs and rule are unchanged.

### Results, database as fitted

**50 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 9.16 | 0.68 | 13511 / 22353 | 944 | 1.46% | - (10 of 10 none) | +0.6% [-4.7, +6.5] | +11 [-10, +40] |
| hpa_tuned | 8.00 | 0.50 | 7452 / 11891 | 948 | 0.42% | - (10 of 10 none) | +15.2% [+10.1, +21.3] | +7 [-14, +33] |
| hpa_tuned/slo | 8.68 | 0.63 | 13801 / 22895 | 970 | 1.79% | 95 (5 of 10 none) | +6.1% [+1.1, +12.2] | -16 [-37, +1] |
| hpa_per_service/slo | 8.68 | 0.52 | 11935 / 19730 | 931 | 0.48% | 72 | +6.2% [+1.5, +11.7] | +24 [+3, +53] |
| hpa_custom/slo | 15.89 | 1.07 | 6889 / 12022 | 919 | 0.05% | 20 | -42.0% [-52.2, -32.0] | +36 [+11, +68] |
| limit_rule/slo | 8.62 | 0.60 | 13087 / 21910 | 970 | 1.72% | 75 (4 of 10 none) | +6.9% [+1.8, +12.8] | -16 [-37, +1] |
| hybrid/slo | 9.21 | 0.64 | 11504 / 19299 | 954 | 1.23% | 25 | - | - |
| hybrid_v10/slo | 9.81 | 0.72 | 11661 / 19661 | 940 | 1.35% | 25 (2 of 10 none) | -6.1% [-10.4, -2.1] | +15 [-7, +43] |
| rl_v10 | 8.94 | 0.65 | 12136 / 20229 | 970 | 1.42% | 30 | +3.1% [-0.2, +6.6] | -16 [-37, +2] |

**75 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 9.58 | 0.70 | 17096 / 29143 | 1159 | 3.24% | 132 (6 of 10 none) | +4.9% [-1.7, +12.4] | -57 [-89, -28] |
| hpa_tuned | 8.00 | 0.50 | 11338 / 18041 | 1150 | 3.99% | - (10 of 10 none) | +25.5% [+18.8, +33.5] | -48 [-78, -23] |
| hpa_tuned/slo | 8.74 | 0.66 | 15069 / 25551 | 1160 | 3.55% | 110 (7 of 10 none) | +14.9% [+8.0, +22.9] | -58 [-89, -30] |
| hpa_per_service/slo | 8.86 | 0.62 | 16261 / 27233 | 1083 | 1.85% | 65 (5 of 10 none) | +13.4% [+6.9, +21.0] | +19 [-7, +49] |
| hpa_custom/slo | 18.74 | 1.28 | 8935 / 15841 | 1108 | 0.13% | 20 | -46.4% [-55.4, -37.6] **better** | -6 [-23, +9] |
| limit_rule/slo | 8.70 | 0.66 | 14755 / 25396 | 1158 | 3.59% | 135 (7 of 10 none) | +15.4% [+8.7, +23.5] | -56 [-87, -28] |
| hybrid/slo | 10.04 | 0.77 | 13886 / 23988 | 1102 | 2.95% | 25 (2 of 10 none) | - | - |
| hybrid_v10/slo | 11.62 | 0.88 | 14571 / 25577 | 1130 | 3.50% | 25 | -13.6% [-18.0, -9.1] **better** | -28 [-54, -3] |
| rl_v10 | 9.43 | 0.70 | 14161 / 24137 | 1126 | 3.10% | 25 (1 of 10 none) | +6.4% [+1.7, +11.6] | -24 [-49, -1] |

**100 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 9.85 | 0.72 | 23382 / 40532 | 1289 | 6.35% | 118 (8 of 10 none) | +9.7% [+3.2, +17.2] | -49 [-105, -2] |
| hpa_tuned | 8.00 | 0.50 | 15076 / 23783 | 1402 | 10.65% | - (10 of 10 none) | +35.1% [+27.1, +44.2] | -162 [-261, -76] |
| hpa_tuned/slo | 8.85 | 0.67 | 19130 / 33216 | 1294 | 8.70% | - (10 of 10 none) | +22.1% [+15.1, +30.1] | -54 [-96, -16] |
| hpa_per_service/slo | 8.96 | 0.65 | 21480 / 35926 | 1271 | 3.27% | - (10 of 10 none) | +20.6% [+13.8, +28.3] | -31 [-80, +11] |
| hpa_custom/slo | 21.16 | 1.39 | 10296 / 18691 | 1217 | 0.45% | 20 | -48.9% [-56.1, -42.1] | +23 [-1, +60] |
| limit_rule/slo | 8.82 | 0.67 | 19332 / 33816 | 1296 | 8.86% | - (10 of 10 none) | +22.6% [+15.6, +30.9] | -56 [-102, -19] |
| hybrid/slo | 10.81 | 0.85 | 17979 / 31646 | 1240 | 6.36% | 15 (4 of 10 none) | - | - |
| hybrid_v10/slo | 12.91 | 0.97 | 19205 / 33530 | 1217 | 6.07% | 20 | -16.3% [-22.9, -10.1] | +23 [-2, +51] |
| rl_v10 | 9.63 | 0.71 | 18001 / 31032 | 1252 | 7.31% | 15 (2 of 10 none) | +12.2% [+7.7, +17.2] | -12 [-42, +15] |

### Results, database sized for the load

**50 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 12.25 | 0.95 | 501 / 1055 | 108 | 0.00% | 50 | -23.0% [-25.9, -19.9] | +261 [+110, +427] |
| hpa_tuned | 8.00 | 0.50 | 2227 / 3466 | 718 | 0.00% | - (10 of 10 none) | +18.0% [+13.6, +22.4] | -349 [-508, -209] |
| hpa_tuned/slo | 10.15 | 0.85 | 1039 / 1797 | 487 | 0.00% | 50 | -7.0% [-9.4, -4.7] **better** | -117 [-188, -59] |
| hpa_per_service/slo | 10.87 | 0.79 | 450 / 968 | 77 | 0.00% | 50 | -13.2% [-15.9, -10.4] | +293 [+143, +461] |
| hpa_custom/slo | 10.21 | 0.75 | 505 / 1179 | 110 | 0.00% | 35 | -7.6% [-9.7, -5.7] | +260 [+136, +398] |
| limit_rule/slo | 10.04 | 0.83 | 1034 / 1754 | 484 | 0.00% | 25 | -6.0% [-8.3, -3.7] **better** | -115 [-182, -54] |
| hybrid/slo | 9.44 | 0.66 | 676 / 1386 | 370 | 0.00% | 25 | - | - |
| hybrid_v10/slo | 9.58 | 0.71 | 664 / 1329 | 183 | 0.00% | 25 | -1.5% [-3.7, +0.2] | +187 [+55, +338] |
| rl_v10 | 10.52 | 0.84 | 487 / 984 | 122 | 0.00% | 25 | -10.2% [-11.9, -8.7] | +248 [+97, +409] |

**75 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 14.62 | 1.06 | 570 / 1389 | 176 | 0.00% | 42 | -26.5% [-29.5, -23.6] | +30 [-32, +101] |
| hpa_tuned | 8.04 | 0.50 | 3231 / 4940 | 782 | 0.00% | - (10 of 10 none) | +33.5% [+26.5, +40.3] | -576 [-754, -408] |
| hpa_tuned/slo | 11.06 | 0.91 | 1622 / 2698 | 692 | 0.00% | 42 | -2.9% [-5.4, -0.4] **better** | -486 [-659, -322] |
| hpa_per_service/slo | 12.53 | 0.93 | 492 / 1232 | 141 | 0.00% | 42 | -14.3% [-16.3, -12.3] | +65 [+18, +131] |
| hpa_custom/slo | 11.94 | 0.91 | 639 / 1512 | 151 | 0.00% | 28 | -10.0% [-12.4, -7.6] | +56 [+3, +118] |
| limit_rule/slo | 10.97 | 0.91 | 1663 / 2659 | 691 | 0.00% | 25 | -2.1% [-4.4, +0.3] | -485 [-658, -313] |
| hybrid/slo | 10.74 | 0.76 | 713 / 1754 | 206 | 0.00% | 25 | - | - |
| hybrid_v10/slo | 10.48 | 0.75 | 924 / 1718 | 270 | 0.00% | 25 | +2.5% [+0.9, +4.1] | -64 [-161, +35] |
| rl_v10 | 11.99 | 0.94 | 582 / 1245 | 155 | 0.00% | 25 | -10.4% [-11.5, -9.3] | +51 [+22, +84] |

**100 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 16.84 | 1.16 | 866 / 1877 | 274 | 0.00% | 35 | -30.6% [-33.5, -27.9] | +81 [+8, +161] |
| hpa_tuned | 8.15 | 0.50 | 4110 / 6207 | 882 | 0.00% | - (10 of 10 none) | +43.3% [+34.2, +52.8] | -527 [-690, -371] |
| hpa_tuned/slo | 12.11 | 0.93 | 2111 / 3310 | 737 | 0.00% | 35 | -3.5% [-6.8, +0.2] | -382 [-549, -228] |
| hpa_per_service/slo | 14.01 | 1.02 | 737 / 1684 | 144 | 0.00% | 35 | -16.6% [-18.7, -14.6] | +210 [+119, +315] |
| hpa_custom/slo | 13.36 | 1.00 | 720 / 1648 | 180 | 0.00% | 20 | -12.5% [-14.5, -10.5] | +175 [+94, +262] |
| limit_rule/slo | 11.80 | 0.92 | 2437 / 3805 | 751 | 0.00% | 20 | -0.9% [-4.5, +2.7] | -396 [-561, -250] |
| hybrid/slo | 11.69 | 0.83 | 1046 / 2285 | 355 | 0.00% | 20 | - | - |
| hybrid_v10/slo | 11.51 | 0.84 | 1279 / 2252 | 313 | 0.00% | 20 | +1.5% [-0.8, +3.9] | +42 [-62, +148] |
| rl_v10 | 13.71 | 1.00 | 811 / 1624 | 166 | 0.00% | 20 | -14.7% [-16.7, -12.9] | +188 [+100, +294] |

**Reading of these runs.** With the fitted database no controller keeps the SLO; the custom-metric HPA uses twice the replicas and does not either. With
a sized database v10.1 needs 23-31% fewer replica-hours than the default HPA but violates the SLO 30-261 s longer: **it fails the rule at every load**.
The cheapest tuned HPA stays at the minimum and fails badly. RL v10 needs 14-19% fewer replica-hours than the default HPA with about equal or less violation, which
was not a planned comparison.

## 7. Version 10.2: protocol (written before its tuning and before any use of its test seeds)

**Cause of the failure in §6.** The simulated hybrid compared *mean* latency with the SLO, while the SLO is on p95. The live operator reads p95
(`slo_ratio`). The simulator now offers the end-to-end p95 with the same scrape delay as the other metrics (`signal: p95`). HPA families have
no latency input, so this does not concern them.

**Tuning.** A `heavy` suite (shop, 50-110 users, 15 minutes, database sized to 30-80% peak load) is added for every family. Each family gets 72 mutations
of its earlier finalists and winners; the best 14 on 24 training episodes per suite; the best 7 plus the earlier winner on 50 validation episodes. The hybrid
also starts from one setting found by hand on training episodes; the HPA families have at most three effective parameters and no such start. Selection: cost
at SLO as before, but the penalty starts at 85% of the default HPA's violation time, so that a controller at the limit is not chosen by luck.
It is the same for every family.

**Test.** Seeds `test3`, once: 120 episodes in each of `live`, `shop`, `load`, `apps`, `heavy`. Rule of §4 (limit 3 s; for `heavy` 9 s, 1% of 15 minutes). The
long runs of §6 with the sized database are repeated for v10.2; since they led to this version, they are a check, not a held-out test.

## 8. Version 10.2: results (2026-12-22, third held-out test, run once, simulation)

`hybrid/slo` against each reference, 120 paired episodes per workload. *Better*: fewer replica-hours and the violation limit of §7 is met.

| workload | default HPA | tuned HPA (SLO) | custom-metric HPA | cheapest tuned HPA |
|---|---|---|---|---|
| shop, live scenarios | **better**: -8.8% | **better**: -12.4% | worse: +0.5% | worse: +0.7% |
| shop, mixed | **better**: -13.6% | **better**: -13.3% | +3.2%, 0.4 s less violation | +5.4%, 3 s less violation |
| shared database near limit | **better**: -2.0% | **better**: -3.1% | **better**: -1.6%, 1.2 s more violation | +4.0%, 9 s less violation |
| random applications | cost level (-3.2%, up to +0.2), 24 s less violation | **better**: -6.8%, 18 s less | level; +13.5 s violation (-6.8 to +34.1) | +114%, 78 s less violation |
| sustained heavy load | **better**: -16.7%, 126 s less | **better**: -21.9%, 52 s less | level | +48%, 292 s less violation |

1. **Against the default HPA** the rule is met in four of five workloads. In the fifth the saving is not significant, but the SLO is violated for less time.
2. **Against the HPA tuned for the SLO** the rule is met in all five.
3. **The custom-metric HPA is about as good.** It is cheaper on the lightly loaded shop and level under heavy load. No superiority over it is claimed.
4. **The cheapest tuned HPA is cheaper in every workload**, slightly on the light shop. Under heavy load it violates the SLO for 354 of 900 s.
5. **v10.2 costs more than v10.1**: +0.3%, +2.7%, +2.1%, +20.8%, +10.3% replica-hours in the order above. In return, violation falls by 22 s on random
   applications and 105 s under heavy load.
6. **The graph** saves about 1% under load, nothing measurable elsewhere.
7. **RL v10** is not better than the hybrid in any workload by the rule. On random applications it uses fewer replicas and violates the SLO 30 s longer.

**Repeat of the long runs (a check, not a held-out test).** Sized database, 30 minutes, 10 runs per load: 11.9%, 16.6% and 18.5% fewer replica-hours than the
default HPA at 50, 75 and 100 users, and 75, 114 and 159 s less violation. v10.1 failed here at every load. The custom-metric HPA is 5% cheaper at
50 users and level above that, with 67-77 s more violation.

This is the third test after two redesigns, each on new seeds of the same simulator. It cannot show that the simulator is right; only live runs can.

### All numbers

**Shop, as in the live runs**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 1.48 | reference | 0.0 | reference | 168 / 258 | 0.101 | 0.63 |
| hpa_tuned | 1.34 | **-9.4% [-11.4, -7.5]** | 0.0 | +0.0 [+0.0, +0.0] | 176 / 268 | 0.083 | 0.54 |
| hpa_tuned/slo | 1.54 | **+4.1% [+3.3, +4.9]** | 0.0 | +0.0 [+0.0, +0.0] | 165 / 255 | 0.111 | 0.69 |
| hpa_per_service/slo | 1.46 | **-1.3% [-1.8, -0.8]** | 0.0 | +0.0 [+0.0, +0.0] | 165 / 255 | 0.100 | 0.63 |
| hpa_custom/slo | 1.34 | **-9.2% [-11.1, -7.3]** | 0.0 | +0.0 [+0.0, +0.0] | 174 / 265 | 0.083 | 0.54 |
| limit_rule/slo | 1.44 | **-2.1% [-2.7, -1.6]** | 0.0 | +0.0 [+0.0, +0.0] | 169 / 258 | 0.101 | 0.63 |
| hybrid/slo | 1.35 | **-8.8% [-10.7, -7.0]** | 0.0 | +0.0 [+0.0, +0.0] | 173 / 264 | 0.084 | 0.55 |
| hybrid_no_graph/slo | 1.35 | **-8.8% [-10.7, -7.1]** | 0.0 | +0.0 [+0.0, +0.0] | 173 / 264 | 0.084 | 0.55 |
| hybrid_v10.1/slo | 1.34 | **-9.0% [-10.9, -7.2]** | 0.0 | +0.0 [+0.0, +0.0] | 173 / 264 | 0.083 | 0.54 |
| hybrid_v10/slo | 1.34 | **-9.1% [-11.0, -7.2]** | 0.0 | +0.0 [+0.0, +0.0] | 173 / 264 | 0.083 | 0.54 |
| rl_v10 | 1.41 | **-4.3% [-5.2, -3.4]** | 0.0 | +0.0 [+0.0, +0.0] | 169 / 259 | 0.091 | 0.58 |

**Shop, mixed scenarios**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 2.41 | reference | 0.6 | reference | 188 / 300 | 0.168 | 1.06 |
| hpa_tuned | 1.98 | **-18.0% [-23.8, -13.2]** | 3.8 | **+3.2 [+1.0, +6.2]** | 252 / 390 | 0.123 | 0.82 |
| hpa_tuned/slo | 2.40 | -0.3% [-1.9, +1.2] | 0.4 | -0.2 [-0.6, +0.0] | 170 / 276 | 0.171 | 1.08 |
| hpa_per_service/slo | 2.27 | **-6.0% [-8.5, -4.0]** | 0.7 | +0.1 [+0.0, +0.4] | 165 / 273 | 0.156 | 1.00 |
| hpa_custom/slo | 2.02 | **-16.3% [-21.1, -12.0]** | 1.2 | **+0.6 [+0.1, +1.2]** | 184 / 338 | 0.129 | 0.86 |
| limit_rule/slo | 2.26 | **-6.2% [-8.5, -4.2]** | 0.1 | -0.5 [-1.2, +0.0] | 157 / 253 | 0.159 | 1.01 |
| hybrid/slo | 2.08 | **-13.6% [-17.3, -10.2]** | 0.8 | +0.2 [-0.2, +0.6] | 171 / 322 | 0.134 | 0.88 |
| hybrid_no_graph/slo | 2.08 | **-13.6% [-17.1, -10.3]** | 0.8 | +0.2 [-0.2, +0.6] | 171 / 322 | 0.134 | 0.88 |
| hybrid_v10.1/slo | 2.03 | **-15.9% [-20.6, -11.7]** | 1.2 | +0.6 [-0.0, +1.5] | 184 / 327 | 0.130 | 0.86 |
| hybrid_v10/slo | 2.04 | **-15.3% [-19.7, -11.4]** | 1.1 | +0.5 [-0.1, +1.4] | 180 / 325 | 0.131 | 0.87 |
| rl_v10 | 2.19 | **-9.1% [-11.9, -6.5]** | 0.4 | -0.2 [-0.6, +0.1] | 160 / 289 | 0.149 | 0.96 |

**Shop, heavy load, shared database**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 2.09 | reference | 22.2 | reference | 730 / 1920 | 0.141 | 0.86 |
| hpa_tuned | 1.97 | **-5.8% [-7.1, -4.5]** | 31.5 | **+9.2 [+0.8, +21.2]** | 738 / 1815 | 0.123 | 0.76 |
| hpa_tuned/slo | 2.11 | **+1.2% [+0.6, +1.8]** | 21.3 | -0.9 [-2.6, +0.3] | 705 / 1866 | 0.144 | 0.88 |
| hpa_per_service/slo | 2.05 | **-1.8% [-2.6, -1.1]** | 21.4 | -0.8 [-2.5, +0.3] | 710 / 1907 | 0.130 | 0.80 |
| hpa_custom/slo | 2.08 | -0.4% [-1.7, +1.1] | 21.0 | **-1.2 [-2.5, -0.0]** | 612 / 1816 | 0.137 | 0.83 |
| limit_rule/slo | 2.05 | **-1.6% [-2.1, -1.2]** | 22.3 | +0.1 [-0.5, +0.7] | 701 / 1864 | 0.136 | 0.83 |
| hybrid/slo | 2.05 | **-2.0% [-3.4, -0.5]** | 22.2 | +0.0 [-0.9, +0.8] | 572 / 1779 | 0.135 | 0.82 |
| hybrid_no_graph/slo | 2.06 | -1.3% [-2.9, +0.3] | 21.5 | -0.8 [-2.0, +0.5] | 616 / 1800 | 0.137 | 0.83 |
| hybrid_v10.1/slo | 2.00 | **-4.0% [-5.0, -3.1]** | 22.5 | +0.2 [-0.7, +1.2] | 723 / 1859 | 0.128 | 0.79 |
| hybrid_v10/slo | 2.08 | -0.2% [-2.2, +1.9] | 28.6 | +6.4 [-1.8, +18.8] | 651 / 1765 | 0.138 | 0.84 |
| rl_v10 | 2.04 | **-2.1% [-2.9, -1.2]** | 22.8 | +0.5 [-0.5, +2.0] | 609 / 1782 | 0.132 | 0.81 |

**Random other applications**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 3.19 | reference | 159.4 | reference | 3799 / 7505 | 0.231 | 1.91 |
| hpa_tuned | 1.44 | **-54.8% [-63.7, -46.5]** | 213.5 | **+54.1 [+39.0, +70.0]** | 6522 / 11461 | 0.126 | 1.10 |
| hpa_tuned/slo | 3.31 | **+3.9% [+1.2, +6.3]** | 153.3 | **-6.1 [-9.6, -3.1]** | 3544 / 7233 | 0.240 | 1.97 |
| hpa_per_service/slo | 2.72 | **-14.5% [-17.8, -11.7]** | 164.6 | **+5.2 [+1.8, +10.1]** | 4071 / 7875 | 0.207 | 1.75 |
| hpa_custom/slo | 3.10 | -2.8% [-10.2, +5.3] | 121.8 | **-37.6 [-60.4, -15.8]** | 2179 / 6041 | 0.226 | 2.00 |
| limit_rule/slo | 2.93 | **-8.1% [-10.5, -5.9]** | 158.6 | -0.8 [-4.3, +4.3] | 3338 / 7019 | 0.218 | 1.84 |
| hybrid/slo | 3.09 | -3.2% [-6.5, +0.2] | 135.3 | **-24.1 [-35.2, -14.5]** | 2926 / 6560 | 0.223 | 1.92 |
| hybrid_no_graph/slo | 3.12 | -2.1% [-5.5, +1.4] | 136.0 | **-23.4 [-36.4, -12.7]** | 2952 / 6609 | 0.227 | 1.94 |
| hybrid_v10.1/slo | 2.56 | **-19.8% [-23.6, -16.3]** | 157.5 | -1.8 [-12.0, +8.5] | 3428 / 7336 | 0.193 | 1.68 |
| hybrid_v10/slo | 2.44 | **-23.3% [-28.4, -18.7]** | 151.3 | -8.1 [-21.4, +3.8] | 3594 / 7571 | 0.191 | 1.67 |
| rl_v10 | 2.51 | **-21.1% [-25.0, -17.5]** | 165.4 | +6.0 [-2.2, +16.0] | 3710 / 7564 | 0.194 | 1.66 |

**Shop, sustained heavy load**

| controller | replica-hours | vs default HPA | SLO violation (s) | vs default HPA (s) | p95 / p99 (ms) | node-hours | energy (Wh) |
|---|---|---|---|---|---|---|---|
| hpa_default | 7.19 | reference | 188.6 | reference | 887 / 2026 | 0.525 | 3.83 |
| hpa_tuned | 4.06 | **-43.5% [-48.2, -38.9]** | 354.3 | **+165.7 [+117.6, +218.8]** | 3028 / 4669 | 0.251 | 2.03 |
| hpa_tuned/slo | 7.68 | **+6.8% [+4.9, +8.7]** | 114.8 | **-73.9 [-112.6, -39.1]** | 618 / 1769 | 0.526 | 3.90 |
| hpa_per_service/slo | 6.48 | **-9.9% [-11.7, -8.0]** | 138.5 | **-50.2 [-81.1, -23.6]** | 711 / 1830 | 0.479 | 3.60 |
| hpa_custom/slo | 5.94 | **-17.4% [-19.9, -14.9]** | 62.8 | **-125.8 [-172.8, -84.0]** | 569 / 1684 | 0.451 | 3.48 |
| limit_rule/slo | 6.34 | **-11.8% [-13.6, -10.1]** | 213.1 | **+24.5 [+4.5, +49.7]** | 1062 / 1998 | 0.476 | 3.52 |
| hybrid/slo | 5.99 | **-16.7% [-18.4, -15.0]** | 62.4 | **-126.2 [-174.9, -79.9]** | 554 / 1715 | 0.409 | 3.25 |
| hybrid_no_graph/slo | 6.06 | **-15.7% [-17.3, -14.1]** | 61.8 | **-126.8 [-176.5, -80.7]** | 553 / 1710 | 0.411 | 3.27 |
| hybrid_v10.1/slo | 5.43 | **-24.4% [-26.3, -22.6]** | 167.2 | -21.4 [-58.1, +16.1] | 983 / 2148 | 0.381 | 3.02 |
| hybrid_v10/slo | 5.27 | **-26.7% [-29.0, -24.5]** | 138.5 | **-50.2 [-83.0, -22.6]** | 959 / 2390 | 0.382 | 3.01 |
| rl_v10 | 5.87 | **-18.3% [-20.2, -16.4]** | 168.6 | -20.0 [-49.1, +4.8] | 804 / 1973 | 0.455 | 3.44 |

**Hybrid (`hybrid/slo`) against each alternative**

| workload | against | replica-hours | SLO violation (s) | p95 (ms) | failures (pp) |
|---|---|---|---|---|---|
| Shop, as in the live runs | hpa_default | **-8.8% [-10.7, -7.0]** | +0.0 [+0.0, +0.0] | **+4 [+3, +6]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_tuned | **+0.7% [+0.4, +1.0]** | +0.0 [+0.0, +0.0] | **-3 [-5, -2]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_tuned/slo | **-12.4% [-14.3, -10.5]** | +0.0 [+0.0, +0.0] | **+7 [+5, +9]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_per_service/slo | **-7.6% [-9.3, -6.0]** | +0.0 [+0.0, +0.0] | **+8 [+6, +10]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | hpa_custom/slo | **+0.5% [+0.2, +0.7]** | +0.0 [+0.0, +0.0] | **-1 [-2, -1]** | +0.00 [+0.00, +0.00] |
| Shop, as in the live runs | limit_rule/slo | **-6.8% [-8.2, -5.5]** | +0.0 [+0.0, +0.0] | **+4 [+3, +5]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_default | **-13.6% [-17.3, -10.2]** | +0.2 [-0.2, +0.6] | -16 [-55, +6] | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_tuned | **+5.4% [+2.6, +9.3]** | **-3.0 [-5.8, -0.8]** | **-81 [-141, -31]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_tuned/slo | **-13.3% [-16.4, -10.5]** | **+0.4 [+0.1, +0.8]** | +2 [-29, +28] | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_per_service/slo | **-8.0% [-10.5, -5.7]** | +0.1 [-0.3, +0.5] | +6 [-4, +16] | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | hpa_custom/slo | **+3.2% [+1.4, +5.7]** | **-0.4 [-0.9, -0.0]** | **-13 [-26, -3]** | +0.00 [+0.00, +0.00] |
| Shop, mixed scenarios | limit_rule/slo | **-7.9% [-9.9, -6.0]** | **+0.7 [+0.2, +1.4]** | **+14 [+5, +31]** | +0.00 [+0.00, +0.00] |
| Shop, heavy load, shared database | hpa_default | **-2.0% [-3.4, -0.5]** | +0.0 [-0.9, +0.8] | **-157 [-355, -31]** | +0.00 [-0.00, +0.01] |
| Shop, heavy load, shared database | hpa_tuned | **+4.0% [+2.7, +5.6]** | **-9.2 [-21.2, -0.8]** | **-165 [-286, -68]** | +0.00 [-0.00, +0.01] |
| Shop, heavy load, shared database | hpa_tuned/slo | **-3.1% [-4.7, -1.6]** | +0.9 [-0.2, +2.6] | **-133 [-318, -10]** | +0.00 [-0.00, +0.01] |
| Shop, heavy load, shared database | hpa_per_service/slo | -0.1% [-1.3, +1.1] | +0.8 [-0.2, +2.3] | **-137 [-330, -14]** | +0.00 [-0.00, +0.01] |
| Shop, heavy load, shared database | hpa_custom/slo | **-1.6% [-2.8, -0.5]** | **+1.2 [+0.4, +2.2]** | **-39 [-76, -9]** | +0.00 [-0.00, +0.01] |
| Shop, heavy load, shared database | limit_rule/slo | -0.3% [-1.6, +1.0] | -0.1 [-0.8, +0.7] | **-129 [-323, -8]** | +0.01 [-0.00, +0.02] |
| Random other applications | hpa_default | -3.2% [-6.5, +0.2] | **-24.1 [-35.2, -14.5]** | **-873 [-1184, -595]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_tuned | **+114.1% [+96.9, +133.7]** | **-78.2 [-97.5, -59.8]** | **-3596 [-4473, -2810]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_tuned/slo | **-6.8% [-10.0, -3.6]** | **-18.0 [-29.5, -8.5]** | **-619 [-885, -373]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_per_service/slo | **+13.3% [+9.2, +17.7]** | **-29.3 [-41.5, -18.2]** | **-1145 [-1517, -819]** | +0.00 [+0.00, +0.00] |
| Random other applications | hpa_custom/slo | -0.4% [-6.2, +5.3] | +13.5 [-6.8, +34.1] | **+747 [+377, +1149]** | +0.00 [+0.00, +0.00] |
| Random other applications | limit_rule/slo | **+5.4% [+2.1, +8.7]** | **-23.3 [-35.3, -13.2]** | **-412 [-638, -202]** | +0.00 [+0.00, +0.00] |
| Shop, sustained heavy load | hpa_default | **-16.7% [-18.4, -15.0]** | **-126.2 [-174.9, -79.9]** | **-333 [-440, -235]** | +0.00 [+0.00, +0.00] |
| Shop, sustained heavy load | hpa_tuned | **+47.5% [+39.2, +56.0]** | **-291.9 [-353.1, -227.8]** | **-2474 [-3015, -1953]** | +0.00 [+0.00, +0.00] |
| Shop, sustained heavy load | hpa_tuned/slo | **-21.9% [-23.6, -20.2]** | **-52.3 [-85.2, -25.7]** | **-63 [-107, -23]** | +0.00 [+0.00, +0.00] |
| Shop, sustained heavy load | hpa_per_service/slo | **-7.5% [-9.1, -5.9]** | **-76.0 [-113.9, -42.1]** | **-157 [-212, -101]** | +0.00 [+0.00, +0.00] |
| Shop, sustained heavy load | hpa_custom/slo | +0.9% [-1.3, +3.1] | -0.4 [-11.7, +13.2] | -15 [-49, +19] | +0.00 [+0.00, +0.00] |
| Shop, sustained heavy load | limit_rule/slo | **-5.5% [-7.8, -3.0]** | **-150.7 [-203.9, -101.0]** | **-507 [-673, -347]** | +0.00 [+0.00, +0.00] |

### Long runs with the sized database, v10.2

**50 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 12.25 | 0.95 | 501 / 1055 | 108 | 0.00% | 50 | -11.9% [-13.6, -10.2] **better** | -75 [-116, -40] |
| hpa_tuned | 8.00 | 0.50 | 2227 / 3466 | 718 | 0.00% | - (10 of 10 none) | +34.9% [+26.7, +43.1] | -685 [-890, -491] |
| hpa_tuned/slo | 13.20 | 0.98 | 405 / 904 | 50 | 0.00% | 50 | -18.2% [-20.3, -16.2] **better** | -16 [-24, -10] |
| hpa_per_service/slo | 11.74 | 0.91 | 446 / 947 | 76 | 0.00% | 50 | -8.1% [-10.0, -6.1] **better** | -42 [-67, -22] |
| hpa_custom/slo | 10.27 | 0.75 | 502 / 1176 | 108 | 0.00% | 35 | +5.1% [+2.1, +8.2] | -75 [-111, -41] |
| limit_rule/slo | 11.10 | 0.91 | 660 / 1204 | 414 | 0.00% | 25 | -2.8% [-5.1, -0.5] **better** | -381 [-552, -226] |
| hybrid/slo | 10.79 | 0.74 | 402 / 884 | 33 | 0.00% | 25 | - | - |
| hybrid_v10.1/slo | 9.44 | 0.66 | 676 / 1386 | 370 | 0.00% | 25 | +14.3% [+10.6, +18.1] | -336 [-501, -186] |
| rl_v10 | 10.52 | 0.84 | 487 / 984 | 122 | 0.00% | 25 | +2.6% [+0.1, +5.3] | -88 [-163, -32] |

**75 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 14.62 | 1.06 | 570 / 1389 | 176 | 0.00% | 42 | -16.6% [-18.3, -15.0] **better** | -114 [-191, -53] |
| hpa_tuned | 8.04 | 0.50 | 3231 / 4940 | 782 | 0.00% | - (10 of 10 none) | +51.6% [+39.7, +63.0] | -719 [-923, -526] |
| hpa_tuned/slo | 15.86 | 1.13 | 447 / 1087 | 103 | 0.00% | 42 | -23.1% [-25.3, -21.0] **better** | -40 [-70, -18] |
| hpa_per_service/slo | 13.43 | 1.00 | 491 / 1228 | 142 | 0.00% | 42 | -9.2% [-11.0, -7.3] **better** | -80 [-125, -41] |
| hpa_custom/slo | 11.93 | 0.91 | 607 / 1398 | 140 | 0.00% | 28 | +2.2% [-0.9, +5.6] | -77 [-117, -40] |
| limit_rule/slo | 12.84 | 0.98 | 908 / 1604 | 514 | 0.00% | 25 | -5.0% [-7.8, -2.1] **better** | -452 [-629, -278] |
| hybrid/slo | 12.19 | 0.81 | 434 / 969 | 62 | 0.00% | 25 | - | - |
| hybrid_v10.1/slo | 10.74 | 0.76 | 713 / 1754 | 206 | 0.00% | 25 | +13.5% [+9.8, +17.4] | -144 [-219, -85] |
| rl_v10 | 11.99 | 0.94 | 582 / 1245 | 155 | 0.00% | 25 | +1.7% [-1.3, +4.7] | -92 [-169, -35] |

**100 users, 30 minutes**

| controller | replica-hours | node-hours | p95 / p99 (ms) | violation (s) | failures | reaction (s) | hybrid vs this: replica-hours | hybrid vs this: violation (s) |
|---|---|---|---|---|---|---|---|---|
| hpa_default | 16.84 | 1.16 | 866 / 1877 | 274 | 0.00% | 35 | -18.5% [-20.2, -16.7] **better** | -159 [-281, -51] |
| hpa_tuned | 8.15 | 0.50 | 4110 / 6207 | 882 | 0.00% | - (10 of 10 none) | +68.3% [+53.6, +83.8] | -766 [-970, -566] |
| hpa_tuned/slo | 18.35 | 1.22 | 622 / 1440 | 136 | 0.00% | 35 | -25.2% [-27.5, -23.1] **better** | -20 [-28, -13] |
| hpa_per_service/slo | 15.04 | 1.06 | 732 / 1677 | 144 | 0.00% | 35 | -8.7% [-10.9, -6.6] **better** | -29 [-44, -13] |
| hpa_custom/slo | 13.51 | 1.01 | 725 / 1687 | 183 | 0.00% | 20 | +1.6% [-1.8, +5.3] | -67 [-100, -38] |
| limit_rule/slo | 15.13 | 1.07 | 1005 / 2052 | 475 | 0.00% | 20 | -9.3% [-11.8, -6.7] **better** | -359 [-533, -195] |
| hybrid/slo | 13.73 | 0.99 | 615 / 1207 | 115 | 0.00% | 20 | - | - |
| hybrid_v10.1/slo | 11.69 | 0.83 | 1046 / 2285 | 355 | 0.00% | 20 | +17.4% [+12.6, +22.6] | -239 [-357, -143] |
| rl_v10 | 13.71 | 1.00 | 811 / 1624 | 166 | 0.00% | 20 | +0.1% [-2.9, +3.5] | -51 [-115, -12] |
