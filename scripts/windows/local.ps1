<#
Live test on a local multi-node Minikube cluster. Prints what it would do; only -Execute runs it. Needs Docker Desktop
(docs\WINDOWS_SETUP.md, section 2). Costs nothing. Not run yet: no Docker on this laptop so far.

  .\scripts\windows\local.ps1 check                  # tools, memory, disk
  .\scripts\windows\local.ps1 all        -Execute    # cluster, images, monitoring, app, seed, flexascale (about 30-60 min)
  .\scripts\windows\local.ps1 benchmark  -Execute    # paired live comparison; -Repeats, -Users, -Duration
  .\scripts\windows\local.ps1 nodefailure -Execute   # kills the operator's node and times the recovery
  .\scripts\windows\local.ps1 stop       -Execute    # stops the cluster, keeps its data

Single steps: cluster, images, monitoring, app, seed, flexascale. It uses its own profile and never deletes a cluster.
#>
param(
  [Parameter(Mandatory = $true, Position = 0)]
  [ValidateSet('check', 'all', 'cluster', 'images', 'monitoring', 'app', 'seed', 'flexascale', 'benchmark', 'nodefailure', 'stop')][string]$Action,
  [ValidateSet('observe', 'live', 'auto')][string]$Mode = 'observe',
  [string]$ProfileName = 'flexascale-live', [int]$Nodes = 3, [int]$MemoryMb = 3500, [int]$Cpus = 4,
  [int]$Repeats = 3, [int]$Users = 40, [int]$Duration = 600, [string[]]$Scenarios = @('flash_sale', 'checkout_heavy'), [switch]$Execute
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
Set-Location $root
$env:Path = "$root\.tools\bin;$env:Path"
$py = "$root\.venv\Scripts\python.exe"
$workers = 2..$Nodes | ForEach-Object { '{0}-m{1:d2}' -f $ProfileName, $_ }

function Invoke-Step([string]$What, [string]$Exe, [string[]]$Arguments) {
  Write-Host ("{0} {1}`n    {2} {3}" -f $(if ($Execute) { 'RUN ' } else { 'PLAN' }), $What, $Exe, (($Arguments | ForEach-Object { if ($_ -match '\s') { "'$_'" } else { $_ } }) -join ' '))
  if (-not $Execute) { return }
  & $Exe @Arguments
  if ($LASTEXITCODE) { throw "$What failed (exit $LASTEXITCODE)" }
}

function Assert-Context {
  # Never touch another cluster by accident.
  if (-not $Execute) { return }
  $ctx = & kubectl config current-context
  if ($LASTEXITCODE -or $ctx -ne $ProfileName) { throw "kubectl points at '$ctx', not at '$ProfileName'" }
}

function Invoke-WithForward([string]$Namespace, [string]$Target, [string]$Ports, [scriptblock]$Do) {
  # A port-forward that lives only as long as the work that needs it.
  $f = $null
  if ($Execute) { $f = Start-Process kubectl -ArgumentList '-n', $Namespace, 'port-forward', $Target, $Ports -WindowStyle Hidden -PassThru; Start-Sleep 5; if ($f.HasExited) { throw "port-forward to $Target failed" } }
  try { & $Do } finally { if ($f -and -not $f.HasExited) { Stop-Process -Id $f.Id } }
}

function Invoke-Action([string]$A) {
  if ($A -notin 'check', 'cluster') { Assert-Context }
  switch ($A) {
    'check' {
      $free = [math]::Round((Get-PSDrive C).Free / 1GB); $ram = [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB)
      foreach ($t in 'docker', 'minikube', 'kubectl', 'helm') { if (Get-Command $t -ErrorAction SilentlyContinue) { "OK   $t found" } else { "NEED $t (docs\WINDOWS_SETUP.md)" } }
      if (Get-Command docker -ErrorAction SilentlyContinue) { & docker info --format '{{.ServerVersion}}' | Out-Null; if ($LASTEXITCODE) { 'NEED Docker is installed but not running' } else { 'OK   Docker is running' } }
      "$(if ($ram * 1024 -ge $Nodes * $MemoryMb + 3000) { 'OK  ' } else { 'WARN' }) $ram GB memory; the cluster takes $([math]::Round($Nodes * $MemoryMb / 1024, 1)) GB. Close other programs, or use -MemoryMb"
      "$(if ($free -ge 40) { 'OK  ' } else { 'WARN' }) $free GB free on C: (images need about 25 GB)"
    }
    'cluster' {
      Invoke-Step "$Nodes nodes, so that the recovery replicas and the operator can be on different ones" minikube @('start', '-p', $ProfileName, '--driver=docker', '--nodes', "$Nodes", '--cpus', "$Cpus", '--memory', "${MemoryMb}m", '--kubernetes-version', 'v1.31.0')
      Invoke-Step 'metrics for the HPAs' minikube @('addons', 'enable', 'metrics-server', '-p', $ProfileName)
      Invoke-Step 'load generator on the control-plane node' kubectl @('label', 'node', $ProfileName, 'flexascale.io/pool=load', '--overwrite')
      foreach ($w in $workers) { Invoke-Step 'operator and recovery on the workers only, so that killing one node leaves the API server alive' kubectl @('label', 'node', $w, 'flexascale.io/pool=infra', '--overwrite') }
    }
    'images' {
      $list = & $py -c "import yaml; v=yaml.safe_load(open('charts/shopping-app/values.yaml',encoding='utf-8')); [print(s['name'], s['image']['repository']+':'+s['image']['tag']) for s in v['services'].values()]"
      if ($LASTEXITCODE -or -not $list) { throw 'could not read the image list' }
      $chart = & $py -c "import yaml; print(yaml.safe_load(open('helm/flexascale/Chart.yaml',encoding='utf-8'))['appVersion'])"
      $all = @()
      foreach ($l in $list) {
        $name, $ref = $l -split ' '; $ctx = if ($name -eq 'shopping-frontend') { 'apps/shopping-frontend' } else { "apps/services/$name" }
        Invoke-Step "build $name" docker @('build', '-q', '-t', $ref, $ctx); $all += $ref
      }
      Invoke-Step 'build the operator' docker @('build', '-q', '-f', 'deploy/flexascale/Dockerfile', '-t', "flexascale:$chart", '.')
      Invoke-Step 'build the recovery service' docker @('build', '-q', '-f', 'deploy/recovery/Dockerfile', '-t', "flexascale-recovery:$chart", '.')
      foreach ($i in $all + "flexascale:$chart" + "flexascale-recovery:$chart") { Invoke-Step 'copy to every node' minikube @('-p', $ProfileName, 'image', 'load', $i) }
    }
    'monitoring' {
      Invoke-Step 'chart repository' helm @('repo', 'add', 'prometheus-community', 'https://prometheus-community.github.io/helm-charts', '--force-update')
      Invoke-Step 'Prometheus and Grafana' helm @('upgrade', '--install', 'monitoring', 'prometheus-community/kube-prometheus-stack', '-n', 'flexascale-monitoring', '--create-namespace', '-f', 'k8s/prometheus-values.yaml', '--wait', '--timeout', '15m')
    }
    'app' {
      Invoke-Step 'the shop' helm @('upgrade', '--install', 'shopping-app', 'charts/shopping-app', '-n', 'flexascale-apps', '--create-namespace', '--set', 'ingress.enabled=false', '--wait', '--timeout', '15m')
      Invoke-Step 'native HPAs' kubectl @('apply', '-f', 'deploy/kubernetes/hpa.yaml')
    }
    'seed' {
      Invoke-WithForward 'flexascale-apps' 'svc/postgres' '54322:5432' {
        # The chart's own development password: this database exists only inside the local cluster.
        $pw = & $py -c "import yaml; print(yaml.safe_load(open('charts/shopping-app/values.yaml',encoding='utf-8'))['postgresql']['auth']['password'])"
        $env:DATABASE_URL = "postgresql+psycopg://postgres:$pw@127.0.0.1:54322/ecommerce"
        try { Invoke-Step 'demo data' $py @('apps/database/seed.py') } finally { Remove-Item Env:DATABASE_URL }
      }
    }
    'flexascale' {
      $m = @{ observe = 'policy.mode=observe'; live = 'policy.mode=live'; auto = 'policy.mode=live,operator.auto=true' }[$Mode]
      Invoke-Step "FlexaScale, $Mode" helm @('upgrade', '--install', 'flexascale', 'helm/flexascale', '-n', 'flexascale-system', '--create-namespace', '-f', 'helm/flexascale/values-shop.yaml', '-f', 'helm/flexascale/values-eks.yaml', '--set', $m, '--wait', '--timeout', '10m')
      Invoke-Step 'where the pods run' kubectl @('get', 'pods', '-n', 'flexascale-system', '-o', 'wide')
    }
    'benchmark' {
      Invoke-WithForward 'flexascale-monitoring' 'svc/monitoring-kube-prometheus-prometheus' '9090:9090' {
        Invoke-Step 'paired live comparison' $py (@('scripts/eks_benchmark.py', 'run', '--out', 'reports/local_live', '--context-contains', $ProfileName, '--repeats', "$Repeats", '--users', "$Users", '--duration', "$Duration", '--scenarios') + $Scenarios)
        Invoke-Step 'results' $py @('scripts/eks_benchmark.py', 'report', '--out', 'reports/local_live')
      }
    }
    'nodefailure' {
      $node = '<node of the operator pod>'
      if ($Execute) {
        $node = & kubectl get pods -n flexascale-system -l app.kubernetes.io/component=operator -o 'jsonpath={.items[0].spec.nodeName}'
        if ($node -notin $workers) { throw "the operator runs on '$node', not on a worker of this cluster" }
        & $py scripts\watch_recovery.py --namespace flexascale-apps --seconds 5 --require-frozen; if ($LASTEXITCODE) { throw 'nothing is frozen: run "flexascale -Mode live -Execute" and wait a minute' }
      }
      Invoke-Step "kill the operator's node (its container, at once)" docker @('kill', $node)
      Invoke-Step 'record HPA ownership until everything is restored' $py @('scripts/watch_recovery.py', '--namespace', 'flexascale-apps', '--seconds', '600', '--out', 'reports/local_live/node_failure.json')
      Invoke-Step 'bring the node back' minikube @('node', 'start', ($node -replace "^$([regex]::Escape($ProfileName))-", ''), '-p', $ProfileName)
    }
    'stop' { Invoke-Step 'stop the cluster, keep its data' minikube @('stop', '-p', $ProfileName) }
  }
}

if ($Action -eq 'all') { foreach ($a in 'cluster', 'images', 'monitoring', 'app', 'seed', 'flexascale') { Invoke-Action $a } } else { Invoke-Action $Action }
if (-not $Execute -and $Action -ne 'check') { Write-Host "`nNothing was changed. Add -Execute to run these commands." }
