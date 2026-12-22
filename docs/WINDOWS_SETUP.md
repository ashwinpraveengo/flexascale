# Windows setup

## 1. Without administrator rights

```powershell
python -m venv .venv
```
```powershell
.venv\Scripts\python -m pip install -r requirements.txt
```
```powershell
.venv\Scripts\python -m pip install -e . --no-deps
```
```powershell
.\scripts\windows\install_tools.ps1
```
```powershell
cd dashboard; npm ci; npm run build; cd ..
```

`install_tools.ps1` puts kubectl, helm, minikube and a real Kubernetes API server with etcd (for tests) in `.tools\bin`, after
checking each published checksum. The tests find them there by themselves.

```powershell
.venv\Scripts\python -m pytest -q -n 4 tests
```

| Check | Command | Time |
|---|---|---|
| Failure tests of the recovery service | `.venv\Scripts\python scripts\verify_recovery.py` | 1-2 min |
| Helm install, upgrade, rollback, uninstall | `.venv\Scripts\python scripts\verify_helm_lifecycle.py` | 40 s |
| Dependency discovery on the shop and the bookstore | `.venv\Scripts\python scripts\verify_discovery.py` | 1 min |
| One owner per service in all recorded runs | `.venv\Scripts\python scripts\audit_ownership.py` | 5 s |
| Controller overhead | `.venv\Scripts\python scripts\measure_overhead.py` | 40 s |

These use a real API server but no nodes: container images, scheduling, kubelet probes and node failure are not covered.

## 2. A local cluster (needs administrator rights and a restart)

The Windows feature *Virtual Machine Platform* is off on this laptop, so Docker Desktop, WSL2 and Minikube cannot run. In a
PowerShell window opened with **Run as administrator**:

```powershell
wsl --install --no-distribution
```

Restart Windows, then install Docker Desktop (read and accept its licence yourself):

```powershell
winget install -e --id Docker.DockerDesktop
```

If virtualisation is reported as disabled, switch on SVM (AMD) or VT-x (Intel) in the BIOS. With Docker running, a cluster
with two nodes lets the recovery replicas run apart:

```powershell
minikube start -p flexascale --driver=docker --nodes 2 --cpus 4 --memory 5g --kubernetes-version v1.31.0
```

Then continue with RUNNING.md. The node-failure test on that cluster is in [OPERATIONS.md](OPERATIONS.md#6-node-failure-test).

## 3. Problems already solved here

| Symptom | Cause and fix |
|---|---|
| `torch-geometric` fails to import | It does not work with the newest PyTorch; `requirements.txt` pins `torch>=2.13,<2.14` |
| Operator needs 15 s to start | PyTorch was imported even for rule-based control; it is now loaded only for a trained model |
| A stopped child process never hands back | CTRL_BREAK does not cross consoles: start and stop it from the same console |

## Live test with one command (after Docker is installed; not run yet)

`scripts/windows/local.ps1` builds everything on a three-node Minikube cluster. Without `-Execute` it only prints its commands.

```powershell
.\scripts\windows\local.ps1 check
```

```powershell
.\scripts\windows\local.ps1 all -Mode live -Execute
```

```powershell
.\scripts\windows\local.ps1 nodefailure -Execute
```

```powershell
.\scripts\windows\local.ps1 benchmark -Execute
```
