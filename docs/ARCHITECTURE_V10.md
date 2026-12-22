# Architecture, version 0.7

```mermaid
flowchart LR
  subgraph app["Application namespace"]
    D[Deployments] --- H[HPAs]
    L1[(Lease: flexascale-app)]
    L2[(Lease: flexascale-app-recovery)]
  end
  subgraph nodeA["Node A"]
    O[Operator]
    R1[Recovery replica 1]
  end
  subgraph nodeB["Node B"]
    R2[Recovery replica 2]
  end
  P[Prometheus]
  P -->|CPU, latency, rate, calls| O
  O -->|renew| L1
  O -->|freeze and scale, with fencing token| H
  O -->|scale| D
  R1 & R2 -->|watch| L1
  R1 & R2 -->|elect the active one| L2
  R1 -->|on expiry: take the Lease, restore bounds| H
```

The operator and the recovery service share no process, image or ServiceAccount, only objects in the Kubernetes API.

## One control step

```mermaid
flowchart TD
  A[Read Deployments, HPAs, telemetry] --> B[Refresh the graph from evidence]
  B --> C[Per service: what limits it?]
  C -->|CPU| D[Plan replicas from the forecast request rate]
  C -->|requests wait, CPU low| E[Add replicas as an experiment]
  C -->|callees are slow| F[Do not scale here]
  C -->|earlier experiment failed| G[Give replicas back, retry later]
  D & E & F & G --> S[Safety guards: SLO, memory, cooldown, budget]
  S --> M{Auto mode: owner?}
  M -->|FlexaScale| W[Check the Lease, conditional write]
  M -->|HPA| N[Leave it to the HPA]
```

## When the operator dies

```mermaid
sequenceDiagram
  participant O as Operator
  participant K as Kubernetes API
  participant R as Active recovery replica
  O->>K: renew Lease (term 7)
  O->>K: freeze HPA, token operator:7
  Note over O: killed
  R->>K: Lease unchanged for 30 s + 5 s
  R->>K: take the Lease (term 8), only if still unchanged
  R->>K: restore each HPA's bounds, one atomic patch each
  O--xK: a late write with term 7 is refused
  R->>K: release the Lease
```

| Part | Code |
|---|---|
| Lease, fencing | `src/flexascale/safety/lease.py`, `safety/hpa_manager.py` |
| Recovery service, hand-back hook | `src/flexascale/recovery/` |
| Graph discovery | `src/flexascale/discovery/graph_discovery.py` |
| Hybrid controller | `src/flexascale/control/hybrid.py` |
| Auto mode | `src/flexascale/operator/auto_mode.py` |
| Kubernetes client without kubectl | `src/flexascale/k8s/rest.py` |
| Cost and energy | `src/flexascale/evaluation/energy.py` |
| Simulation, benchmark | `src/flexascale/simulator/`, `scripts/benchmark_v10.py` |

**Overhead** (`reports/v10/overhead.json`, 16 services, laptop): a control step takes 115 ms (median) instead of 443 ms through
kubectl, uses 41 ms of CPU and 47 MiB of memory, and needs PyTorch only for a trained model.
