# Masaüstüne "CoWatch" kısayolu koyar. Bir kez çalıştırmak yeter:
#   powershell -ExecutionPolicy Bypass -File tools\masaustu-kisayolu.ps1
$root = Split-Path -Parent $PSScriptRoot
# Simge build\cowatch.ico'da; kurulum dosyası hiç derlenmediyse (yeni klon) burada yapılır.
$icon = Join-Path $root 'build\cowatch.ico'
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $icon) -and (Test-Path $python)) {
    New-Item -ItemType Directory -Force (Split-Path -Parent $icon) | Out-Null
    & $python -c "import sys; sys.path.insert(0, r'$root'); import tray; tray.draw_icon(256).save(r'$icon', sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])"
}
$desktop = [Environment]::GetFolderPath('Desktop')
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut((Join-Path $desktop 'CoWatch.lnk'))
$shortcut.TargetPath = 'powershell.exe'
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$root\tools\cowatch-baslat.ps1`""
$shortcut.WorkingDirectory = $root
if (Test-Path $icon) { $shortcut.IconLocation = "$icon,0" }
$shortcut.Description = 'CoWatch: sunucuyu ve Tailscale''i başlatır, odayı açar'
$shortcut.Save()
"Kısayol oluşturuldu: " + (Join-Path $desktop 'CoWatch.lnk')
