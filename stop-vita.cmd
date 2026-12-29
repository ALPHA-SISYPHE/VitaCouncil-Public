@echo off
setlocal
rem A provider change may already be saved. Match only this copy's exact launch command.
set "VC_STOP_DIR=%~dp0."
powershell.exe -NoLogo -NoProfile -NonInteractive -Command ^
 "$ErrorActionPreference='Stop';" ^
 "$sockets=@(Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 8052,8152 -State Listen -ErrorAction SilentlyContinue);" ^
 "foreach($socket in $sockets) {" ^
 " $idToCheck=$socket.OwningProcess; $process=Get-Process -Id $idToCheck; $null=$process.Handle;" ^
 " $meta=Get-CimInstance Win32_Process -Filter ('ProcessId='+$idToCheck);" ^
 " $expected=' -B -P -m uvicorn api.main:app --app-dir '+$env:VC_STOP_DIR+' --host 127.0.0.1 --port '+$socket.LocalPort+' --no-access-log';" ^
 " if ($process.HasExited -or $meta.Name -ne 'python.exe' -or !$meta.CommandLine.Replace([string][char]34,'').EndsWith($expected,[StringComparison]::OrdinalIgnoreCase)) {continue};" ^
 " Stop-Process -InputObject $process; if (!$process.WaitForExit(5000)) {throw 'Could not confirm stop.'}; Write-Host 'VitaCouncil stopped on port' $socket.LocalPort" ^
 "}"
if errorlevel 1 (
  echo Use Ctrl+C in the original server window if needed.
  exit /b 1
)
exit /b 0
