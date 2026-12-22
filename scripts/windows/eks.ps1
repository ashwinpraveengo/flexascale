<#
EKS benchmark environment. Prints what it would do; only -Execute changes anything, and -Execute costs money.

  .\scripts\windows\eks.ps1 validate            # local checks only: settings, templates, charts, tools
  .\scripts\windows\eks.ps1 cost                # estimated price per hour
  .\scripts\windows\eks.ps1 budget  -Email you@example.org [-Execute]
  .\scripts\windows\eks.ps1 create  [-Execute]  # cluster, node groups, storage class
  .\scripts\windows\eks.ps1 images  [-Execute]  # build linux/amd64, push to your private ECR
  .\scripts\windows\eks.ps1 monitoring | opencost | app | flexascale [-Mode observe|live|auto]  [-Execute]
  .\scripts\windows\eks.ps1 verify  [-Execute]  # read-only checks on the running cluster
  .\scripts\windows\eks.ps1 nodefailure [-Execute]
  .\scripts\windows\eks.ps1 cleanup [-Execute]

Settings: deploy\eks\settings.json. Guide: docs\AWS_EKS_DEPLOYMENT.md
#>
param(
  [Parameter(Mandatory = $true, Position = 0)]
  [ValidateSet('validate', 'cost', 'budget', 'create', 'images', 'monitoring', 'opencost', 'app', 'flexascale', 'verify', 'nodefailure', 'cleanup')][string]$Action,
  [ValidateSet('observe', 'live', 'auto')][string]$Mode = 'observe',
  [string]$Email, [string]$Settings, [switch]$Execute
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
Set-Location $root
$env:Path = "$root\.tools\bin;$env:Path"
if (-not $Settings) { $Settings = "$root\deploy\eks\settings.json" }
$s = Get-Content $Settings -Raw | ConvertFrom-Json
$out = "$root\.runtime\eks"; New-Item -ItemType Directory -Force $out | Out-Null
$py = "$root\.venv\Scripts\python.exe"

function Invoke-Step([string]$What, [string]$Exe, [string[]]$Arguments, [switch]$Hide, [switch]$MayFail) {
  $shown = if ($Hide) { "$Exe <arguments with secrets hidden>" } else { "$Exe " + (($Arguments | ForEach-Object { if ($_ -match '\s') { "'$_'" } else { $_ } }) -join ' ') }
  Write-Host ("{0} {1}`n    {2}" -f $(if ($Execute) { 'RUN ' } else { 'PLAN' }), $What, $shown)
  if (-not $Execute) { return }
  & $Exe @Arguments
  if ($LASTEXITCODE -and -not $MayFail) { throw "$What failed (exit $LASTEXITCODE)" }
}

function Get-Account {
  if (-not $Execute) { return '<account>' }
  $a = & aws sts get-caller-identity --query Account --output text
  if ($LASTEXITCODE) { throw 'not signed in to AWS (aws configure sso / aws login)' }
  return $a.Trim()
}
function Get-Registry { "$(Get-Account).dkr.ecr.$($s.region).amazonaws.com" }

function Write-ClusterConfig {
  $t = Get-Content "$root\deploy\eks\cluster.template.yaml" -Raw
  $map = @{ CLUSTER = $s.clusterName; REGION = $s.region; VERSION = $s.kubernetesVersion; AZS = '[' + (($s.availabilityZones) -join ', ') + ']' }
  foreach ($g in 'app', 'infra', 'load') {
    $k = $g.ToUpper(); $map["${k}_TYPE"] = $s.$g.instanceType; $map["${k}_MIN"] = $s.$g.min; $map["${k}_MAX"] = $s.$g.max
    $map["${k}_DESIRED"] = $s.$g.desired; $map["${k}_VOLUME"] = $s.$g.volumeGb
  }
  foreach ($k in $map.Keys) { $t = $t.Replace("__${k}__", [string]$map[$k]) }
  if ($t -match '__[A-Z_]+__') { throw "unfilled placeholder $($Matches[0])" }
  $f = "$out\cluster.yaml"; [IO.File]::WriteAllText($f, $t); return $f
}

function Assert-Context {
  # Never touch another cluster by accident.
  if (-not $Execute) { return }
  $ctx = & kubectl config current-context
  if ($LASTEXITCODE -or $ctx -notlike "*$($s.clusterName)*") { throw "kubectl points at '$ctx', not at $($s.clusterName)" }
}

function New-Secret { $b = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); return ([Convert]::ToBase64String($b) -replace '[^a-zA-Z0-9]', 'x') }

