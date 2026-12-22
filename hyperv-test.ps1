<#
  LiveMCP in Hyper-V testen (Gen2-VM, Secure Boot mit Microsoft-UEFI-CA, Stick-VHDX als SCSI-Disk).
  Als Administrator ausführen:
    .\hyperv-test.ps1 -Vhdx C:\pfad\stick.vhdx                 # VM anlegen, starten, überwachen
    .\hyperv-test.ps1 -Vhdx C:\pfad\stick.vhdx -Remove         # VM wieder entfernen
  Während der Überwachung (Standard 60 min) schreibt das Skript in den Ordner der VHDX:
    hyperv-status.txt   Log inkl. IP-Adresse(n)
    screen.png          aktuelles Bild der VM-Konsole (alle 10 s, nur mit -Screenshots)
  und nimmt dort über control.txt einfache Befehle an: start | stop | restart | remove | quit
#>
param(
  [Parameter(Mandatory)][string]$Vhdx,
  [string]$Name = "LiveMCP-Test",
  [string]$Switch = "Default Switch",
  [int]$MemoryMB = 2048,
  [int]$WatchMinutes = 60,
  [switch]$NoSecureBoot,
  [switch]$Screenshots,
  [switch]$Remove
)
$ErrorActionPreference = "Stop"
$Dir = Split-Path -Parent (Resolve-Path $Vhdx)
$LogFile = Join-Path $Dir "hyperv-status.txt"
$Ctl = Join-Path $Dir "control.txt"
function Log($m) { $l = "$(Get-Date -Format HH:mm:ss) $m"; Write-Host $l; Add-Content -Path $LogFile -Value $l -Encoding UTF8 }

function Remove-TestVM {
  if (Get-VM -Name $Name -ErrorAction SilentlyContinue) {
    Stop-VM -Name $Name -TurnOff -Force -ErrorAction SilentlyContinue
    Remove-VM -Name $Name -Force
    Log "VM '$Name' entfernt (VHDX bleibt erhalten)."
  }
}

function Save-Screen($path, $Name) {
  try {
    $vm = Get-WmiObject -Namespace root\virtualization\v2 -Class Msvm_ComputerSystem -Filter "ElementName='$Name'"
    $vssd = $vm.GetRelated("Msvm_VirtualSystemSettingData") | Where-Object { $_.VirtualSystemType -eq "Microsoft:Hyper-V:System:Realized" }
    $svc = Get-WmiObject -Namespace root\virtualization\v2 -Class Msvm_VirtualSystemManagementService
    $w = 1024; $h = 768
    $r = $svc.GetVirtualSystemThumbnailImage($vssd, $w, $h)
    if (-not $r.ImageData) { return }
    Add-Type -AssemblyName System.Drawing
    $bmp = New-Object System.Drawing.Bitmap($w, $h, [System.Drawing.Imaging.PixelFormat]::Format16bppRgb565)
    $rect = New-Object System.Drawing.Rectangle(0, 0, $w, $h)
    $bd = $bmp.LockBits($rect, [System.Drawing.Imaging.ImageLockMode]::WriteOnly, $bmp.PixelFormat)
    [System.Runtime.InteropServices.Marshal]::Copy([byte[]]$r.ImageData, 0, $bd.Scan0, $r.ImageData.Length)
    $bmp.UnlockBits($bd)
    $tmp = "$path.tmp.png"; $bmp.Save($tmp, [System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose()
    Move-Item -Force $tmp $path
  } catch { }
}

try {
  if ($Remove) { Remove-TestVM; return }
  Set-Content -Path $LogFile -Value "" -Encoding UTF8
  Remove-TestVM
  New-VM -Name $Name -Generation 2 -MemoryStartupBytes ($MemoryMB * 1MB) -SwitchName $Switch -NoVHD -Path $Dir | Out-Null
  Set-VM -Name $Name -ProcessorCount 2 -CheckpointType Disabled -AutomaticCheckpointsEnabled $false
  if ($NoSecureBoot) { Set-VMFirmware -VMName $Name -EnableSecureBoot Off }
  else { Set-VMFirmware -VMName $Name -EnableSecureBoot On -SecureBootTemplate MicrosoftUEFICertificateAuthority }
  Add-VMHardDiskDrive -VMName $Name -Path (Resolve-Path $Vhdx)
  Set-VMFirmware -VMName $Name -FirstBootDevice (Get-VMHardDiskDrive -VMName $Name)
  Start-VM -Name $Name
  Log "VM '$Name' gestartet (Secure Boot: $(-not $NoSecureBoot), Switch: $Switch)"

  $end = (Get-Date).AddMinutes($WatchMinutes); $lastIp = ""
  while ((Get-Date) -lt $end) {
    Start-Sleep -Seconds 10
    if ($Screenshots) {
      $job = Start-Job -ScriptBlock ${function:Save-Screen} -ArgumentList (Join-Path $Dir "screen.png"), $Name
      if (-not (Wait-Job $job -Timeout 8)) { Stop-Job $job }
      Remove-Job $job -Force
    }
    $vmo = Get-VM -Name $Name -ErrorAction SilentlyContinue
    if ($vmo) {
      $ip = ((Get-VMNetworkAdapter -VMName $Name).IPAddresses | Where-Object { $_ -match '^\d+\.' }) -join ","
      if ($ip -and $ip -ne $lastIp) { Log "IP: $ip"; $lastIp = $ip }
    }
    if (Test-Path $Ctl) {
      $c = (Get-Content $Ctl -Raw).Trim().ToLower(); Remove-Item $Ctl -Force
      Log "Befehl: $c"
      switch ($c) {
        "start"   { Start-VM -Name $Name }
        "stop"    { Stop-VM -Name $Name -TurnOff -Force }
        "restart" { Restart-VM -Name $Name -Force }
        "remove"  { Remove-TestVM; Log "Überwachung beendet."; return }
        "quit"    { Log "Überwachung beendet (VM läuft weiter)."; return }
      }
    }
  }
  Log "Überwachungszeit abgelaufen (VM läuft weiter)."
} catch {
  Log "FEHLER: $($_.Exception.Message)"
}
