<#
.SYNOPSIS
  Attach the Glasgow Embedded Explorer to WSL via usbipd so a Linux
  environment (e.g. a container or VM) can reach it over /dev/bus/usb.

.DESCRIPTION
  Notes:
   - usbipd-win is a portable exe, nothing gets installed.
   - ONE-TIME per machine: 'usbipd bind --busid X' needs admin once (the device
     must be "shared" before it can be attached). Per upstream docs, sharing is
     persistent and survives reboots — after that attach/detach stay non-elevated.
     Use -Bind to run this step via self-elevation.
   - 'usbipd attach' is tried WITHOUT elevation first; only if that fails does
     the script fall back to one UAC-elevated retry. Both steps require admin
     rights unless machine policy allows non-elevated usbipd use.

  One-time prereqs:
   - usbipd on PATH (download usbipd-win release exe, put it somewhere on PATH)
   - A WSL distro running (any; used only for modprobe vhci_hcd + lsusb verify)
   - Any consumer container/VM started with:  -v /dev/bus/usb:/dev/bus/usb
     so the attached device is visible inside it.

.EXAMPLE
  .\passthrough.ps1                # auto-detect Glasgow busid, attach
  .\passthrough.ps1 -BusId 4-7     # explicit busid (from 'usbipd list')
  .\passthrough.ps1 -Bind -BusId 3-10   # one-time bind step (admin once)
  .\passthrough.ps1 -Detach       # detach again when done

.NOTES
  The underlying flow is the standard usbipd recipe:
    usbipd list
    usbipd attach --wsl --busid <BUSID>
  On "Loading vhci_hcd failed": in WSL run 'sudo modprobe vhci_hcd', then retry.
#>
param(
  [string]$BusId = "",          # e.g. "4-7"; empty = auto-detect
  [string]$Distro = "",        # WSL distro for modprobe/verify; empty = default (auto)
  [switch]$Detach,
  [switch]$Bind                # one-time: 'usbipd bind' (admin once; persistent by default)
)

$ErrorActionPreference = "Stop"

function Test-Elevated {
  $id = [Security.Principal.WindowsIdentity]::GetCurrent()
  (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole(
    [Security.Principal.WindowsBuiltinRole]::Administrator)
}

# --- one-time bind mode (the only admin step, per machine) ------------------
if ($Bind) {
  if (-not $BusId) { $BusId = Read-Host "busid to bind" }
  if (Test-Elevated) {
    usbipd bind --busid $BusId
    exit $LASTEXITCODE
  } else {
    Write-Host "'usbipd bind' needs administrator once. Re-launching elevated for this step only..." -ForegroundColor Yellow
    $args2 = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $PSCommandPath, "--Bind", "--BusId", $BusId)
    Start-Process powershell.exe -Verb RunAs -ArgumentList $args2 -Wait
  }
  exit 0
}

# --- detach mode ----------------------------------------------------------
if ($Detach) {
  if (-not $BusId) { $BusId = Read-Host "busid to detach" }
  usbipd detach --busid $BusId
  exit $LASTEXITCODE
}

# --- 0. usbipd available? --------------------------------------------------
$usbipd = Get-Command usbipd -ErrorAction SilentlyContinue
if (-not $usbipd) {
  Write-Host "ERROR: 'usbipd' not found on PATH." -ForegroundColor Red
  Write-Host "Download usbipd-win (https://github.com/usbipd/usbipd/releases)," -ForegroundColor Yellow
  Write-Host "put the exe somewhere on PATH, and re-run this script." -ForegroundColor Yellow
  exit 1
}

# --- 1. find Glasgow busid --------------------------------------------------
if (-not $BusId) {
  Write-Host "`nCurrent usbipd state:"
  $raw = @(usbipd list)
  $raw | ForEach-Object { Write-Host "  $_" }
  # Parse 'usbipd list' lines. Two known CLI formats:
  #   old (v0.5-): <busid>  Free|Shared  <device name...>
  #   new (v0.6+): <busid>  <vid>:<pid>  <device name...>  Not shared|Shared
  $cands = @()
  foreach ($line in $raw) {
    if ($line -match '^\s*(\d+-\d+)\s+[0-9a-fA-F]{4}:[0-9a-fA-F]{4}\s+(.+?)\s{2,}(?:Not shared|Shared)\s*$') {
      if ($Matches[2] -match '(?i)(glasgow|cypress|fx2)') { $cands += $Matches[1] }
    } elseif ($line -match '^\s*(\d+-\d+)\s+(?:Free|Shared)\s+(.+)$') {
      if ($Matches[2] -match '(?i)(glasgow|cypress|fx2)') { $cands += $Matches[1] }
    }
  }
  if ($cands.Count -eq 1) {
    Write-Host "`nAuto-detected Glasgow busid: $($cands[0])"
    $BusId = $cands[0]
  } else {
    Write-Host "`nCould not auto-detect (expected exactly one Free Cypress/Glasgow/FX2 device)." -ForegroundColor Yellow
    $BusId = Read-Host "Enter Glasgow BUSID (e.g. 4-7)"
  }
}

