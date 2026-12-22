# FlexaScale on Amazon EKS

**Status: prepared, not verified.** Nothing here has been run against AWS. Locally verified: the cluster file matches
eksctl's published schema, every pod fits exactly the node group it is meant for, every image used is one the script pushes, and
every script action is plan-only without `-Execute` (`tests/test_eks_files.py`). Versions and prices were looked up on
2026-12-22.

`-Execute` creates billable resources. Everything else only prints.

## 1. Before you start

1. An AWS account with an administrator sign-in for setup, never the root user. Install the AWS CLI, eksctl and Docker.
2. Clearance for the content you upload. Images go to *private* ECR repositories in your own account.
3. A budget alert. It warns; it does not stop anything.

```powershell
.\scripts\windows\eks.ps1 validate
```
```powershell
.\scripts\windows\eks.ps1 cost
```
```powershell
.\scripts\windows\eks.ps1 budget -Email <your address> -Execute
```

`cost` gives about 1.08 USD per hour for the default settings, before storage and data transfer. It uses assumed list prices:
check them, and delete the cluster the same day.

## 2. Settings

All in `deploy/eks/settings.json`: region, zones, Kubernetes version, instance types and node counts.

| Node group | Default | Runs | Kept apart by |
|---|---|---|---|
| `app` | 3 x m6i.xlarge | the shop, unchanged; EKS add-ons | the other groups are tainted |
| `infra` | 2 x m6i.large | Prometheus, Grafana, OpenCost, operator, recovery | taint and node selector |
| `load` | 1 x c6i.xlarge | Locust | taint and node selector |

The instances are not burstable (t3 credits would change results during a run). Kubernetes 1.36 is in standard support until
2027-08-02; a version in extended support costs 0.60 instead of 0.10 USD per cluster-hour.

## 3. Create

```powershell
.\scripts\windows\eks.ps1 create -Execute
```

15-25 minutes: VPC with one NAT gateway, private nodes in two zones, metrics-server, the EBS driver with its own IAM role
and a `gp3` storage class. FlexaScale itself needs no AWS permission; it uses only its Kubernetes ServiceAccount.

## 4. Images

```powershell
.\scripts\windows\eks.ps1 images -Execute
```

Builds 17 shop images, the operator and the recovery service for linux/amd64 and pushes them to private ECR.

## 5. Monitoring

```powershell
.\scripts\windows\eks.ps1 monitoring -Execute
```
```powershell
.\scripts\windows\eks.ps1 opencost -Execute
```

The Grafana password is random and stored in the git-ignored `.runtime\eks\grafana.secret`.

**Kepler** measures energy from hardware sensors, which these virtual machines usually do not expose, so it is not part of the
default setup and FlexaScale's estimate is used. For measured energy use bare-metal instances (`*.metal`, much more
expensive). Do not use Kepler's `fake` meter for results: it invents values.

```powershell
helm install kepler oci://quay.io/sustainable_computing_io/charts/kepler --namespace kepler --create-namespace
```

## 6. Application and data

```powershell
.\scripts\windows\eks.ps1 app -Execute
```

There is no public load balancer; Locust calls the gateway inside the cluster. Seed the database once. In one window:

```powershell
kubectl -n flexascale-apps port-forward svc/postgres 54322:5432
```

In another:

```powershell
$env:DATABASE_URL = "postgresql+psycopg://postgres:$(Get-Content .runtime\eks\postgres.secret)@127.0.0.1:54322/ecommerce"; .venv\Scripts\python apps\database\seed.py
```

## 7. FlexaScale

```powershell
.\scripts\windows\eks.ps1 flexascale -Mode observe -Execute
```
```powershell
.\scripts\windows\eks.ps1 verify -Execute
```

Check in the output: two recovery pods (after `-Mode live`) on *different* nodes, shop pods only on `app` nodes, HPAs with
current metrics, `no` for reading secrets. Then switch to `-Mode live` or `-Mode auto`.

## 8. Benchmark

```powershell
kubectl -n flexascale-monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090
```
```powershell
.venv\Scripts\python scripts\eks_benchmark.py plan
```
```powershell
.venv\Scripts\python scripts\eks_benchmark.py run --repeats 3 --scenarios flash_sale checkout_heavy
```
```powershell
.venv\Scripts\python scripts\eks_benchmark.py report
```

The full plan is 120 runs and about 34 hours; two scenarios with three repeats take about 7 hours. Every block has each
controller once, in random order. Calibrate the tuned HPA on this hardware first, on separate runs: its 350% CPU target comes
from the laptop. Failed runs are kept with their reason.

Repeat with the same 16 services before trying a larger application. Any application with an HPA and Prometheus metrics
can follow: install FlexaScale a second time with its own `policy.name` and `policy.namespace`.

## 9. Node failure

With `-Mode live` and load running:

```powershell
.\scripts\windows\eks.ps1 nodefailure -Execute
```

It terminates the EC2 instance under the operator and records HPA ownership until everything is restored
(`reports/eks/node_failure.json`). Expected: about 35 s after the last lease renewal. Prometheus may be on the same node; recovery
does not need it. Repeat at least five times before quoting a number.

## 10. Clean up, the same day

```powershell
.\scripts\windows\eks.ps1 cleanup -Execute
```

It removes FlexaScale first (which hands the HPAs back), then the volumes, then the cluster, and lists anything left. Look at the
EC2, EBS and VPC pages of the region too. ECR repositories stay and cost storage until you delete them.
