Add-Type -AssemblyName System.Drawing

$iconDir = Join-Path (Split-Path -Parent $PSScriptRoot) 'assets'
$baseSize = 512
$bitmap = New-Object System.Drawing.Bitmap($baseSize, $baseSize)
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$graphics.Clear([System.Drawing.Color]::Transparent)

function New-RoundedPath([single]$x, [single]$y, [single]$width, [single]$height, [single]$radius) {
    $path = New-Object System.Drawing.Drawing2D.GraphicsPath
    $diameter = 2 * $radius
    $path.AddArc($x, $y, $diameter, $diameter, 180, 90)
    $path.AddArc($x + $width - $diameter, $y, $diameter, $diameter, 270, 90)
    $path.AddArc($x + $width - $diameter, $y + $height - $diameter, $diameter, $diameter, 0, 90)
    $path.AddArc($x, $y + $height - $diameter, $diameter, $diameter, 90, 90)
    $path.CloseFigure()
    return $path
}

$background = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml('#142331'))
$screen = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml('#1D3945'))
$speaker = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml('#7DA5B5'))
$accent = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml('#FFBC62'))
$phonePen = New-Object System.Drawing.Pen([System.Drawing.ColorTranslator]::FromHtml('#D6E8EA'), 18)
$phonePen.LineJoin = [System.Drawing.Drawing2D.LineJoin]::Round
$chartPen = New-Object System.Drawing.Pen([System.Drawing.ColorTranslator]::FromHtml('#56E1C5'), 25)
$chartPen.LineJoin = [System.Drawing.Drawing2D.LineJoin]::Round
$chartPen.StartCap = [System.Drawing.Drawing2D.LineCap]::Round
$chartPen.EndCap = [System.Drawing.Drawing2D.LineCap]::Round

$outer = New-RoundedPath 12 12 488 488 102
$phone = New-RoundedPath 108 41 296 430 43
$display = New-RoundedPath 133 95 246 333 19
$graphics.FillPath($background, $outer)
$graphics.FillPath($screen, $display)
$graphics.DrawPath($phonePen, $phone)
$graphics.FillRectangle($speaker, 222, 65, 68, 9)
$points = [System.Drawing.PointF[]]@(
    (New-Object System.Drawing.PointF(157, 324)),
    (New-Object System.Drawing.PointF(199, 324)),
    (New-Object System.Drawing.PointF(238, 230)),
    (New-Object System.Drawing.PointF(276, 286)),
    (New-Object System.Drawing.PointF(327, 185)),
    (New-Object System.Drawing.PointF(353, 185))
)
$graphics.DrawLines($chartPen, $points)
$graphics.FillEllipse($accent, 309, 167, 36, 36)
$graphics.Dispose()

$pngPath = Join-Path $iconDir 'MobilePerfMonitor.png'
$icoPath = Join-Path $iconDir 'MobilePerfMonitor.ico'
$bitmap.Save($pngPath, [System.Drawing.Imaging.ImageFormat]::Png)

$sizes = @(16, 24, 32, 48, 64, 128, 256)
$images = @()
foreach ($size in $sizes) {
    $scaled = New-Object System.Drawing.Bitmap($size, $size)
    $drawer = [System.Drawing.Graphics]::FromImage($scaled)
    $drawer.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $drawer.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $drawer.DrawImage($bitmap, 0, 0, $size, $size)
    $drawer.Dispose()
    $memory = New-Object System.IO.MemoryStream
    $scaled.Save($memory, [System.Drawing.Imaging.ImageFormat]::Png)
    $images += ,$memory.ToArray()
    $memory.Dispose()
    $scaled.Dispose()
}
$bitmap.Dispose()

$file = [System.IO.File]::Create($icoPath)
$writer = New-Object System.IO.BinaryWriter($file)
$writer.Write([uint16]0)
$writer.Write([uint16]1)
$writer.Write([uint16]$sizes.Count)
$offset = 6 + 16 * $sizes.Count
for ($index = 0; $index -lt $sizes.Count; $index++) {
    $size = $sizes[$index]
    $writer.Write([byte]($size % 256))
    $writer.Write([byte]($size % 256))
    $writer.Write([byte]0)
    $writer.Write([byte]0)
    $writer.Write([uint16]1)
    $writer.Write([uint16]32)
    $writer.Write([uint32]$images[$index].Length)
    $writer.Write([uint32]$offset)
    $offset += $images[$index].Length
}
foreach ($data in $images) { $writer.Write([byte[]]$data) }
$writer.Dispose()
$file.Dispose()
Write-Output "Created $icoPath"
