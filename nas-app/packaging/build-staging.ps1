# 组装 opmanager（QWRT管理器）fnOS FPK 源码暂存包（不含签名）。
# 产物：build/opmanager-<version>-src.tar.gz，上传 NAS 后用 fnpack 1.3.4 build+签名。
# 用法：build-staging.ps1          生成标准版 x86（专属用户 opmanager 运行）
#       build-staging.ps1 -Arm64   生成标准版 ARM64
#       build-staging.ps1 -Root    生成 root 兼容版 x86（run-as=root）
#       build-staging.ps1 -Root -Arm64 生成 root 兼容版 ARM64
param([switch]$Arm64, [switch]$Root)
$ErrorActionPreference = 'Stop'

$proj = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$pkgName = if ($Arm64) { 'opmanager-arm64' } else { 'opmanager' }
$appDirName = 'opmanager'

$baseVersion = '0.1.0'
$initPy = Join-Path $proj 'app\__init__.py'
if (Test-Path $initPy) {
    $m = [regex]::Match((Get-Content $initPy -Raw), '__version__\s*=\s*"([^"]+)"')
    if ($m.Success) { $baseVersion = $m.Groups[1].Value }
}
$version = $baseVersion
if ($Arm64) {
    if ($baseVersion -match '^(\d+\.\d+)') { $version = "$($Matches[1]).9" }
    else { $version = "$baseVersion.9" }
}

$editionTag = if ($Root) { '-root' } else { '' }
$stageName = if ($Arm64) { 'stage-arm64' } else { 'stage' }
if ($Root) { $stageName = "$stageName-root" }
$stage = Join-Path $proj "build\$stageName"
$appDir = Join-Path $stage $appDirName
if ($Arm64 -and $Root) {
    $archive = Join-Path $proj "build\opmanager-arm64-$version-root-src-arm64.tar.gz"
} elseif ($Arm64) {
    $archive = Join-Path $proj "build\opmanager-arm64-$version-src-arm64.tar.gz"
} elseif ($Root) {
    $archive = Join-Path $proj "build\opmanager-$version-root-src.tar.gz"
} else {
    $archive = Join-Path $proj "build\opmanager-$version-src.tar.gz"
}

Write-Host "项目目录: $proj" -ForegroundColor Cyan
Write-Host ("版本: {0}  版本类型: {1}" -f $version, $(if ($Root) { 'root 兼容版' } else { '标准版（opmanager 专属用户运行）' })) -ForegroundColor Cyan

if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Force -Path $appDir | Out-Null

# 1) FPK 骨架（manifest/cmd/config/ui/图标）
Copy-Item (Join-Path $proj 'packaging\fnos\*') $appDir -Recurse -Force
if ($Root) {
    # root 兼容版：仅把运行权限改为 root，其余源码与标准版一致。
    $privPath = Join-Path $appDir 'config\privilege'
    $rootPriv = "{`n  `"defaults`": {`n    `"run-as`": `"root`"`n  }`n}`n"
    [System.IO.File]::WriteAllText($privPath, $rootPriv, (New-Object System.Text.UTF8Encoding($false)))
    $manifestPath = Join-Path $appDir 'manifest'
    $rootManifest = [System.IO.File]::ReadAllText($manifestPath)
    $rootManifest = $rootManifest -replace '(?m)^desc=', 'desc=【root 运行版】'
    $rootManifest = $rootManifest -replace '(?m)^changelog=', 'changelog=【root 运行版】'
    [System.IO.File]::WriteAllText($manifestPath, $rootManifest, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "root 兼容版权限：config/privilege run-as=root" -ForegroundColor Cyan
}
if ($Arm64) {
    $manifestPath = Join-Path $appDir 'manifest'
    $manifestText = [System.IO.File]::ReadAllText($manifestPath)
    $manifestText = $manifestText -replace '(?m)^appname=.*$', 'appname=opmanager-arm64'
    $manifestText = $manifestText -replace '(?m)^version=.*$', "version=$version"
    $manifestText = $manifestText -replace '(?m)^display_name=.*$', 'display_name=QWRT管理器-ARM64'
    $manifestText = $manifestText -replace '(?m)^platform=.*$', 'platform=arm'
    $manifestText = $manifestText -replace '(?m)^arch=.*\r?\n', ''
    $manifestText = $manifestText -replace '(?m)^desktop_applaunchname=.*$', 'desktop_applaunchname=opmanager-arm64.main'
    [System.IO.File]::WriteAllText($manifestPath, $manifestText, (New-Object System.Text.UTF8Encoding($false)))
    $uiConfigPath = Join-Path $appDir 'app\ui\config'
    if (Test-Path $uiConfigPath) {
        $uiText = [System.IO.File]::ReadAllText($uiConfigPath)
        $uiText = $uiText -replace '"opmanager\.main"', '"opmanager-arm64.main"'
        $uiText = $uiText -replace '"title"\s*:\s*"QWRT管理器"', '"title": "QWRT管理器-ARM64"'
        [System.IO.File]::WriteAllText($uiConfigPath, $uiText, (New-Object System.Text.UTF8Encoding($false)))
    }
    Write-Host "ARM64 manifest: appname=opmanager-arm64 version=$version display_name=QWRT管理器-ARM64 platform=arm" -ForegroundColor Cyan
}