# --- default distro auto-detect ---------------------------------------------
if (-not $Distro) {
  foreach ($l in (wsl -l -v)) { if ($l -match '^\s*\* (\S+)') { $Distro = $Matches[1]; break } }
}

# --- 2. ensure vhci_hcd loaded in WSL (best effort; idempotent) -------------
if ($Distro) {
  Write-Host "`nEnsuring vhci_hcd is loaded in WSL ($Distro)..."
  wsl -d $Distro -- bash -c "modprobe vhci_hcd 2>/dev/null || sudo modprobe vhci_hcd" 2>$null
} else {
  Write-Host "`nWARNING: no default WSL distro found — skipping vhci_hcd/verify steps." -ForegroundColor Yellow
}
# (errors ignored on purpose: 'already loaded' / no-sudo are both fine; attach will tell us)

# --- 3. attach (non-elevated first; UAC retry only as fallback) --------------
Write-Host "`nAttaching busid $BusId to WSL..."
$out = @(usbipd attach --wsl --busid $BusId 2>&1)
if ($LASTEXITCODE -ne 0) {
  # Always show the raw error first — it tells us what actually failed.
  $out | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
  if (($out -join ' ') -match '(?i)vhci_hcd') {
    Write-Host "Attach failed (vhci_hcd). Loading module in WSL and retrying once..." -ForegroundColor Yellow
    wsl -d $Distro -- bash -c "modprobe vhci_hcd 2>/dev/null || sudo modprobe vhci_hcd"
    usbipd attach --wsl --busid $BusId
  } elseif (($out -join ' ') -match '(?i)(not shared|bind)') {
    Write-Host "`nOne-time step needed on this machine (same as first use on any PC):" -ForegroundColor Cyan
    Write-Host "  usbipd bind --busid $BusId" -ForegroundColor Cyan
    Write-Host "(or: .\passthrough.ps1 -Bind -BusId $BusId) — in an elevated PowerShell." -ForegroundColor Yellow
    Write-Host "Sharing is persistent per upstream docs (survives reboots); attach/detach stay non-elevated afterwards." -ForegroundColor Yellow
    exit 1
  } elseif (($out -join ' ') -match '(?i)(access is denied|not elevated|requires admin|elevation)') {
    if (-not (Test-Elevated)) {
      Write-Host "Attach failed on permissions — one elevated retry as fallback..." -ForegroundColor Yellow
      $args2 = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $PSCommandPath, "--BusId", $BusId)
      Start-Process powershell.exe -Verb RunAs -ArgumentList $args2 -Wait
    } else {
      exit 1
    }
  } else {
    Write-Host "Attach failed for a NON-permission reason (see error above)." -ForegroundColor Yellow
    Write-Host "Common causes: no default WSL distro ('wsl -l -v'), vhci_hcd not loaded," -ForegroundColor Yellow
    Write-Host "or device busy. Fix the cause and re-run; do NOT elevate blindly." -ForegroundColor Yellow
    exit 1
  }
}

# --- 4. verify ---------------------------------------------------------------
Write-Host "`nusbipd state after attach:"
usbipd list
if ($Distro) {
  $check = wsl -d $Distro -- bash -lc "lsusb | grep -i '20b7' || echo 'NOT VISIBLE yet'"
  Write-Host "`nlsusb in WSL ($Distro):"
  $check | ForEach-Object { Write-Host "  $_" }
}

Write-Host @"

Done. If a container was started with '-v /dev/bus/usb:/dev/bus/usb',
the device is now reachable inside it — verify with: glasgow list
To detach when finished:  .\passthrough.ps1 -Detach
"@
