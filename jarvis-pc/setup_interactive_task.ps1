# Registers JarvisPCAgent in Windows Task Scheduler using InteractiveToken (Session 1)
# and stops any headless Session 0 service if present.

$ErrorActionPreference = "SilentlyContinue"
foreach ($svcName in @("JarvisPCAgent", "bro-pc", "JarvisPCWorker")) {
    $svc = Get-Service -Name $svcName
    if ($svc) {
        Stop-Service -Name $svcName -Force
        Set-Service -Name $svcName -StartupType Disabled
        Write-Output "Disabled Windows Service: $svcName"
    }
}

$ErrorActionPreference = "Stop"
$userId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$pythonExe = "G:\BRO-V2\jarvis-pc\.venv\Scripts\pythonw.exe"
$scriptPath = "G:\BRO-V2\jarvis-pc\local_pc_agent.py"
$action = New-ScheduledTaskAction -Execute $pythonExe -Argument "`"$scriptPath`" --daemon" -WorkingDirectory "G:\BRO-V2\jarvis-pc"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 0) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName "JarvisPCAgent" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Output "Registered JarvisPCAgent Task Scheduler job (AtLogOn + InteractiveToken Session 1 + AutoRestart)."