function Get-Secret([string]$Name) {
  # Kept in the git-ignored .runtime folder so that an upgrade reuses the same password.
  $f = "$out\$Name.secret"; if (-not (Test-Path $f)) { [IO.File]::WriteAllText($f, (New-Secret)) }; return [IO.File]::ReadAllText($f)
}

switch ($Action) {
  'validate' {
    $f = Write-ClusterConfig; "OK   cluster config rendered: $f"
    if ($s.availabilityZones.Count -lt 2) { throw 'EKS needs subnets in at least two availability zones' }
    if ($s.infra.min -lt 2) { throw 'infra.min must be at least 2: the recovery replicas never share a node' }
    & $py "$root\scripts\validate_eks.py" $f; if ($LASTEXITCODE) { throw 'validation failed' }
    foreach ($t in 'aws', 'eksctl', 'docker', 'kubectl', 'helm') {
      if (Get-Command $t -ErrorAction SilentlyContinue) { "OK   $t found" } else { "NEED $t is not installed (required before -Execute)" }
    }
  }
  'cost' {
    $p = $s.assumedPricesUsdPerHour; $sum = 0
    $rows = @(@('control plane', 1, $p.controlPlane), @('NAT gateway', 1, $p.natGateway))
    foreach ($g in 'app', 'infra', 'load') {
      $price = $p.($s.$g.instanceType); if ($null -eq $price) { throw "no assumed price for $($s.$g.instanceType) in $Settings" }
      $rows += , @("$g nodes ($($s.$g.instanceType))", $s.$g.desired, $price)
    }
    foreach ($r in $rows) { $c = $r[1] * $r[2]; $sum += $c; '{0,-28} {1} x {2,6:N3} = {3,6:N3} USD/h' -f $r[0], $r[1], $r[2], $c }
    '{0,-28} {1,18:N3} USD/h, {2:N2} USD for 8 hours' -f 'Total (estimate)', $sum, (8 * $sum)
    'Not included: EBS volumes, data transfer, ECR storage, CloudWatch, taxes. Prices are assumptions; this is not a bill.'
  }
  'budget' {
    if (-not $Email) { throw 'give -Email for the budget alert' }
    $b = @{ BudgetName = 'flexascale-benchmark'; BudgetLimit = @{ Amount = [string]$s.budgetUsd; Unit = 'USD' }; TimeUnit = 'MONTHLY'; BudgetType = 'COST' } | ConvertTo-Json -Depth 5
    $n = foreach ($pct in 50, 80, 100) { @{ Notification = @{ NotificationType = 'ACTUAL'; ComparisonOperator = 'GREATER_THAN'; Threshold = $pct; ThresholdType = 'PERCENTAGE' }; Subscribers = @(@{ SubscriptionType = 'EMAIL'; Address = $Email }) } }
    [IO.File]::WriteAllText("$out\budget.json", $b); [IO.File]::WriteAllText("$out\budget-alerts.json", (ConvertTo-Json @($n) -Depth 6))
    Invoke-Step "monthly budget of $($s.budgetUsd) USD with alerts (an alert does not stop anything)" aws @('budgets', 'create-budget', '--account-id', (Get-Account), '--budget', "file://$out\budget.json", '--notifications-with-subscribers', "file://$out\budget-alerts.json")
  }
  'create' {
    $f = Write-ClusterConfig
    Invoke-Step 'create the cluster (15-25 minutes, billing starts)' eksctl @('create', 'cluster', '-f', $f)
    Assert-Context
    Invoke-Step 'gp3 storage class' kubectl @('apply', '-f', 'deploy/eks/storageclass.yaml')
    Invoke-Step 'nodes and pools' kubectl @('get', 'nodes', '-L', 'flexascale.io/pool,topology.kubernetes.io/zone')
  }
  'images' {
    $reg = Get-Registry
    $images = & $py "$root\scripts\validate_eks.py" --images; if ($LASTEXITCODE) { throw 'cannot list the images' }
    if ($Execute) { (& aws ecr get-login-password --region $s.region) | & docker login --username AWS --password-stdin $reg; if ($LASTEXITCODE) { throw 'ECR login failed' } }
    foreach ($i in $images) {
      $name, $tag, $file, $ctx = $i -split '\|'; $repo = "$($s.imagePrefix)/$name"
      Invoke-Step "private repository $repo" aws @('ecr', 'create-repository', '--repository-name', $repo, '--region', $s.region, '--image-scanning-configuration', 'scanOnPush=true') -MayFail
      Invoke-Step "build $name" docker @('build', '--platform', 'linux/amd64', '-f', $file, '-t', "${reg}/${repo}:$tag", $ctx)
      Invoke-Step "push $name" docker @('push', "${reg}/${repo}:$tag")
    }
  }
  'monitoring' {
    Assert-Context
    Invoke-Step 'chart repository' helm @('repo', 'add', 'prometheus-community', 'https://prometheus-community.github.io/helm-charts', '--force-update')
    $v = if ($s.monitoringChartVersion) { @('--version', $s.monitoringChartVersion) } else { @() }
    Invoke-Step 'Prometheus and Grafana on the infra nodes' helm (@('upgrade', '--install', 'monitoring', 'prometheus-community/kube-prometheus-stack', '-n', 'flexascale-monitoring', '--create-namespace',
      '-f', 'k8s/prometheus-values.yaml', '-f', 'deploy/eks/monitoring-values.yaml', '--set', "grafana.adminPassword=$(Get-Secret 'grafana')", '--wait', '--timeout', '10m') + $v) -Hide
  }
  'opencost' {
    Assert-Context
    Invoke-Step 'chart repository' helm @('repo', 'add', 'opencost-charts', 'https://opencost.github.io/opencost-helm-chart', '--force-update')
    Invoke-Step 'OpenCost' helm @('upgrade', '--install', 'opencost', 'opencost-charts/opencost', '-n', 'opencost', '--create-namespace', '-f', 'deploy/eks/opencost-values.yaml', '--wait')
  }
  'app' {
    Assert-Context
    Invoke-Step 'the shop, unchanged, images from ECR' helm @('upgrade', '--install', 'shopping-app', 'charts/shopping-app', '-n', 'flexascale-apps', '--create-namespace', '--wait', '--timeout', '10m',
      '--set', "global.imageRegistry=$(Get-Registry)/$($s.imagePrefix)", '--set', 'ingress.enabled=false', '--set', 'postgresql.persistence.storageClass=gp3', '--set', 'postgresql.persistence.subPath=pgdata',
      '--set', "postgresql.auth.password=$(Get-Secret 'postgres')", '--set', "security.jwtSecret=$(Get-Secret 'jwt')") -Hide
    Invoke-Step 'native HPAs' kubectl @('apply', '-f', 'deploy/kubernetes/hpa.yaml')
    Write-Host "NEXT seed the database once: docs\AWS_EKS_DEPLOYMENT.md, section 6"
  }
  'flexascale' {
    Assert-Context
    $m = @{ observe = 'policy.mode=observe'; live = 'policy.mode=live'; auto = 'policy.mode=live,operator.auto=true' }[$Mode]
    Invoke-Step "FlexaScale, $Mode" helm @('upgrade', '--install', 'flexascale', 'helm/flexascale', '-n', 'flexascale-system', '--create-namespace', '-f', 'helm/flexascale/values-shop.yaml', '-f', 'helm/flexascale/values-eks.yaml',
      '--set', "image.registry=$(Get-Registry)/$($s.imagePrefix)", '--set', $m, '--wait', '--timeout', '5m')
  }
  'verify' {
    Assert-Context
    Invoke-Step 'every node is Ready, two zones' kubectl @('get', 'nodes', '-L', 'flexascale.io/pool,topology.kubernetes.io/zone')
    Invoke-Step 'metrics-server answers' kubectl @('top', 'nodes')
    Invoke-Step 'shop pods run on the app pool only' kubectl @('get', 'pods', '-n', 'flexascale-apps', '-o', 'wide')
    Invoke-Step 'recovery replicas are on different nodes' kubectl @('get', 'pods', '-n', 'flexascale-system', '-o', 'wide')
    Invoke-Step 'HPAs have current metrics' kubectl @('get', 'hpa', '-n', 'flexascale-apps')
    Invoke-Step 'leases' kubectl @('get', 'leases', '-n', 'flexascale-apps')
    Invoke-Step 'the operator may not read secrets (expect: no)' kubectl @('auth', 'can-i', 'get', 'secrets', '-n', 'flexascale-apps', '--as', 'system:serviceaccount:flexascale-system:flexascale-operator') -MayFail
  }
  'nodefailure' {
    Assert-Context
    $node = '<node of the operator pod>'; $id = '<its EC2 instance>'
    if ($Execute) {
      $node = & kubectl get pods -n flexascale-system -l app.kubernetes.io/component=operator -o 'jsonpath={.items[0].spec.nodeName}'
      if (-not $node) { throw 'no operator pod: run "flexascale -Mode live" first' }
      $id = ((& kubectl get node $node -o 'jsonpath={.spec.providerID}') -split '/')[-1]
      if ($id -notmatch '^i-[0-9a-f]+$') { throw "unexpected instance id '$id'" }
      & $py "$root\scripts\watch_recovery.py" --namespace flexascale-apps --seconds 5 --require-frozen; if ($LASTEXITCODE) { throw 'nothing is frozen: start load and wait until FlexaScale owns the HPAs' }
    }
    # Stopping the instance kills operator, kubelet and network at once: no shutdown handler runs.
    Invoke-Step "terminate the operator's node $node" aws @('ec2', 'terminate-instances', '--instance-ids', $id, '--region', $s.region)
    Invoke-Step 'record HPA ownership until everything is restored' $py @('scripts/watch_recovery.py', '--namespace', 'flexascale-apps', '--seconds', '600', '--out', 'reports/eks/node_failure.json')
  }
  'cleanup' {
    Assert-Context
    Invoke-Step 'FlexaScale first: it hands every HPA back' helm @('uninstall', 'flexascale', '-n', 'flexascale-system', '--wait') -MayFail
    Invoke-Step 'the shop' helm @('uninstall', 'shopping-app', '-n', 'flexascale-apps', '--wait') -MayFail
    Invoke-Step 'monitoring' helm @('uninstall', 'monitoring', '-n', 'flexascale-monitoring', '--wait') -MayFail
    foreach ($ns in 'flexascale-apps', 'flexascale-monitoring') { Invoke-Step "volumes in $ns (their EBS disks are deleted with them)" kubectl @('delete', 'pvc', '--all', '-n', $ns, '--timeout=120s') -MayFail }
    Invoke-Step 'the cluster, node groups and VPC' eksctl @('delete', 'cluster', '--name', $s.clusterName, '--region', $s.region, '--wait', '--disable-nodegroup-eviction')
    Invoke-Step 'left-over volumes (expect none)' aws @('ec2', 'describe-volumes', '--region', $s.region, '--filters', "Name=tag:kubernetes.io/cluster/$($s.clusterName),Values=owned", '--query', 'Volumes[].VolumeId')
    Invoke-Step 'left-over instances (expect none)' aws @('ec2', 'describe-instances', '--region', $s.region, '--filters', "Name=tag:eks:cluster-name,Values=$($s.clusterName)", 'Name=instance-state-name,Values=running,pending,stopped', '--query', 'Reservations[].Instances[].InstanceId')
    Write-Host "ECR repositories $($s.imagePrefix)/* are kept (storage is billed). Delete them in the console when you no longer need the images."
  }
}
if (-not $Execute -and $Action -notin 'validate', 'cost') { Write-Host "`nNothing was changed. Add -Execute to run these commands; they create or change billable AWS resources." }
