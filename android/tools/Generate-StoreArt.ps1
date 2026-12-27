$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "../..")).Path
$outputDir = Join-Path $repoRoot "play-store-assets"
New-Item -ItemType Directory -Force -Path $outputDir | Out-Null
$source = [System.Drawing.Image]::FromFile((Join-Path $repoRoot "app/static/icon-maskable-512.png"))
$canvas = [System.Drawing.Bitmap]::new(1024, 500, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb)
$graphics = [System.Drawing.Graphics]::FromImage($canvas)
$graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$graphics.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
$background = [System.Drawing.Drawing2D.LinearGradientBrush]::new(
    [System.Drawing.Rectangle]::new(0, 0, 1024, 500),
    [System.Drawing.ColorTranslator]::FromHtml("#171C1E"),
    [System.Drawing.ColorTranslator]::FromHtml("#184B37"), 20
)
$graphics.FillRectangle($background, 0, 0, 1024, 500)
$background.Dispose()
$line = [System.Drawing.Pen]::new([System.Drawing.Color]::FromArgb(75, 110, 218, 156), 2)
for ($index = 0; $index -lt 7; $index++) {
    $size = 260 + $index * 62
    $graphics.DrawEllipse($line, 830 - $size / 2, 250 - $size / 2, $size, $size)
}
$line.Dispose()
$graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$clip = [System.Drawing.Drawing2D.GraphicsPath]::new()
$clip.AddEllipse(693, 113, 274, 274)
$graphics.SetClip($clip)
$graphics.DrawImage($source, 685, 105, 290, 290)
$graphics.ResetClip()
$clip.Dispose()
$titleFont = [System.Drawing.Font]::new("Segoe UI", 64, [System.Drawing.FontStyle]::Bold, [System.Drawing.GraphicsUnit]::Pixel)
$bodyFont = [System.Drawing.Font]::new("Segoe UI", 26, [System.Drawing.FontStyle]::Regular, [System.Drawing.GraphicsUnit]::Pixel)
$titleBrush = [System.Drawing.SolidBrush]::new([System.Drawing.ColorTranslator]::FromHtml("#EDF4EF"))
$bodyBrush = [System.Drawing.SolidBrush]::new([System.Drawing.ColorTranslator]::FromHtml("#B8E8CA"))
$graphics.DrawString("TAP Fare", $titleFont, $titleBrush, 64, 155)
$graphics.DrawString("Your transit wallet", $bodyFont, $bodyBrush, 68, 245)
$canvas.Save((Join-Path $outputDir "feature-graphic.png"), [System.Drawing.Imaging.ImageFormat]::Png)
$graphics.Dispose()
$canvas.Dispose()
$source.Dispose()
$titleFont.Dispose()
$bodyFont.Dispose()
$titleBrush.Dispose()
$bodyBrush.Dispose()
Copy-Item -LiteralPath (Join-Path $repoRoot "app/static/icon-maskable-512.png") -Destination (Join-Path $outputDir "icon-512.png")
