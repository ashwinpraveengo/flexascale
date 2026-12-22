<#
Installs the command-line tools FlexaScale needs into <repo>\.tools (git-ignored, no admin rights).
Every download comes from the project's official release location and is checked against its published checksum.
  .\scripts\windows\install_tools.ps1              # kubectl, helm, minikube, envtest (kube-apiserver + etcd)
  .\scripts\windows\install_tools.ps1 -DryRun      # print what would be downloaded
Docker Desktop is not installed here: it needs admin rights, a reboot and acceptance of its licence (see docs\WINDOWS_SETUP.md).
#>
param(
  [string]$KubectlVersion = 'v1.31.0', [string]$HelmVersion = 'v3.16.4',
  [string]$MinikubeVersion = 'v1.34.0', [string]$EnvtestVersion = 'v1.31.0',
  [string[]]$Only = @('kubectl', 'helm', 'minikube', 'envtest'), [switch]$DryRun
)
$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$bin = Join-Path $root '.tools\bin'; $dl = Join-Path $root '.tools\downloads'
$tools = @{
  kubectl  = @{ url = "https://dl.k8s.io/release/$KubectlVersion/bin/windows/amd64/kubectl.exe"; sum = '.sha256'; alg = 'SHA256' }
  helm     = @{ url = "https://get.helm.sh/helm-$HelmVersion-windows-amd64.zip"; sum = '.sha256sum'; alg = 'SHA256' }
  minikube = @{ url = "https://github.com/kubernetes/minikube/releases/download/$MinikubeVersion/minikube-windows-amd64.exe"; sum = '.sha256'; alg = 'SHA256' }
  envtest  = @{ url = "https://github.com/kubernetes-sigs/controller-tools/releases/download/envtest-$EnvtestVersion/envtest-$EnvtestVersion-windows-amd64.tar.gz"; sum = '.sha512'; alg = 'SHA512' }
}
if ($DryRun) { foreach ($t in $Only) { "{0,-9} {1}" -f $t, $tools[$t].url }; exit 0 }
New-Item -ItemType Directory -Force $bin, $dl | Out-Null
foreach ($t in $Only) {
  $url = $tools[$t].url; $file = Join-Path $dl (Split-Path $url -Leaf)
  if (-not (Test-Path $file)) { & curl.exe -fsSL --retry 3 -o "$file.part" $url; if ($LASTEXITCODE) { throw "download failed: $url" }; Move-Item "$file.part" $file }
  & curl.exe -fsSL --retry 3 -o "$file.sum" ($url + $tools[$t].sum); if ($LASTEXITCODE) { throw "checksum download failed: $url" }
  $want = ((Get-Content "$file.sum" -Raw).Trim() -split '\s+')[0].ToLower()
  $got = (Get-FileHash $file -Algorithm $tools[$t].alg).Hash.ToLower()
  if ($want -ne $got) { Remove-Item $file; throw "$t checksum mismatch: expected $want, got $got" }
  switch ($t) {
    'kubectl'  { Copy-Item $file (Join-Path $bin 'kubectl.exe') -Force }
    'minikube' { Copy-Item $file (Join-Path $bin 'minikube.exe') -Force }
    'helm'     { $x = Join-Path $dl 'helm'; Expand-Archive $file $x -Force; Copy-Item "$x\windows-amd64\helm.exe" $bin -Force }
    'envtest'  { $x = Join-Path $dl 'envtest'; New-Item -ItemType Directory -Force $x | Out-Null; & "$env:SystemRoot\System32\tar.exe" -xzf $file -C $x; if ($LASTEXITCODE) { throw 'envtest extraction failed' }
                 Get-ChildItem $x -Recurse -Include 'etcd.exe', 'kube-apiserver.exe' | Copy-Item -Destination $bin -Force }
  }
  "$t verified and installed"
}
"Add to this session's PATH:  `$env:Path = '$bin;' + `$env:Path"
