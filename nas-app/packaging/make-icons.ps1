# 生成路由管家 FPK 图标（纯 GDI+，无需外部素材）。
Add-Type -AssemblyName System.Drawing
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$fnos = Join-Path $root 'fnos'
$uiImages = Join-Path $fnos 'app\ui\images'
New-Item -ItemType Directory -Force -Path $uiImages | Out-Null

function New-RoundedRectPath {
    param([System.Drawing.Rectangle]$Rect, [int]$Radius)
    $path = New-Object System.Drawing.Drawing2D.GraphicsPath
    $d = $Radius * 2
    $path.AddArc($Rect.X, $Rect.Y, $d, $d, 180, 90)
    $path.AddArc($Rect.Right - $d, $Rect.Y, $d, $d, 270, 90)
    $path.AddArc($Rect.Right - $d, $Rect.Bottom - $d, $d, $d, 0, 90)
    $path.AddArc($Rect.X, $Rect.Bottom - $d, $d, $d, 90, 90)
    $path.CloseFigure()
    return $path
}

function New-Icon {
    param([int]$Size, [string]$OutPath)

    $bmp = New-Object System.Drawing.Bitmap($Size, $Size)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.Clear([System.Drawing.Color]::Transparent)

    # 圆角渐变底
    $bgRadius = [int]($Size * 0.22)
    $bgRect = New-Object System.Drawing.Rectangle(0, 0, $Size, $Size)
    $bgPath = New-RoundedRectPath -Rect $bgRect -Radius $bgRadius
    $c1 = [System.Drawing.ColorTranslator]::FromHtml('#2563EB')
    $c2 = [System.Drawing.ColorTranslator]::FromHtml('#0B2A6B')
    $bgBrush = New-Object System.Drawing.Drawing2D.LinearGradientBrush($bgRect, $c1, $c2, 55.0)
    $g.FillPath($bgBrush, $bgPath)

    # 三根天线（先画，根部被机身盖住）
    $penWidth = [single]($Size * 0.052)
    $antennaPen = New-Object System.Drawing.Pen([System.Drawing.Color]::White, $penWidth)
    $cap = [System.Drawing.Drawing2D.LineCap]::Round
    $antennaPen.StartCap = $cap
    $antennaPen.EndCap = $cap
    $g.DrawLine($antennaPen, [single]($Size*0.31), [single]($Size*0.58), [single]($Size*0.25), [single]($Size*0.34))
    $g.DrawLine($antennaPen, [single]($Size*0.50), [single]($Size*0.58), [single]($Size*0.50), [single]($Size*0.28))
    $g.DrawLine($antennaPen, [single]($Size*0.69), [single]($Size*0.58), [single]($Size*0.75), [single]($Size*0.34))

    # 机身
    $bodyX = [int]($Size * 0.20)
    $bodyY = [int]($Size * 0.56)
    $bodyW = [int]($Size * 0.60)
    $bodyH = [int]($Size * 0.22)
    $bodyRect = New-Object System.Drawing.Rectangle($bodyX, $bodyY, $bodyW, $bodyH)
    $bodyPath = New-RoundedRectPath -Rect $bodyRect -Radius ([int]($Size*0.055))
    $whiteBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::White)
    $g.FillPath($whiteBrush, $bodyPath)

    # 状态灯
    $dotColors = @('#22C55E', '#3B82F6', '#93C5FD')
    $dotR = [single]($Size * 0.022)
    $dotY = [single]($Size * 0.67)
    $xs = @(0.29, 0.37, 0.45)
    for ($i = 0; $i -lt 3; $i++) {
        $dotColor = [System.Drawing.ColorTranslator]::FromHtml($dotColors[$i])
        $dotBrush = New-Object System.Drawing.SolidBrush($dotColor)
        $cx = [single]($Size * $xs[$i])
        $g.FillEllipse($dotBrush, $cx - $dotR, $dotY - $dotR, $dotR * 2, $dotR * 2)
        $dotBrush.Dispose()
    }

    $bmp.Save($OutPath, [System.Drawing.Imaging.ImageFormat]::Png)
    $g.Dispose()
    $bmp.Dispose()
    Write-Host "generated $OutPath ($Size x $Size)"
}

New-Icon -Size 256 -OutPath (Join-Path $fnos 'ICON_256.PNG')
New-Icon -Size 64  -OutPath (Join-Path $fnos 'ICON.PNG')
New-Icon -Size 256 -OutPath (Join-Path $uiImages 'icon_256.png')
New-Icon -Size 64  -OutPath (Join-Path $uiImages 'icon_64.png')
