# CoWatch'ı başlatır: Tailscale kuruluysa ve kapalıysa açar, sunucuyu proje venv'iyle çalıştırır
# (yeni pencerede, loglar orada) ve odayı tarayıcıda açar. Masaüstü kısayolu bunu çalıştırır.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$python = Join-Path $root '.venv\Scripts\python.exe'
$keyFile = Join-Path $root 'data\access_key.txt'
$tailscale = 'C:\Program Files\Tailscale\tailscale.exe'
$tray = 'C:\Program Files\Tailscale\tailscale-ipn.exe'

# Sunucunun portu, run.py'nin baktığı sırayla: ortam değişkeni, .env, Ayarlar (data\settings.json), 8000.
function Get-CoWatchPort {
    if ($env:PORT -match '^\d+$') { return [int]$env:PORT }
    $dotenv = Join-Path $root '.env'
    if (Test-Path $dotenv) {
        foreach ($line in Get-Content $dotenv -Encoding UTF8) {
            if ($line -match '^\s*PORT\s*=\s*"?(\d+)"?\s*$') { return [int]$Matches[1] }
        }
    }
    $settings = Join-Path $root 'data\settings.json'
    if (Test-Path $settings) {
        try {
            $saved = Get-Content $settings -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($saved.port -as [int]) { return [int]$saved.port }
        } catch { }
    }
    return 8000
}
$port = Get-CoWatchPort

function Wait-Until($test, $seconds) {
    for ($i = 0; $i -lt $seconds; $i++) {
        if (& $test) { return $true }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Tailscale-Ready {
    $s = (& $tailscale status 2>&1 | Out-String)
    return ($s -notmatch 'starting|NoState|Logged out|Stopped|Health check')
}

function Server-Up {
    return (@(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue).Count -gt 0)
}

if (-not (Test-Path $python)) {
    Write-Host "Sanal ortam bulunamadı: $python" -ForegroundColor Red
    Write-Host "Kurulum adımları için README'nin Windows bölümüne bak."
    Read-Host "Kapatmak için Enter"
    exit 1
}

# 1. Tailscale (internet linki için gerekli; kurulu değilse oda bu bilgisayarda ve ev ağında açılır)
$hasTailscale = Test-Path $tailscale
$tailscaleWasReady = $hasTailscale -and (Tailscale-Ready)
if (-not $hasTailscale) {
    Write-Host "Tailscale kurulu değil: internet linki olmayacak." -ForegroundColor Yellow
} elseif (-not $tailscaleWasReady) {
    Write-Host "Tailscale açılıyor..."
    if (-not (Get-Process -Name 'tailscale-ipn' -ErrorAction SilentlyContinue)) {
        Start-Process $tray
    }
    if (-not (Wait-Until { Tailscale-Ready } 60)) {
        Write-Host "Tailscale 60 sn içinde hazır olmadı; internet linki çalışmayabilir." -ForegroundColor Yellow
    }
}

# 2. Sunucu
if (Server-Up) {
    Write-Host "CoWatch zaten çalışıyor."
    if ($hasTailscale -and -not $tailscaleWasReady) {
        Write-Host "Not: Tailscale yeni açıldı. İnternet linki için CoWatch'ı kapatıp bu kısayolu yeniden çalıştır." -ForegroundColor Yellow
    }
} else {
    Write-Host "CoWatch başlatılıyor (yeni pencerede)..."
    Start-Process -FilePath $python -ArgumentList 'run.py' -WorkingDirectory $root
    if (-not (Wait-Until { Server-Up } 90)) {
        Write-Host "Sunucu 90 sn içinde açılmadı. Açılan pencerede hataya bak." -ForegroundColor Red
        Read-Host "Kapatmak için Enter"
        exit 1
    }
}

# 3. Odayı tarayıcıda aç (anahtar, ilk açılışta data\access_key.txt'ye yazılır)
if (Test-Path $keyFile) {
    $key = (Get-Content $keyFile -Raw).Trim()
    Start-Process "http://localhost:${port}/?k=$key"
    Write-Host "Oda tarayıcıda açıldı. Arkadaş linki açılan pencerede yazıyor."
} else {
    Start-Process "http://localhost:${port}/"
}
