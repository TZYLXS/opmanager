# 组装 openwrt-manager（QWRT管理器）fnOS FPK 源码暂存包（不含签名）。
# 产物：build/openwrt-manager-<version>-src.tar.gz，上传 NAS 后用 fnpack 1.3.4 build+签名。
$ErrorActionPreference = 'Stop'

$proj = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$pkgName = 'openwrt-manager'

$version = '0.1.0'
$initPy = Join-Path $proj 'app\__init__.py'
if (Test-Path $initPy) {
    $m = [regex]::Match((Get-Content $initPy -Raw), '__version__\s*=\s*"([^"]+)"')
    if ($m.Success) { $version = $m.Groups[1].Value }
}

$stage = Join-Path $proj 'build\stage'
$appDir = Join-Path $stage $pkgName
$archive = Join-Path $proj "build\$pkgName-$version-src.tar.gz"

Write-Host "项目目录: $proj" -ForegroundColor Cyan
Write-Host "版本: $version" -ForegroundColor Cyan

if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Force -Path $appDir | Out-Null

# 1) FPK 骨架（manifest/cmd/config/ui/图标）
Copy-Item (Join-Path $proj 'packaging\fnos\*') $appDir -Recurse -Force

# 2) 运行时代码 -> app/server
$srv = Join-Path $appDir 'app\server'
New-Item -ItemType Directory -Force -Path $srv | Out-Null
Copy-Item (Join-Path $proj 'app') (Join-Path $srv 'app') -Recurse -Force
Copy-Item (Join-Path $proj 'web') (Join-Path $srv 'web') -Recurse -Force
Copy-Item (Join-Path $proj 'config.example.json') $srv -Force

# 2.1) 内置最新路由器插件包，供「一键安装/更新路由器插件」使用
$routerDist = Join-Path $proj '..\router-plugin\dist'
$allRouterPkgs = @(Get-ChildItem $routerDist -File -ErrorAction SilentlyContinue | Where-Object {
    $_.Name -match '^openwrt-manager-agent_(\d+(?:\.\d+)*)_(arm64|armv7)\.(ipk|apk)$'
})
if (-not $allRouterPkgs.Count) { throw "未找到路由器插件包：$routerDist" }
$latestRouterVer = $allRouterPkgs | ForEach-Object {
    if ($_.Name -match '^openwrt-manager-agent_(\d+(?:\.\d+)*)_') { [version]$Matches[1] }
} | Sort-Object -Descending | Select-Object -First 1
$routerPkgs = @($allRouterPkgs | Where-Object { $_.Name -match "^openwrt-manager-agent_$([regex]::Escape($latestRouterVer.ToString()))_(arm64|armv7)\.(ipk|apk)$" })
$routerPkgDir = Join-Path $srv 'router-packages'
New-Item -ItemType Directory -Force -Path $routerPkgDir | Out-Null
foreach ($p in $routerPkgs) { Copy-Item $p.FullName (Join-Path $routerPkgDir $p.Name) -Force }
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
tar -czf $archive -C $stage $pkgName
if ($LASTEXITCODE -ne 0) { throw 'tar 打包失败' }

$hash = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLower()
Write-Host "ARCHIVE=$archive" -ForegroundColor Green
Write-Host "SHA256=$hash" -ForegroundColor Green