# 2) 运行时代码 -> app/server
$srv = Join-Path $appDir 'app\server'
New-Item -ItemType Directory -Force -Path $srv | Out-Null
Copy-Item (Join-Path $proj 'app') (Join-Path $srv 'app') -Recurse -Force
Copy-Item (Join-Path $proj 'web') (Join-Path $srv 'web') -Recurse -Force
Copy-Item (Join-Path $proj 'config.example.json') $srv -Force
$editionValue = if ($Root) { 'root' } else { 'package' }
[System.IO.File]::WriteAllText((Join-Path $srv 'edition'), "$editionValue`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Host "运行时版本标记：server/edition=$editionValue" -ForegroundColor Cyan

# 2.1) 内置最新路由器插件包，供「一键安装/更新路由器插件」使用
$routerDist = Join-Path $proj '..\router-plugin\dist'
$allRouterPkgs = @(Get-ChildItem $routerDist -File -ErrorAction SilentlyContinue | Where-Object {
    $_.Name -match '^openwrt-manager-agent_(\d+(?:\.\d+)*)_(arm64|armv7|mipsel_24kc|mips_24kc)\.(ipk|apk)$'
})
if (-not $allRouterPkgs.Count) { throw "未找到路由器插件包：$routerDist" }
$latestRouterVer = $allRouterPkgs | ForEach-Object {
    if ($_.Name -match '^openwrt-manager-agent_(\d+(?:\.\d+)*)_') { [version]$Matches[1] }
} | Sort-Object -Descending | Select-Object -First 1
$routerPkgs = @($allRouterPkgs | Where-Object { $_.Name -match "^openwrt-manager-agent_$([regex]::Escape($latestRouterVer.ToString()))_(arm64|armv7|mipsel_24kc|mips_24kc)\.(ipk|apk)$" })
$routerPkgDir = Join-Path $srv 'router-packages'
New-Item -ItemType Directory -Force -Path $routerPkgDir | Out-Null
foreach ($p in $routerPkgs) { Copy-Item $p.FullName (Join-Path $routerPkgDir $p.Name) -Force }
$routerDistParent = Join-Path $proj '..\dist'
$litePkgs = @(Get-ChildItem $routerDist -File -ErrorAction SilentlyContinue | Where-Object {
    $_.Name -match '^openwrt-manager-lite_\d+(?:\.\d+)*_all\.ipk$'
})
if (-not $litePkgs.Count -and (Test-Path $routerDistParent)) {
    $litePkgs = @(Get-ChildItem $routerDistParent -File -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -match '^openwrt-manager-lite_\d+(?:\.\d+)*_all\.ipk$'
    })
}
if ($litePkgs.Count) {
    $latestLite = $litePkgs | ForEach-Object {
        if ($_.Name -match '^openwrt-manager-lite_(\d+(?:\.\d+)*)_all\.ipk$') { [version]$Matches[1] }
    } | Sort-Object -Descending | Select-Object -First 1
    $liteSelected = @($litePkgs | Where-Object { $_.Name -match "^openwrt-manager-lite_$([regex]::Escape($latestLite.ToString()))_all\.ipk$" })
    foreach ($p in $liteSelected) { Copy-Item $p.FullName (Join-Path $routerPkgDir $p.Name) -Force }
    Write-Host ("内置 Lite 插件包：{0}" -f (($liteSelected | ForEach-Object Name) -join ', ')) -ForegroundColor Cyan
} else {
    Write-Host "警告：未找到 Lite 插件包 openwrt-manager-lite_*_all.ipk，FPK 将只内置 Go 插件包" -ForegroundColor Yellow
}
Write-Host ("内置路由器插件包：{0}" -f (($routerPkgs | ForEach-Object Name) -join ', ')) -ForegroundColor Cyan
if (Test-Path (Join-Path $proj 'README.md')) {
    Copy-Item (Join-Path $proj 'README.md') $srv -Force
}
Move-Item (Join-Path $appDir 'device.env.example') (Join-Path $srv 'device.env.example') -Force

