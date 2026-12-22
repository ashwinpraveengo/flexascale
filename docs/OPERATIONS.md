# Operating FlexaScale 0.7

## 1. Install for any application

Three values are required; there are no defaults that name an application.

```powershell
helm upgrade --install flexascale helm/flexascale -n flexascale-system --create-namespace --set policy.name=orders,policy.namespace=orders-prod,policy.prometheus_url=http://prometheus-operated.monitoring.svc:9090
```

| Mode | Values | What changes in the cluster |
|---|---|---|
| Observe (default) | `policy.mode=observe` | nothing; the operator has no write permission |
| FlexaScale | `policy.mode=live` | FlexaScale owns every selected Deployment; the recovery service is installed |
| Auto | `policy.mode=live,operator.auto=true` | per service and step, rules choose FlexaScale or the Deployment's own HPA |

Images `flexascale` and `flexascale-recovery` must be in a registry the cluster can read (`image.registry`). Before every
upgrade, rollback and uninstall a hook stops the operator and refuses to continue while an HPA is still frozen.

## 2. Ownership and recovery

FlexaScale owns a service by *freezing* its HPA: min = max = the chosen replicas. The original bounds, the owner and a
fencing token `<holder>:<lease term>` are annotations on the HPA.

| Failure | What happens |
|---|---|
| Operator crashes or is killed | its Lease stops changing; after `lease_seconds + recovery.graceSeconds` (30 + 5 s) recovery takes the Lease and restores every HPA |
| Active recovery replica dies too | the second replica takes over its own Lease, then recovers |
| API server unreachable | nobody can renew, so the outage is not counted as the operator's death |
| Paused operator wakes up late | its token is no longer valid: every write fails, and it must start a new term |
| Recovery interrupted | each HPA is restored by one atomic patch; the next attempt continues with the rest |
| Every recovery replica is down | HPAs stay frozen until one is back. The dashboard and an alert report it |

**Mixed ownership.** In the SLA-risk experiment 21 of 31 steps were "mixed": HPA scaled some services while FlexaScale
scaled *others*. That is how Auto mode works. Two controllers on *one* service would be a conflict.
`scripts/audit_ownership.py` checks for it in every recorded live run and in the failure tests:
147 runs, 64,307 service-steps, 845 mixed steps, 0 conflicts (`reports/ownership/audit.json`).

## 3. Restore by hand

If no recovery service runs and HPAs stay frozen, first make sure that no operator is running:

```powershell
kubectl -n flexascale-system scale deployment flexascale-operator --replicas=0
```

See what is frozen, with the original bounds:

```powershell
kubectl -n orders-prod get hpa -o custom-columns='NAME:.metadata.name,FROZEN:.metadata.annotations.flexascale\.io/frozen-by,MIN:.metadata.annotations.flexascale\.io/original-min-replicas,MAX:.metadata.annotations.flexascale\.io/original-max-replicas'
```

Then start the recovery service from any machine with access; it restores everything and keeps watching until you stop it:

```powershell
$env:FLEXASCALE_KUBE_CLIENT = 'rest'; .venv\Scripts\python -m flexascale.recovery --namespace orders-prod --app orders
```

## 4. Latency, queues and dependencies

```yaml
policy:
  slo_p95_ms: 500                         # application-wide; needs request histograms
  services: {api: {slo_p95_ms: 300, max_replicas: 6}}
  queue_query: 'sum by (pod) (http_requests_in_progress{namespace="{ns}"})'   # optional: measured queue
  discovery:
    enabled: true                         # Istio, Linkerd, OpenTelemetry traces or client metrics, pod environment
    add: [[api, billing]]                 # manual overrides
    remove: [[api, legacy]]
```

**Set an SLO.** The controller lets CPU run higher the further latency is from it. Without one it uses a fixed CPU target.

Configure it as `slo_p95_ms` where requests are measured with a histogram: the settings were tuned on p95.

| `controller_rule` | Use |
|---|---|
| `{type: hybrid}` | the default (v10.2) |
| `{type: hybrid, preset: cost}` | fewer replicas, clearly more SLO violation under sustained load (v10.1) |
| `{type: hybrid, preset: v10}` | the first version, for comparison |

Single values can be overridden next to the preset.

For each service the decision log and the dashboard name what limits it:

| Label | Meaning | Reaction |
|---|---|---|
| `cpu_bound` | CPU near its limit | add replicas, planned from the forecast request rate |
| `concurrency_bound` | requests wait in the pod while CPU is low | add replicas as an experiment, and learn the capacity if it helps |
| `downstream_bound` | the services it calls explain the delay | do not scale here |
| `replicas_ineffective`, `shared_dependency` | extra replicas did not help, or a shared datastore is the limit | give them back; retry later, waiting longer each time |

An edge is used only with evidence: set by hand, seen in traffic, or an address in the pod specification. Names never
create one, and services without evidence are listed as unknown.

## 5. Monitoring

`podMonitor.enabled=true` and `prometheusRule.enabled=true` add scraping and alerts where the Prometheus Operator is
installed. Both programs serve `/healthz`, `/readyz`, `/status` and `/metrics`. The dashboard's *Recovery & energy* page
shows owners, leases, recovery events, the discovered graph and the cost and energy estimates.

**Energy and cost.** `policy.cost.nodes` (instance type, vCPU, memory, price) turns requests into node-hours, an estimated
node cost and an energy estimate from a published linear power model. These are estimates: not a bill, not a measurement.
Kepler reports measured CPU energy, but only on nodes that expose power sensors; ordinary cloud virtual machines usually
do not. OpenCost allocates list prices; it does not produce invoices.

## 6. Node-failure test

Not performed yet: it needs at least two real nodes. On a local two-node Minikube, with FlexaScale live under load:

```powershell
kubectl -n flexascale-system get pods -o wide
```
Start the recorder, then in a second window stop the node that runs the operator (here `flexascale-m02`):
```powershell
.venv\Scripts\python scripts\watch_recovery.py --namespace flexascale-apps --seconds 600 --out reports/node_failure.json
```
```powershell
docker kill flexascale-m02
```
Pass: every HPA has its original bounds again within about 35 s, restored by the replica on the surviving node. If the API
server runs on the node you stop, the test shows nothing; choose the other one. The EKS version is `eks.ps1 nodefailure`.