# 3) Python 语法自检（在清理缓存前）
Write-Host "Python 编译自检..." -ForegroundColor Cyan
python -m compileall -q (Join-Path $srv 'app')
if ($LASTEXITCODE -ne 0) { throw 'Python compileall 失败' }

# 4) 清理缓存/运行时数据，绝不打进包
Get-ChildItem $srv -Recurse -Force -Directory |
    Where-Object { $_.Name -in @('__pycache__', 'data', 'logs', 'dist', 'build', '.pytest_cache') } |
    Remove-Item -Recurse -Force
Get-ChildItem $srv -Recurse -Force -File -Include '*.pyc', '*.pyo' | Remove-Item -Force

# 5) 文本文件统一 LF + UTF-8 无 BOM（避免 NAS bash ^M / fnpack 解析问题）
$lfFiles = @()
$lfFiles += Get-ChildItem (Join-Path $appDir 'cmd') -File
$lfFiles += Get-Item (Join-Path $appDir 'manifest')
$lfFiles += Get-Item (Join-Path $appDir 'config\privilege')
$uiConfig = Join-Path $appDir 'app\ui\config'
if (Test-Path $uiConfig) { $lfFiles += Get-Item $uiConfig }
foreach ($f in $lfFiles) {
    $text = [System.IO.File]::ReadAllText($f.FullName)
    $text = $text -replace "`r`n", "`n"
    [System.IO.File]::WriteAllText($f.FullName, $text, (New-Object System.Text.UTF8Encoding($false)))
}

# 6) 统计与打包
$files = Get-ChildItem $appDir -Recurse -File
$sum = ($files | Measure-Object Length -Sum).Sum
Write-Host ("暂存文件数: {0}，总字节: {1:N0}" -f $files.Count, $sum) -ForegroundColor Green

New-Item -ItemType Directory -Force -Path (Split-Path $archive) | Out-Null
if (Test-Path $archive) { Remove-Item $archive -Force }
$tarExe = (Get-Command tar -ErrorAction SilentlyContinue).Source
if (-not $tarExe) {
    foreach ($candidate in @('C:\Windows\System32\tar.exe', 'C:\Program Files\Git\usr\bin\tar.exe')) {
        if (Test-Path $candidate) { $tarExe = $candidate; break }
    }
}
if (-not $tarExe) { throw '未找到 tar 可执行文件' }
& $tarExe -czf $archive -C $stage $appDirName
if ($LASTEXITCODE -ne 0) { throw 'tar 打包失败' }

$hash = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLower()
Write-Host "ARCHIVE=$archive" -ForegroundColor Green
Write-Host "SHA256=$hash" -ForegroundColor Green
